# Build folders

Editable source lives under `~/worktrees`. Cargo output lives under the configured build root. Fixed-commit tests use numbered copies with their own Cargo output. The same folder lock protects each numbered copy during use and removal.

All cleanup tools keep `roots.archive` and its contents, even when a repository has the same name.

Verify checks Cargo output placement before it runs Cargo metadata or starts a build.
Verify keeps an existing target under the configured build root, including worktree output links and numbered copy targets.
For a task clone, the default output is `<clone>/target`, also when the clone is directly in the build root. `copy_record.is_build_clone` proves the clone.
The output goes when the clone goes. Verify makes no `.verify` folder for a task clone.
For other checkouts, Verify allocates `<build root>/<repo>/.verify/w-<checkout-path hash>` through `build_folders.py`.
Verify uses the repository name `verify` when it cannot use the Git origin name.
The allocation records the Verify process and updates the use stamp.
On natedev, the sweep uses the rule for unused build output ("Unused Verify output" below).
For the build folder of a worktree or a main checkout, Verify makes a missing `.lint-sweep-used` stamp and refreshes an existing one. It holds the shared build folder lock and makes a missing lock file. If another process holds the lock, Verify prints one line on stderr and waits with no time limit, as Cargo does for its own lock. If the lock file changes during the wait, Verify tries one more time.
Verify makes no lock and no stamp when `.git` is in the output folder or in its parent, because they would change that checkout (`build_folders.in_source_checkout`). It does not refresh an existing stamp there.
A stamp that Verify makes is empty. Only the folder check of the Cargo front writes the checkout path in a stamp, as proof of the assignment. Verify keeps an existing text.
Verify sets both the target directory and Cargo's intermediate build directory to paths under the configured build root.
If it cannot prepare the output, it prints the checkout and reason on stderr and exits 2.

`lint/invoke.sh` keeps each log, peak file and wait file of a run in the `lint-run` tool folder (`LINT_RUN_DIR`).
The script uses `TMPDIR` first, then `CARGO_TARGET_DIR`.
If both are empty, it uses `target` in the Git root or the start folder outside a checkout.
A native Mac offload uses `$TMPDIR/lint-run` in the private folder of the run.
`lint` and `pre_release_checks.sh` remove the folder at their end. After a stop, the next claim in the same parent removes it.
If the claim fails, the step prints one line and ends with exit 2.
Verify gives `lint/invoke.sh` its own `verify` tool folder, so a Verify run has one folder.
The background sweep can outlive the run, so it claims its own `lint-run` folder below its stamp folder.
Two early files of Verify (`verify-plan.*` and `verify-helper.*`) are in the same parent, because Verify makes them before it claims the folder.
Its `verify-exit.*` and `verify-result.*` files are there too, because Verify needs them after the removal of the folder.
Each name holds the process id of the run (`verify-exit.<process id>.<random>`).
A run removes its files at its end, also when it only starts a detached run or refuses its arguments.
After a KILL, the next run with the same parent removes the files whose process does not run, with the `.signal` file of the helper.
Without a next run with that parent, the files stay.
The `verify-tree` tool folder has the same parent.

AWS uses `<build root>/claude/.aws` for large image work and GPU trial inputs.
The `cpu-gate-image` tool folder lasts for the upload scope.
Each `trial-<id>` target folder lasts until the trial removes its inputs.
The full Linux sweep checks each AWS test package in `closure-cache` and keeps the shared folder.

## Paths and names

The build root is `/build` on natedev and `~/build` on the Mac and the Hana AWS guest. The table uses `/build` for the build root.

`config/build_folders.conf` selects the build folder form with `forms.build.<machine>`.
`forms.build.natedev=per-unit` uses numbered copies at `/build/<repo>/<unit>/<number>`.
`forms.build.mac=per-repository` selects the fixed folder at `~/build/<repo>/mac`.
`forms.build.mac-linux=per-repository` selects `~/build/<repo>/mac-linux` for the guest.
The form reader refuses an unknown value or a missing machine entry.

`fixed_repository_build_folder` runs on the machine that owns the build root.
It holds an exclusive folder lease and records the machine, repository, and run unit.
When the lease ends, the folder stays available for the next run.
The Mac has one test claim per repository.
Native Mac offload and smoke runs share the same fixed folder and Cargo output.
Offload saves the exact folder under the start fence for cleanup after a lost connection.
The holder releases the start fence before the receiver and the test start.
The probe, source receiver, test, fetch, and cleanup use the same start fence.
The holder retires the start fence when it clears the folder.
A busy start fence prevents folder clearance.
A retained keep file prevents allocation until cleanup confirms clearance.

Each native Mac run uses `~/.local/state/mac-test/t/<build repository name>` with mode `0700`.
Other Mac targets use `~/.local/state/build-targets/<target>/t/<build repository name>`.
The fixed lease reserves that name for one run at a time.
The folder stays outside the build inventory and the checkout.
The holder checks the parent and refuses a symbolic link at the folder name.

The smoke runner preserves the Cargo output when it prepares the requested commit.
An offload run replaces the content of the fixed folder with the sent source, as it does with the mirror on main. A file that a sender copied there is kept only if a smoke or guest run rescues it first; a KILL in that rescue can lose it.

Allocation can create parent directories and lock files before it checks the registration state.

If fixed checkout registration refuses, run the printed `git worktree list --porcelain` command.

1. Check each listed path for work. Use `git -C <path> --no-optional-locks status` and `git -C <path> log -1` in each associated checkout.
2. If the start mark has no associated checkout, list the fixed folder files and compare them with the source.
3. If a check fails, stop and keep the registration.
4. Save the work you want to keep.
5. Stop Git and offload work on the repository.
6. Clear each leftover, including the registration start mark in the lease.

Each smoke upload uses its own directory.
Cleanup renames the directory before deletion to prevent a late upload.
Recovery can remove the renamed directory if deletion stops.
The smoke worker saves its recovery record before the coordinator permits the keep file.
Each smoke episode has its own Terminal launcher path.
Verify checks the natedev folder form before it takes the local Cargo token.
It supplies the selected route and the outer run identity to offload.
It prints the binary path from the output folder that the runner reports.

Native Mac offload copies source and builds only in the fixed folder.
It holds the repository claim and the fixed folder lease during the run.
It does not read or move a target from an old mirror under `mirror_root`.

The Mac Linux guest uses the default build root `~/build` and the main checkout `~/.claude` for the `gate-runner` user.
The guest gate and hand-made commands hold the fixed folder lease during the run.
The guest gate replaces source from SSH offload and retains its Cargo output.
Recovery clears the keep file for the saved folder after the guest proves the run ended.
The route takes the Mac's repository claim through `mac_run.held` before it contacts the guest.
The guest run holds a separate lock.
The route waits up to `unreachable_wait_seconds` (`build_targets.conf`) for proof that the guest run ended.
After proof, the route releases the Mac claim.
The current API also releases the Mac claim when the wait expires.
The guest run keeps its lock until it ends.
Item 191 B3 will keep the Mac claim at the unreachable bound until the guest proves the run ended.

| Form | Path | Cargo output |
| --- | --- | --- |
| Worktree | `~/worktrees/<repo>/<unit>/<short-name>` | `target` links to the worktree output. |
| Worktree output | `/build/<repo>/<unit>/<short-name>` | The folder holds intermediate and final output. |
| Numbered copy | `/build/<repo>/<unit>/<number>` | The copy holds the fixed source and a real `target` folder. |
| Task clone | `/build/<repo>/<unit>/<word>-<suffix>` | The clone holds its source and a real `target` folder. |
| Fixed repository folder | `~/build/<repo>/<machine>` | The folder holds the source and a real `target` folder. |
| Main output | `/build/<repo>/main` | Local main checkouts link `target` here. The Hana guest creates no main checkout `target` link. |
| Source folder of a copy run | `/build/claude/main/copies-source`, `copies-source-2` and so on | The folder holds the frozen source, not Cargo output. |
| CI | `/build/<repo>/ci/<number>` | Each number has a runner folder that also holds the runner's home. |

The main checkouts stay at `~/rust/<repo>` and `~/.claude`. A `main_checkout.<repo>` setting in `build_folders.conf` selects another main checkout, with a `.<machine>` override: `nixos` is at `/etc/nixos` on natedev and at `~/nixos` on the Mac. Only a lower-case repo word with no dot can have the setting. `worktrees.py migrate` also scans each configured main checkout whose origin gives its repo word. The repo word is the last part of the Git origin path without the `.git` suffix. The local alias for `claude_commands` is `claude`. The path has no showrunner component.

The Hana guest stores its shell cache under `<build root>/hana/main/shells`.
The Mac Linux guest stores its affected-module fact cache under `<build root>/claude/main/gate/affected-module-facts.sqlite` and holds the main output lease during use.
The guest copies the cache through the default gate state folder in the run. It skips the cache when `GATE_STATE_DIR` is set.
Each numbered copy uses its own real `target` directory.
A task clone has the path form of a worktree output. Its task record (`.scratch.json`) makes the difference.
`copy_record.is_build_clone` reads that record, and the record must name the exact path.
A clone counts as no finished worktree output, and only its task or its owner ends it.
A unit rename leaves the clone in place. It also leaves a folder with `.git` at its top, with or without a record.
A clone and a worktree cannot take the same name: each one refuses the name of the other.
A clone from a unit uses the unit's current name. A clone without an owner uses the unit word `.clone`.
The repo word is the upstream name, also for a source with a local origin. A source without a usable origin uses the repo word `clones`.
An older clone directly in `/build` has the owner in its name (`clone-<owner>.<word>-<suffix>`) or no owner. The same commands list and remove it.
`copies.py run` puts its source folder beside the `test-runs` folder of the main output.
It waits up to `locks.probe_wait_seconds` while another program holds the main output name. A checkout change waits with the same limit.
Each `r*` test run folder lives in `test-runs` in the checkout's build output, for example `/build/claude/main/test-runs` for `~/.claude` on natedev; a checkout without a model output uses `$TMPDIR/test-runs` (see `merge-gate-and-test-speed.md`).

The unit word names the unit. Use a unit word for only one active unit. A new unit can reuse a retired unit's word. The folder rules reserve `main` and `ci`.

A short name is one nonempty path component. It must contain a character other than an ASCII digit. The tool refuses `.`, `..`, slashes, and NUL characters. A short name must be free within its repo and unit. A copy number is a positive decimal integer without leading zeroes.

A new unit uses `worktree` as its main short name and the unit name as its main branch.
Existing units keep their recorded branches.
A style production uses `worktree` as its main short name and `<style>-worktree` as its standalone branch.

## Worktree commands

- `worktrees.py make <repo word> <unit> <short-name>` creates the source, the output link, and the worktree record.
  It uses the main checkout for the repo word and checks its origin.
  It reads the local staff record once.
  It uses the working directory's staff row first, then the session's staff owner.
  It refuses if neither lookup finds a row or the supplied unit differs from the owner's current name.
  It creates the branch `<unit>-<short-name>` from the main checkout's HEAD.
- A phase that runs beside the current phase uses a model worktree.
  The director creates it with `worktrees.py make <repo word> <unit> p<phase id>`.
  The director uses a distinct short name `p<phase id>` for each phase.
  The director runs `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish <path>` when the merge notice says the phase is on main.
  `phase_reservation.py claim` accepts the unit's home worktree or a model worktree.
  The command records the path only for a separate model worktree.
- `worktrees.py move <path> <unit> <short-name>` gets the repo word from origin and prints the new path.
  The move keeps the Git worktree entry and branch.
  It refuses a numbered build copy before it reads the move record.
  It updates the worktree and staff records and leaves the old worktree path absent.
  It holds the locks at the old checkout and output names before it moves the checkout.
  A held lock or a lease with an active or unknown owner prevents the move.
  It removes an empty old output or moves a nonempty output to a free destination on the same filesystem.
  It reports the path of a nonempty output that it cannot move.
  It removes the original lease and lock files for each name that it clears.
  A resume can use the staff worktree or follow the move journal to the new path.
  The move renames the Claude transcript and session temp folders to the project name for the new checkout.
  It refuses an occupied project destination unless it is a link to the source.
  A unit rename keeps both folders if the old and new paths both contain real project or temp folders.
  It leaves previous links at the source in place.
  It refuses a live session that can use a project folder.
  A unit rename lets the live director keep its project and temp folders at their old paths.
  Another live session can still prevent the move.
  The move refuses a working directory or an open file in an old session temp folder.
  A unit rename skips this check for temp folders that it keeps in place.
  A failed publication restores the project folders and replaced links.
  A retry resumes from the move record.
  If a prior copy stopped before it recorded the stage identity, a retry reports that stage and makes a fresh copy.
  A managed unit rename uses `unit_folder_rename` to move the unit's source and build folders together.
  It removes the lease and lock files for the checkout and output names that it clears.
  It removes the old source folder and the old build folder of the unit when both of these are true:
  - The folder is empty.
  - The folder is the one that this rename moved. The rename journal saves its device and inode at the first try.

  Each other old folder stays, and the rename prints `kept for a manual removal list: …` for it.
- `worktrees.py next-flat` lists one old path with its kind, staff owner, fix command, and the count of other items.
  It lists old links first, old flat checkouts second, and unused folders last. It sorts paths within each kind.
  A folder with no checkout, model path, staff location, or live session start path is unused.
  For such a folder, it prints `rm -r -- '<path>'` with shell quoting for the path.
  It reports only the largest unused folder in each unused subtree.
  An unused checkout with an occupied destination uses `git worktree remove`.
  It names the missing information when it cannot give a fix command.
  Add `--json` for one JSON object. An empty result has `left` set to zero.
  The command reads the paths and records. It does not execute the fix.
- `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish <path>` removes a finished worktree, its assigned output and its branches. [Worktrees](worktrees.md) gives its checks.
  Retry with the checkout path if the output stays. If the record is gone, use the output path to remove only the output.
- `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py remove <path>` reports the checkout and its assigned output for manual removal.
  `worktrees.py retire <unit>` lists the unit's build folders for manual removal.
- `worktrees.py migrate --list <file> --dry-run` prints the plan for the listed worktrees without writing files.
  Each list row supplies `<path> <unit> <short-name>`.
  Use the exact staff unit name for `<unit>`.
  If staff or the worktree record identifies the owning unit, use that unit's name.
  For example, use `unit-board` for the staff path `sdlc/unit-board`.
  The command refuses a unit word with an added machine, repo, or production prefix.
  The command refuses a row that names a numbered build copy.
  Omit `--dry-run` to apply the plan and resume saved moves for the selected worktrees.
- `worktrees.py migrate --all --dry-run` prints the plan for the full switch.
  Add `--list <file>` to supply names for specific worktrees during the full switch.
  Omit `--dry-run` to apply the full plan, resume saved moves, and link main output.
  Moved worktrees of retired units have no assigned output.
- `worktrees.py migrate --repo <word> --dry-run` prints the plan for one repository.
  `<word>` is the repo word (`build_folders.repo_word`).
  The plan has the main checkout, its worktrees, its scratch clones, and its saved moves, and it links the main output as `--all` does.
  `--list <file>` supplies names, as it does for `--all`. `--repo` and `--all` do not go together.
  This form takes no Mac claim on any machine.
  An unknown repo word (`UnknownRepoWord`) prints one line, `migrate --repo <word>: <reason>`, and exits 2. Other errors keep their own text and exit status.
  `--repo` exits 1 when it keeps a checkout of that repository, so a loop can see the keep. `--all` keeps its exit status.
  Keeps that need no work do not count: `main checkout stays in place`, `already moved`, `already at the destination`, and `already moved; defer output: archive the old build root first`. A deferred main output is not a keep.
- `worktrees.py migrate --repo <word> --host mac` runs on natedev only (`remote.local_machine()`) and migrates that repository on the Mac.
  It holds the repository's Mac claim on natedev (`mac_run.repository_claim`, target `mac`, kind `mirror`, what `migrate --repo <word>`).
  The claim id has the `mac-linux-` prefix, so the Mac activity watch does not release it. The holder releases it.
  The claim identity comes from natedev's main checkout for `<word>`. Without that checkout, the command prints `migrate --repo <word>: <reason>` and exits 2.
  Inside the claim it runs `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py migrate --repo <word>` over ssh to the `host` of the `mac` target.
  The ssh options are `mac_linux.SSH`, which include `ServerAliveInterval=15` and `ServerAliveCountMax=2`, so a dead link ends ssh.
  It prints the Mac output and returns the Mac exit status.
  ssh runs in its own session with its input from `/dev/null`, so a terminal or pane signal does not reach it.
  natedev waits for ssh inside `cancellation.defer_cleanup_signals()`, so SIGINT, SIGTERM and SIGHUP take effect only after ssh ends.
  ssh starts inside that block, so it inherits SIGINT, SIGTERM and SIGHUP blocked. These three signals stay pending at the ssh pid. Other signals, such as SIGQUIT or SIGKILL, end ssh. Then the claim ends while the Mac run can go on.
  After ssh ends, SIGINT raises `KeyboardInterrupt`, and the claim block releases the claim. SIGTERM and SIGHUP end natedev without the release. The next `live_claims` read removes the claim, because its pid is dead.
  The claim is released at the end, also when ssh fails.
  Limit: the claim covers the Mac run only while ssh lives. If the link dies, ssh ends and the Mac run can go on without the claim.
  Limit: SIGKILL ends natedev at once. ssh and the Mac run go on, and the claim counts as ended because its pid is dead.
  The process scan and the Cargo flocks on the Mac always guard each target, with or without the claim.
  A busy or refused claim prints `kept: <word>: <reason>`, for example `kept: origin: mac is busy with native Mac run`. It exits 1 with no ssh.
  `--dry-run` takes no claim, needs no natedev main checkout, and passes `--dry-run` to the Mac.
  `--host` needs `--repo`, takes no `--list`, and is refused on the Mac.
- Before migration links a real `target` folder to its output, it checks the target.
  This applies to a main checkout and to an already moved worktree whose `target` is a real folder or is missing.
  Migration links the worktree to the output in its record.
  If the record has no output assignment, migration leaves the target in place and reports `already moved`.
  A linked moved worktree prints only `output <checkout> -> <output>`.
  1. Migration takes a non-blocking exclusive flock on each Cargo lock (`sweep.LOCK_NAMES`) at any depth under `target`. The walk reads only folder and file names. It stops at a folder with a lock and skips Cargo output folders (`sweep.HASHED_DIRS`, `incremental`, `doc`). A held lock keeps the checkout as `kept: <lock> held`.
  2. A process scan of the target must find no holder. A holder keeps the checkout as `target in use (pids …)`. The flocks come first, so a cargo that waits on one keeps the lock file open and the scan finds it.
  3. Migration holds the flocks through the rename and the link.
  Migration moves a `target` only when it was a real folder at the start of these steps. A `target` that appears after the check is not moved: migration keeps the checkout as `kept: <target>: expected a link to <output>; retain the existing path`.
  When the output is not empty, migration moves the target to `.saved-target-<checkout name>-*/target` beside the checkout instead.
  Migration defers SIGTERM, SIGHUP and SIGINT from each rename to its link (`cancellation.defer_cleanup_signals`), so a stop does not leave the checkout with no `target`.
  If a new `target` appears between the move and the link, migration keeps the checkout as `rerun: …`. The reason names the folder that holds the earlier target: the output, or `.saved-target-<checkout name>-*/target` when the output was not empty. Run migration again.
  If the link fails for another reason, migration moves the target back from the output to where it came from and keeps the checkout as `kept: <error>`. If the move back also fails, the target stays in the output, and the next run links it.
  Each later run reports each `.saved-target-<checkout name>-*` folder as `kept for a manual removal list: …`. This applies to each selected main checkout and moved worktree, before any defer or keep.
  It also reports each older `.saved-target-XXXXXXXX` folder beside such a checkout. That form names no checkout, so a run reports each folder once, also when many checkouts share the parent folder.
  A held or changed build-folder lock keeps the checkout as `kept: <output>: the build folder lock is held. Rerun when idle`.
  In each case migration goes on with the next checkout.
- `worktrees.py old-links` lists legacy links and the live sessions that use them.
  `--remove-unused` removes a link only after a completed move with a verified destination and no possible live user.
  Unreadable session evidence or an earlier link through that path keeps the link.

While `/build/claude/scratch` exists, `move_worktree` and migration defer the new build output link for live `claude` units.
Migration also defers the `~/.claude` main output link to `/build/claude/main` while `/build/claude/scratch` exists.
Both publish the checkout and its record at the new path.
They write the checkout record before they record the move as `relocated`.
Cleanup keeps a branch that Git registers in any worktree.
The move record stays open and the tool prints `defer output <new>: archive the old build root first`.
Until the move finishes, `make` reports the moved destination as occupied.
After the archive, repeat the same move or run migration to link the output and record its assignment.

For a worktree without a list row, migration first checks staff ownership.
It recognizes a producer's name in a worktree record or a model folder.
It then checks the folder name, the worktree record, and the commit subject in that order.
It can remove known machine, repo, and production prefixes from old names to find the staff unit name.
When these sources give no unit, the branch can supply it.
A model folder belongs to its unit when the branch is exactly `<unit>-<short>`.
For an old folder, the branch must end with the short name that migration derives from the folder.
Migration prints `unit unknown` when the branch and short name do not match.

Migration derives the short name by removing known repo, checkout, machine, production, and unit words from the old folder name.
It uses `worktree` if the result is empty.
For a result made of digits, it tries the branch name with the same words removed.
It adds `p` if the name still contains only digits.

When another branch occupies the destination, migration checks the source for local changes.
A clean checkout is unused if its tip is on `origin/main` or in the occupant branch.
`next-flat` reports it as an unused folder with a `git worktree remove` command when no staff or live session uses it.
Removal needs Nate's go.
For other occupied destinations, migration keeps the source and prints `short name occupied at <path>; the new name waits for nate`.

Migration prints a `unit_move.py move-folder` command for each old showrunner checkout, including the Hana merge checkout.
The command names the staff row and the destination `~/worktrees/<repo>/<name>/worktree`.
Migration prints a plain `worktrees.py move` command for an archived showrunner checkout when the session records show no live use.
`next-flat` reports the same commands.
Each command needs Nate's go.
Migration leaves these checkouts and sessions in place.
It keeps the user's `~/worktrees/nate_style-message-clarity` checkout.
Tool-owned checkouts, such as Claude Code worktrees and temporary gate checkouts, stay with their tools.
The merge checkpoint gate checkout `<workspace>/<repo>/<merge unit>/gate` links its `target` to `<roots.build>/<repo>/<merge unit>/gate`.
Each gate start cleans the checkout with `git clean -ffdx` and then makes the link again, so Cargo writes only to the build disk.

Migration keeps build unit folders, numbered copies, CI runner folders, and main outputs. It keeps checkouts that contain the build root or a build repository folder. A legacy scratch clone stays with its linked worktrees if migration must keep one of them.

Both modes plan again when a saved move still has its original source.
Only execution removes that saved record.
Execution lists any staged copy for manual review and keeps the copy on disk.
A previously published copy stays with its record for review.
Migration marks a saved move finished when both paths are absent and it has no backup or staged copy.
For a relocated move, a dangling old link to the recorded destination also means both checkouts are absent.
`next-flat` reports that link for removal with Nate's go.
A dry run reports the change to the record.
A move with an unverified source identity stays with its record.
Finishing a move creates no link at the old path.

A clone stays if its current linked checkouts differ from the planned set.
A move renames the checkout into the destination only when both paths are on the same mount.
A move across mounts copies the checkout and renames the source into the backup.
This includes bind mounts of the same filesystem.
The move makes the stage itself and copies only into that open folder.
Each copy tool writes to `.`, with the open stage as its working folder.
After relocation, recovery continues with publication and repair.
Recovery repairs nested linked checkouts at their paths under the verified destination.
Both modes plan from the Git registrations that recovery would produce.
Execution writes the repair.

Migration keeps a source if a process uses it as its working directory, root, or executable. It also keeps a source if a process opens or maps a file in it. Both modes check the locks without waiting. A held lock keeps the source and adds the reason `kept: <lock> held`.
On Linux, migration reads the mount table to find alternate paths to each checkout through bind mounts.
It checks all these paths for process use.

Migration scans the sources together and checks each source again before source relocation. The scan cannot stop a process that enters the source after the scan. The pass ends with `moved N, kept in use M, kept K`. The dry run uses `would move`. Run the same command again later to move kept folders.

Linux migration uses `process_paths` to scan each live process and its threads.
On the live `/proc`, the scan can skip a thread after it reads the leader without errors or ignored descriptors.
It skips the thread only when `kcmp` confirms that it shares the leader's descriptor table and filesystem state.
The comparison runs before the scan reads the thread's status.
The scan reads the other threads if the leader has exited or the comparison fails.
After `EACCES` on the leader or on a thread, the scan first checks whether the task has a permitted capability the caller lacks.
If it has none, the scan checks the owner of that task's working directory link in `/proc`.
Either check can explain why the kernel hides the paths. A thread can hold a capability that its leader lacks.
The kernel also refuses `kcmp` for such a thread, so the scan cannot read whether it shares the leader's paths.
A hidden thread counts as a hidden process, the same as a hidden leader.
Migration prints `not checked (hidden by the kernel): <pid> <comm>` once per hidden process.
On Linux, migration repeats a scan that finds unreadable processes.
A process that becomes readable can still block a move if it uses a checkout.
A PID that no longer exists does not block a move.
An unreadable PID that still exists keeps every candidate.
An incomplete process scan keeps every candidate on either host.

Migration holds busy claims and copy leases through source relocation. A copy request waits for another process to release the unit allocation lock. A second request from the same process fails immediately.

Both `move` and migration hold busy claims and copy leases during a copy and until the source reaches its backup.
They check for processes that use the source before the copy and before they move the source to its backup.
They compare source entries before and after the copy. A change makes them discard the staged copy and keep the source.
If another process creates the destination during the copy, the move stops and reports the occupied path.
If the source is already in the backup, a retry can publish the verified stage after the destination becomes free.
Full migration and `--repo` migration report each legacy scratch backup that recovery still needs and exit with status 1. `--repo` reports only the backups of its repository.
For a linked checkout, Git starts repair from the saved Git entry so it can update a relative `.git` pointer.
The copy includes only tracked files from a real `target` folder.
The move renames an untracked `target` into an empty or missing assigned output when the paths permit a rename on the same filesystem.
If a copy cannot reuse the old `target`, the move keeps and reports it in the backup.
If a rename of the checkout for a live unit cannot reuse the old `target`, the move saves and reports it beside the checkout.
A rename of a retired unit's checkout has no output, so a real `target` stays inside the moved checkout.
If Git tracks files in `target`, the move keeps and reports any existing `target` at the new checkout.
The checkout record has no output assignment in this case.

## Cargo

The Cargo front reads `folders.check` in `config/build_folders.conf`. The setting is `report`. In both `report` and `enforce`, it repairs a missing or incorrect `target` symlink for a recorded worktree. It also recreates missing output for an assigned worktree or a main checkout with its expected link. It updates the use stamp under the build folder lock.

A real worktree `target` stays in place. `report` warns and lets Cargo run when the folder check finds a legacy or unassigned checkout, a real worktree `target`, or mismatched Cargo paths. `enforce` refuses the same calls. `report` records each such call as a `folder_check` row in the build log, with the reason and the folder, so the count of calls that `enforce` would refuse is known. Both modes refuse a repair that fails. The ordinary check skips `cargo install`, calls in an existing build scope, and nested calls that inherit the check marker.

A Cargo call in an existing build scope starts no Python and uses no queue. When its `target` link names the assigned folder, the shell makes a missing stamp under the shared build folder lock. That stamp is empty. The shell also refreshes an existing stamp. If the stamp has other text, or if the Git configuration is newer than a stamp that names the checkout, the shell empties the stamp. The time is then the time of this use, and the old proof is gone. The shell first makes a missing lock file and a missing output folder. A Cargo configuration file or a Cargo argument does not stop these steps. The shared lock stays until Cargo and each child process that inherited the lock end. When another process holds the exclusive lock, the shell makes nothing, but it refreshes an existing stamp without the lock. The sweep reads the stamp again directly before it renames an unused output, after its last walk of the folder. If a build used the output meanwhile, the sweep keeps it. A very short time stays between this read and the rename: a use in that time does not stop the removal. The shell makes and refreshes no stamp when `CARGO_TARGET_DIR` or `CARGO_BUILD_TARGET_DIR` selects another folder, or when `.git` is in the output folder or in its parent. Outside a build scope, an empty stamp starts the folder check, which writes a new proof.

A full `cargo clean` for an assigned worktree or linked main checkout empties its output folder and frees the disk space. It keeps the folder and the `target` link. The front takes the folder and Cargo output locks before deletion. A narrower clean or a clean in a numbered copy uses Cargo's own clean command.

The Cargo seed is absent. The first test build of a new Hana worktree takes about 3.5 minutes more without it. The shared `sccache` stays warm.

## Detached stage removal

`tool_folder(..., detached_removal=True)` hands the delete of a finished tool folder to a removal service (List 2858).
Only the `copies-source` snapshot of `copies.py` uses it, so the run ends without a wait on a large delete.
1. Cleanup renames the folder to its `.removing-<pid>-<hex>` stage and keeps the stage record in the lease.
2. Cleanup releases all locks and names before it starts one user service with `systemd-run --user --collect --no-block`.
3. The service runs `~/.claude/scripts/lib/build_folders.py remove-stage <source> <stage> <device> <inode>`.
   The live checkout supplies the script and its configuration even after Verify removes its script copy and worktree.
4. The service removes only the matching stage beside the source. It accepts no list or pattern.
   On refusal, it prints `kept <stage>: <reason>` and exits 1.
5. If the live script is missing or the service fails to start, cleanup prints the reason and removes the stage in the same process.
   If a check prevents removal, cleanup names the failed check.

On other platforms and in test runs, the caller removes the folder in its own process.
`RemoveStageTests` checks the service command, local removal, refusal reasons and the files of a stopped removal in Bubblewrap.

On Linux, the full unused-folder sweep checks unfinished removals in the build root, in each repository folder, in each unit folder and in `/build/claude/main`.
It looks in no other `main` folder and in no `ci` folder. It also looks in no unit folder of the form `p-<suffix>` (a temporary build).
`.verify` is the only unit folder with a name that starts with a dot in which it looks.
In `/build/claude/main`, it completes the stopped removal of a source folder. The Git data of the source does not keep the stage.
In a unit folder, it completes a stopped removal of worktree output. In `.verify`, it completes a stopped removal of a Verify output.
The removal of a numbered copy completes the stage of that copy.
In a unit folder, the stage of a task clone gets the same Git check. With Git data it stays, and its own removal (`scratch.finish_removal`) completes it. Without Git data, the sweep completes it.
A stage in a unit folder that holds `tmp/cargo-berth-templates` and no other Git data is of the kind `cargo-berth-output` (the rule is below). It waits for the approval and the proof record of that kind.
In `.verify`, that place is no exception, so Git data there keeps the stage.
A stage in a unit folder with other Git data stays. It gets a row for a person with the reason `a stopped removal of this folder holds Git data`.
A stage with content and no valid lock or lease also stays. Its row for a person has the reason `a stopped removal of this folder has content and no valid record`.
A lock or lease that is a link or has a second link is not valid. A lock file of another user is not valid. A stage whose lock a program holds gets no row.
A stage folder that the sweep user cannot open gets the same row for a person, also when a program of another user holds its lock.
It lists each ready stage before it removes anything.
In remove mode, it checks each stage again under its lock and completes one removal at a time.
A stop request leaves the remaining stages for the next sweep.

A stage with content needs a free, marked lock and a valid lease with the device and inode of the folder.
A keep file, a protected folder, an unsafe mount or a busy child lease prevents removal.
A stage whose folder is absent or empty needs only a lock file that the sweep can lock (`build_folders._finish_empty_stage`). The lock file is empty or has the lock mark.
The sweep checks the keep file again immediately before the delete.
The sweep then deletes the empty folder, the lease, the temporary lease files (`.lease.json.<id>.tmp`) and, as the last file, the lock.
It does not wait for a lock that another process holds. The stage stays for the next sweep.
A process that waited for the deleted lock file finds the change and refuses.
The sweep never creates a missing lock or lease for these stages.
The sweep records the folder size when it removes the folder.
A remover deletes the lease and then the lock of its own stage after the stage folder is gone. It holds the lock for both deletes.
A stage that stays keeps both files, so a later removal can use them.
If the disk has no space for the lock mark, the remover deletes the empty lock and keeps the folder at its own name.
If the remover stops before it marks the lock, or gets a refusal for the lock, the empty lock stays. The full unused-folder sweep deletes it.
If metadata cleanup fails, the sweep reports the reason and returns an error.
A later sweep can remove the metadata without a second removal record.

Run `scripts/lib/py scripts/lib/build_folders.py unfinished-removals` for a read-only list.
It shows the allocated bytes and the reason each stage stays. It does not follow symbolic links.

## Build folders of retired units

On natedev, the unused-folder sweep reads completed retirements. The Mac skips this rule. It excludes names that staff or an open retirement still uses.
A pause or exit does not retire a unit.
The sweep lists retired unit folders under a separate rule at any age.
The approval text reads "build folders of retired units, with a hidden copy of commits that are not on main".
Removal needs remove mode, proof from three lists and nate's approval of the rule.
The listing reads the outputs of the staff homes, the process paths and the runner uses one time for all folders (`finished_output.RetiredOutputFacts`).
If one of these reads fails, each folder that needs it stays with that reason.
The removal reads each fact again for its folder under the locks.

The sweep checks the name again under the removal locks.
The sweep holds the staff lock only to check and delete a retirement record.
It keeps output if the worktree remains or the sweep cannot check its parent.
It accepts only marked build locks or empty old locks.
It checks the lock contents and keep file again before it removes the lock and lease.
It checks the copy lease before it asks Git about unsaved work.
The checks for leases, locks, mounts, keep files, staff homes, borrowers and processes still apply.
A build folder or a numbered copy that holds a lint copy stays.
A numbered copy with uncommitted changes or ignored files that tools cannot recreate stays.
The sweep removes a copy of an active unit only if its commits pass the check in `copies.md`.
If HEAD fails that check for a retired unit, the sweep can still remove the copy after it saves HEAD.
The list and the dry run show the commit count and the proposed ref.
Before the first removal, the sweep saves each tip in the main repository under `refs/rescue/discarded/<unit>-<number>/<first 12 commit ID characters>`.
It checks the ref and all reachable objects. It checks HEAD, the checkout and the retirement again under the removal locks.
The copy stays if any check or the save fails.
After the saves, the sweep sends one message to each producer with all its commits. Then it removes the folders.
The message gives the folder, the unit, each full commit ID and first line, the repository, the ref and a Git command that makes a branch.
The retirement record names the showrunner of the unit. `producer_map.producer_for` gives the producer of that showrunner.
The holder of the `kept-branches` duty gets the message if the record has no showrunner or no live producer is on record.
Exit 0 of the sender accepts the message, also when the sender keeps it for a batch.
Exit 1 accepts the message only if the output confirms `QUEUED`. Another result or a timeout is a failure.
If the message fails, its folders stay and the sweep prints the reason. The next sweep sends it again. The other folders continue.
The sweep removes a copy only if HEAD is still the commit that the message named.
If HEAD changed, the copy stays with that reason. If the commit has no valid record, the reason is "no message names its commit".
A list-only run saves no commit and sends no message about commits.
A separate Git store, a shallow repository or an alternate object store prevents this save.
The sweep keeps unknown files. It releases unused lock and lease records and removes empty unit folders.
Only a full sweep can delete a retirement record.
All current and former names must be free and absent from every build repository.

## Numbered copies and removal

Use a numbered copy for tests and proofs that need a source copy.
Run `~/.claude/scripts/lib/py ~/.claude/scripts/lib/build_copies.py run --source <worktree> --commit <hash> --work <word> --purpose <word> -- <command>`.
The command uses the same staff lookup as `copies.standing`.
A worker uses the name of its owner and the name of that owner's parent.
The command refuses a caller without a staff row.
The optional `--unit` and `--showrunner` flags must match the staff names.
The director creates a model worktree for a trial project.
Workers use `scratch.py new --worker` only for downloads and other files unrelated to builds, tests, gates, or source copies.

`build_copies.take_copy` takes the lowest free existing number for the repo and unit.
If none is free, it takes the smallest unused number.
A worker has no fixed number.

`run` takes the copy, then replaces itself with the small Bash of `scripts/lib/build_copy_wait.sh`.
The pid stays, so the lease still names the live owner. Bash keeps each lock open while it waits.
Its memory stays below `wait_memory_limit_kb` in `config/waits.conf`.
`scripts/lib/build_copy_wait.py` does the two Python steps:

- `start` restores the signals and the environment, keeps only the locks of the command, and becomes the command.
- `finish` ends each program that the command left, releases the copy and removes the private Git reference.

Bash runs both steps through a descriptor that is open before the wait, so a revert does not break a run that waits.
Ctrl-C ends the command and releases the copy with exit code 130.
TERM ends only the waiter. The programs of the command keep the locks until they end.

The scan uses the standard Git ignore rules.
The maker skips a copy with untracked directories outside those rules.
The maker saves work in `refs/rescue/` before it checks out the requested commit.
The rescue includes ignored files outside the tool output folders.
The maker keeps the copy's real `target` folder.
Nightly tests of main use the merge unit's numbered copies.

Copy `1` has sibling files `1.lock` and `1.lease.json`.
The lease records the checkout path, holder, source, commit, and directory identities.
The kernel lock determines when the copy is free.
The owner passes the lock descriptor to children.
The last holder releases the lock when it closes the descriptor.

The held copy inventory skips a free copy without reading its lease.
It reports an unknown lease when it cannot check the lock, the folder, or a held copy's lease.
Using a copy still requires a prepared source record.

A copy folder can be gone while its lock and lease files stay, for example after a hand removal or a killed maker.
That pair uses no Git objects, so the borrower scan skips it when its lock is free and the lease marks no removal.
A pair whose lock is held stays an unreadable record, because a maker can be creating the copy.
A lease marked `removing` stays a pending removal record, because its Git directory can remain.

The Nix environment check uses the lease to verify the numbered copy's `.envrc` against the recorded commit in a trusted source. Style lint passes its copy lease to the verifier. Legacy temporary cleanup excludes these folders and their lock and lease files.

`lint/sweep.py --unused-folders` uses each folder's `.lint-sweep-used` stamp. The cutoff is two days. The sweep checks the age again under the folder lock.
For a numbered copy, the stamp, `target` and each direct entry in `target` must have modification times at or before the cutoff.
The sweep reads no deeper for this check. It follows no links.
If `target` is absent, only the stamp sets the age. A link at `target` or a read error keeps the copy.
Reads and Git index writes do not count as use.
The sweep keeps folders without a stamp, except for an unfinished numbered copy with `ready` false.
For that copy, it checks the lease time and the copy record.
The sweep keeps folders in use and CI folders. It lists eligible folders and keeps unit and repository parents.
A sweep of all managed repositories on Linux with `removal.mode=remove` gives a stamp to each worktree or main output that has none (`scripts/lint/first_marks.py`). It does this after the worktrees step and before it judges a build folder. It gives none to a Verify output. A dry run, a report run and a sweep of one repository give none.
The sweep makes no lock and no stamp when `.git` is in the output folder or in its parent.
The time of this first stamp is the end of the last build step that the build log index records for the folder or a path in it. A step can also record the `target` link of a checkout. That step counts only for the folder that the link names now. The time of the folder, its `.rustc_info.json`, `debug` or `release` replaces it when it is newer.
A folder that no build step names gets no stamp and stays. The sweep never replaces a stamp. It skips a folder whose build folder lock or Cargo lock is held.
A Cargo call in a build scope that starts before the sweep makes the first stamp, while the sweep holds the lock, does not refresh it. The next Verify or Cargo call refreshes it.
The sweep updates and reads the index only when a folder has no stamp. Code that cannot update the index gives no stamp.
The sweep lists folders with `build_folders.form_folders`. It skips links, root exceptions, protected names and `old-*` folders.
After a successful push to `main` through `land_main.push_to_origin`, the helper checks the effective push URLs of `origin`.
It uses the repository name in each push URL to find the configured main checkout.
It submits one sweep of the merged branches if that checkout's effective origin URL names the same destination.
The command is `sweep.py --unused-folders --repo <main checkout> --branch=<name>`, with one `--branch` for each merged branch. One sweep covers all branches of the push.
Git gives the merged branches (`output_sweep_request.merged_worktree_branches`). A branch is merged when the new main contains its tip and the old `origin/main` does not. The branch must also have a linked worktree.
The push reads the old `origin/main` before it starts. If the main checkout does not have both commits, the merged branches are not known.
With no known merged branch, the helper submits no sweep. It prints `lint sweep: <main checkout>: <reason>; the timer sweep covers all folders`.
Local paths and file URLs without a host must resolve to the same path.
All other URLs must match exactly.
The helper also checks pushes from standalone clones and pushes to `main` when the default branch has another name.
Retirement submits a sweep of the whole repository (`--repo <main checkout>` without `--branch`) after it confirms the primary checkout is gone.
Low build disk is one more trigger. After each measurement, `buildlog disk` calls `sweep.start_low_disk_sweep`. When the free space of the build root is under `sweep_build_floor_gib.<host>`, it starts the sweep of all managed repositories (`output_sweep_request.submit_low_disk_sweep`). The sweep lock keeps a second sweep from running. `LowDiskTriggerProofTests` proves in bubblewrap that the trigger runs the same sweep and that the sweep removes only what its list names.
The sweep after a push judges only the worktrees of the merged branches. It ends each finished one with its build folder and its branches. It judges no build folder. It leaves all other folders to the timer sweep.
The sweep after a retirement judges the repository's registered worktrees and build folders.
Each sweep judges and ends the finished worktrees first, before it judges a build folder. So a push to main ends its finished worktrees at once.
A sweep after a push or a retirement that finds the sweep lock held stops. The merged worktrees of that push then wait for the next timer sweep, which covers all folders. The printed line says this.
The borrower check can read Git metadata outside the repository.
The push and retirement wait only for submission. A sweep failure stays separate from the push or retirement result.
Only one unused-folder sweep runs at a time. Each run that reads build folders, except `--dry-run`, holds `unused-folders.lock` in the lint sweep state folder. A second sweep of one repository prints one line and stops before its first check. A second whole-disk sweep waits up to `disk_cleanup.lock_wait_seconds` (`lint.conf`) for the lock. It stops if the lock stays held.
A sweep that starts in a natedev build hold prints one line and stops before it reads a build folder. This rule covers the timer sweep, the sweep after a push or a retirement, the low-disk sweep and the daily sweep. A full disk makes no exception. A `--dry-run` starts in a hold too.
A whole-disk sweep checks the hold again when it gets the lock. A sweep that already reads folders continues when a hold starts.
The sweep saves no request. The timer starts a sweep of all managed repositories each two hours. The first timer sweep after the hold covers the folders of each sweep that did not start. It does not do the full judgment of the daily sweep (`--judge-all`). That judgment waits for the next daily sweep outside a hold.
A hold of only the Mac does not stop the sweep.
A run started from the command line reads each later module from the commit that was installed at its start. So a new version of the code does not change the checks of a run.
A push to main starts `tips.py landed` by `systemd-run --user`. When a merged branch has a worktree, it also starts the sweep the same way. In a test run, each start needs a `systemd-run` stub in the test folders. With the real `systemd-run`, `output_sweep_request` starts nothing and prints `lint sweep: submission failed: … a test run starts no real detached sweep`.
The nightly sweep (`--all-machines`) sweeps only natedev, with all managed repositories.
With `removal.mode=report`, the sweep publishes the list and keeps every folder.
Each sweep, including a report run, sends at most one message to the `build-folder-sweep-alerts` duty holder.
The message lists new kept folders and their reasons in path order.
The sweep records each folder identity and reason type in `~/.local/state/removal-lists/sweep-keeps`.
After the sender accepts the message, the sweep skips that combination until the folder clears or the reason changes.
Before it creates a rescue ref, the sweep writes a pending record in `~/.local/state/removal-lists/sweep-rescues`.
The record keeps the address that accepted the message about the commit, so a later sweep does not send that commit again.
If the sweep cannot save that address, it prints "cannot mark" with the record and the reason. The accepted message still permits the removal.
The sweep removes the record when the folder is gone.
The sweep retries a failed send. The message key covers all entries.
If the list exceeds the message limit, the sweep saves the full list beside the failure markers.
The message gives the remaining count and the file path.
The duty holder also receives nightly sweep failures.
A run that keeps the whole build root (`kept, not listed: <root>`) records a failure for the root. The second such run in a row sends one notice. A run whose checks list the root clears the count.
A finished worktree with uncommitted work needs a person.
An expired numbered copy needs a person for uncommitted work or ignored files that no tool makes again.
It also needs a person if a commit fails the check in `copies.md`.
The sweep prints a "kept" line for each such copy on each run.
A guard refusal or an incomplete removal needs a person when the next sweep finds the same failure for the folder.
For a finished worktree, an origin that gives no answer, a refused deletion on origin and other commits on the origin branch are such failures.
Report mode runs the claim checks for expired numbered copies and records guard refusals such as protected mounts.
These checks (`build_copies.assess_unused_build_folder`) leave out the borrower check. Each removal of a numbered copy does the borrower check.
For a copy that holds Git objects, the borrower check reads each folder below `/session` (`scratch.temporary_repositories`). One process keeps the answer for `git_timeout_seconds` (`copies.conf`). The sweep judges the session folders directly before their removal and removes the copies directly after it, so one search serves all three. If these steps take longer than this limit, the sweep searches again. While the kind `idle-copy` has no approval, the last step does not do this search. With the approval, the sweep removes the copies, and the removal does the search.
In remove mode, the sweep also records guard refusals that occur during removal. A held lock is a normal wait.
Unit homes, unstarted worktrees, active use, and work that awaits publication stay without a notice.
Dry-run prints the assessment without publishing a list or sending a notice.
The sweep lists worktree output `<build root>/<repo>/<unit>/<short name>` at once, with no cutoff, when `~/worktrees/<repo>` exists and `~/worktrees/<repo>/<unit>/<short name>` does not.
An open worktree is a real folder with `.git` at that place. A task clone is never such an output, also when an open worktree has the same unit and short name. On Linux, the sweep lists its output when no build used it for `folders.unused_days` (`build_folders.unused_output_worktrees` accepts the folder form, and `finished_output.unused_output_keep` holds the complete check, List 6356).
Without test repositories of cargo-berth, the row has the reason `unused output of an open worktree` and the kind `idle-worktree-output`. Only the output goes. The worktree, its commits and its changed files stay.
A commit outside `origin/main` or a changed file does not keep the output. An active staff home does not keep it. Cargo makes the output again at the next build.
These checks run when the sweep lists the output and again before the removal, under the folder locks:

1. The use mark `.lint-sweep-used` is a regular file and is older than the cutoff. Each file with content in the output is older than the cutoff too, because a build can write without a new mark. The walk of the output reads these times, so there is no second walk. In remove mode, the sweep first gives a mark to each output that has none (`first_marks`), with the time of its last build record. The sweep can miss a build without a record. The loss is that one build output.
2. No `<name>.keep` file is beside the output.
3. Each name is a name that a build tool here makes (`finished_output.unknown_output_names`). The top names are: the names of `cargo_output.CARGO_TARGET_DIRS`, `CARGO_TARGET_FILES` and `CARGO_PROFILES`, `test-runs`, a folder with a `.cargo-lock` file, `target`, or a target triple. In the output of a removed worktree, `gate-test-runs`, `hang-records` (the hang recorder of the Hana repository) and a tool run (`build_folders.tool_folder`: a folder, its `.lock` and its `.lease.json`) are known too. In an unused output of an open worktree they are not, because that removal always kept them. `target` is known only when it is a real folder and its one entry is the real folder `package`, which `fix_return.copy_parent` makes. A `.cargo-lock` file does not make `target` known. A folder is a target triple only when it has a Cargo profile folder. Its names get the same check. In a target triple, a folder with a Cargo lock or `.fingerprint` is also a profile folder. The check also reads one level of these folders:
   - `tmp`: only `cargo-berth-templates` and the Cargo output of a test are known. Such an output has a `CACHEDIR.TAG` file, and each name in it is known. The programs that a build starts put their files here, and so do persons.
   - `test-runs` and `gate-test-runs`: only a test run (`r` and 8 characters) and a tool run are known.
   - A profile folder such as `debug`: only the folders of Cargo, a lock, a `.d` file and a compiled file are known. The first bytes show a compiled file. So a program that a person copies into such a folder goes with the output.

   In these folders, an empty file or folder does not count. The check does not read a known folder that is not in this list, because that would walk the full output. Examples are `deps`, `build`, `incremental`, `doc`, `package`, `mend-analyzing`, a test run and a tool run.
   An output with another name stays with the names in the reason. The sweep puts an unused output of an open worktree on the manual list too.
   The same check holds for the output of a removed worktree (`FINISHED_REASONS`), for the sweep and for `worktrees.py finish`. It runs before the checkout goes, before the walk and again before the rename. So a finished worktree with such a file in its output stays complete. It does not hold for the outputs of a retired unit and for a removal by hand.
   To remove such an output, move the files out of the folder. Then run `worktrees.py finish <worktree path>` again, or wait for the next sweep.
4. No program that builds (`cargo`, `rustc`, `rustdoc`, `clippy-driver`, `verify.sh`, `cargo-nextest`, `mend`) works in the worktree. If the process table is unreadable, all outputs of worktrees stay. The check does not see a program of another user, or a sandbox that has another path for the worktree. A shell or an agent session in the worktree does not keep the output.
5. The checks of each whole build folder pass: no lease, Cargo lock, rustdoc lock, build hold, waiting or running step, or process uses the output. If the queue view is absent, unreadable or old, the output stays. The output has no mount, no Git metadata and no bare Git repository. Test repositories of cargo-berth are the one exception, as the next paragraph tells.
6. The output holds no lint copy, as the paragraph after that tells. An output with a lint copy goes on the manual list.

The tests of cargo-berth make Git repositories in `<output>/tmp/cargo-berth-templates` (`removal_guard.TEST_REPOSITORIES`).
On Linux, Git data at exactly that place does not keep an unused output of an open worktree or an output whose worktree is gone. Each level must be a real folder, not a link. Git data at each other place still keeps the output.
Such an output has its own reason (`finished_output.BERTH_REASONS`) and is of the kind `cargo-berth-output`. All other checks stay the same.
The removal checks the same again under the locks. The release of a worktree, the sweep of retired units and a removal by hand still keep such an output.

A lint copy can hold source text that is in no other place. `fix_return.copy_parent` puts the copies in `package` or in `target/package` of a Cargo target folder.
`finished_output.lint_copy_keep` looks in these two places of the output and of each real folder directly in it. It looks for the name stem `repository.LINT_COPY_FOLDER_STEM`, also in the form `.<stem>-<n>.new`. It follows no link.
For a worktree or a numbered copy, `finished_output.checkout_lint_copy_keep` looks from the checkout and from its real `target` folder.
Such an output stays with the reason `the folder holds a lint copy`. If the check cannot read one of these folders, the output stays also.
The hand check and the Mac rows use the same check. A person removes the lint copy first, with its own yes ([Removal by hand](removal-by-hand.md)). Then the output can go.
The check applies to the kinds `build-output`, `idle-worktree-output`, `cargo-berth-output`, `retired-unit-build`, `finished-worktree`, `finished-worktree-equal` and `idle-copy`, and to each target folder part (`old-unit` included).
A finished worktree stays with its output when the copy is in the output or in the worktree itself.
The check runs when the sweep makes the list and again before the removal. For a whole output, the last check comes after the last walk, immediately before the rename.
A numbered copy gets the check with its Git checks, at the list and before the rename. A started delete continues.

The sweep assesses the unused outputs of open worktrees and of Verify last, in the time that the approved kinds leave (`sweep.sweep_idle_outputs`). It takes them in the order of their paths and removes each one before it assesses the next one.
Each sweep starts after the last output that a full sweep assessed, and continues at the first path after the last one. So the outputs that waited longest come first.
The file `last-unused-output` in the lint sweep state folder names that output (`judged_outputs.in_turn`). A missing or bad file means a start at the first path.
Only a full sweep writes the file, also when it stops at its limit. A dry run, a sweep of one repository and a sweep that stops before the first output do not write it. If the write fails, the sweep prints one line.
If a stop ends the walk of an output, the next sweep starts with that output. If it was the first output of the sweep, the next sweep starts after it, so one slow output cannot use the time of each sweep.
The rows go on the one list of the sweep, which the sweep publishes again. At a stop request, the sweep prints the number of outputs that it did not assess. The rows on the list stay valid.

The scan prints the processes that it cannot read. They keep no folder.
On the Mac, an unused output of an open worktree gets the Git checks of `checkout_safety.checkout_keep_reason` without equal changes and goes on the manual list.
If the sweep stops during a removal, the next sweep completes it. A stage of the kind `cargo-berth-output` first waits for its approval and its proof record.
After a removal, the `target` link of the worktree names no folder. The Cargo wrapper and `verify_temp.py restore-output` make the folder again before a build.
`IdleOutputProofTests` in `scripts/lint/test_idle_output_bwrap.py` proves this rule in bubblewrap. `ExpiredFolderProofTests` proves both modes with a numbered copy in use.
For each output that stays whole, the sweep lists the target folder parts that no later build reads (`target_leftovers`, L2828):

1. Kind 1: `deps/` and `.fingerprint/` of a profile whose newest build wrote `build/<package>/<hash>`. `examples/` stays.
2. Kind 2: each finished incremental session older than the newest finished session of its crate folder. A `-working` session stays.
3. Kind 3: each incremental crate folder whose newest mtime is older than the sweep cutoff (`folders.unused_days`), and each `build/<package>/<hash>` unit that is also older and that Cargo must build again in any case (`target_units.must_build_again`, L6129).
   The newest crate folder of each crate name and the newest unit of each package stay, also when old.
   The crate name is the crate folder name without its last `-<hash>`. A kind 3 crate folder gets no kind 2 rows.
   Cargo does not change a unit that a build uses again, so an old unit can be a part of the last build.
   Each fingerprint record of a unit names the hash of each dependency. The unit goes only when each record names a hash that no unit of the profile holds now.
   A build with `--target` also uses the units of the host profile, so their hashes count too.
   A unit with no record stays. A record that the sweep cannot read keeps each unit of the profile.
   The first unit of a chain of dependencies has no dependency that can be gone, so it stays until the whole folder goes.
   In a folder where no dependency is gone, no old unit goes.

`scripts/lib/target_units.py` is the one source of the unit rule. `target_leftovers` imports it. The CI runner accounts start this file alone, so it imports only the Python standard library.
`target_units.unused_units` makes passes until a pass finds no more: a unit that needs a unit of an earlier pass is also of no use. The sweep makes one pass in each run.
`unused_units` selects the newest unit of each package before the first pass, and that unit stays. A link in place of the host profile folder, in the build folders or in the records, or a folder that it cannot read, keeps each unit of the profile.
`target_units.held_unused_units` is a `with` block. It holds each Cargo lock file that exists in the profile folders at its start, until the block ends. A build that needs one of them waits. A lock that it cannot take gives `TargetBusy` and no list.
A target that cannot be read raises `OSError`. A profile folder that cannot be read is not in the list.
`python3 target_units.py list <target> --unused-days N` prints the units and removes nothing. It frees the locks before it prints, and it measures the size of the complete target with no lock.

A held Cargo lock keeps the parts of its profile with no notice.
Each part row passes `removal_guard.RemovalGuard.check_part`: the output matches a form, and the walk to the part opens no link and crosses no mount.
The row has the part as its path, the output as its anchor, the kind as its reason, and a fingerprint.
One walk of each part (`removal_guard.survey`) gives its fingerprint, size, newest mtime, root stamp and mounts.
`removal_guard.accept_survey` checks that walk against the checked entry, so the list needs no second walk.
A walk is kept for the run (`target_leftovers.WALKS`). The kind 3 rule reads the newest mtime of a sibling from it while the sibling keeps its inode.
The sweep works output by output (`sweep.sweep_output_parts`, L2901):

1. Judge the parts of the output and add its rows.
2. Publish the list.
3. In `remove` mode, remove the rows of that output (`removal_guard.remove_listed_rows`).
4. Print one line: `sweep parts of <output>: N listed (G GiB), M removed (G GiB), longest Cargo lock hold X s (<step> Y s); kept n: <reason>`.
   The step is the longest one of that hold: `names`, `checks`, `rename` or `delete`. The hold of a part that stays also counts.
   A part that left the output and is not deleted has `; in a stage n: the entry from <path> is in <stage>/<number>: <error>`, not `kept`.

An output with a lint copy gets no judgment of its parts. Its line ends with `kept 1: the folder holds a lint copy`.
The next output is judged only after this. A run cut in the middle leaves no removal without its list row.
An output with no change since a judgment that listed nothing is skipped (`scripts/lib/judged_outputs.py`, List 2901).
The record is in `judged-outputs.json` in the lint sweep state folder. It names no part and permits no removal.

- The record holds a digest of the folder times (`target_leftovers.folder_times`): each profile folder, its `deps`, `.fingerprint`, `build` and `incremental` folders, each package folder and each crate folder. They are read before the judgment, so a build during the judgment makes the record differ.
- The record also holds the change time of the member that becomes older than the cutoff first. When it is older, the output is judged again.
- A missing, damaged or older record means a full judgment. A failed read, a held Cargo lock, a stop signal or a listed part makes no record.
- A build that writes only into a unit that exists can stay hidden from the folder times. The daily sweep (`--all-machines`, which runs `--unused-folders --judge-all`) ignores the records and writes them new. Such a change waits for the next daily sweep that starts outside a natedev build hold.
- A full sweep keeps only the records of its outputs. `--dry-run` reads and writes no record.
- The line `sweep parts: N of M outputs have no change since their last judgment; K outputs have no Cargo folder` gives the counts. An output with no Cargo profile folder has no folder times and gets no record, so M does not include it. If K is 0, the line ends after `judgment`.

An output whose owner is not the sweep user is not judged; its line is `sweep parts of <output>: not judged, owned by <user>`.
The CI runner caches `<build root>/hana/ci/<N>` are such outputs: the runner user owns them, and the sweep user can only read them.
A held publication name or a `PermissionError` holds for each part of the output (`sweep.ends_output`).
The first one ends the removal of the output, and the line ends with `stopped at row k of N: <cause>`.
No line is printed for each row, and the output gets one failure notice.
The worktrees step runs first. The sweep judges the session folders after the removal of whole outputs, and publishes the list again before the first session removal. Then this list becomes the one that `first-run` reads (`newest-full-sweep`). A sweep that stops before this point leaves the earlier list in place. The parts step runs after whole outputs, ended sessions and idle copies, because its backlog has no fixed end. Only the unused outputs of open worktrees and of Verify come after it.
SIGTERM (`sweep.stop_on_signal`) asks the sweep to stop. The part in work finishes and gets its build-log record.
No further row, worktree or copy starts. The sweep prints `stopped by a signal after N outputs`, publishes the list and its notices, and returns.
The sweep prints each line when it is made, so the journal time of each line is its real time.
The last line gives the seconds of each step: `sweep steps: judge X s, worktrees X s, first marks X s, outputs X s, retired units X s, stages X s, sessions X s, copies X s, parts X s, unused outputs X s`. The judge time is for the build folders. The sessions time includes the judgment of the session folders. A step that does not run has no entry.
`OldUnitProofTests` proves the held name, the refused write and the stop signal in bubblewrap.
In `remove` mode, `sweep.remove_listed_part` takes the output lease and its Cargo locks, and checks the use of the whole output.
Before the locks one walk checks the fingerprint and gives the part rule its newest mtime, because these reads can take many seconds on a slow disk. An output in use gets no such read.
Before the rule and again under the locks it reads the change times that the rule uses (`target_leftovers.member_times`). A difference keeps the part for the next run. Then the part goes through the stage of the output (below).
The build log records each removal with the cause `leftover part`.
`LeftoverPartProofTests` in `scripts/lint/test_sweep_finished.py` proves both modes in bubblewrap.
A finished build folder, an idle build folder, a kind 1 row and a kind 2 row are of the removal kind `build-output`.
The sweep removes such a row only with nate's approval of `build-output` and the proof record `build-output-removal-proof.json` (`sweep.BUILD_OUTPUT_RULE`).
With the approval but without the proof record, the row stays with `old build output waits for the build-output proof record`.
`BuildOutputProofTests` proves in bubblewrap that only the listed rows go. A folder in use, a changed folder and a row of another reason stay.
An unused output of an open worktree is of the kind `idle-worktree-output`. It has its own approval and its own proof record `idle-worktree-output-removal-proof.json` (`sweep.IDLE_WORKTREE_OUTPUT_RULE`). The approval of `build-output` does not cover it.
A worktree output with test repositories of cargo-berth is of the kind `cargo-berth-output`. It has its own approval and its own proof record `cargo-berth-output-removal-proof.json` (`sweep.CARGO_BERTH_OUTPUT_RULE`). No other approval covers it.

Unused Verify output:

An unused Verify output has the same rule, reason, kind, approval and proof record as the unused output of an open worktree. Only these points differ:

- The form is `<build root>/<repo>/.verify/w-<hash>` (`removal_guard.Form.VERIFY`). The hash has exactly 64 lower case hex digits.
- `<repo>` is an approved repository or `verify`, the name that Verify uses without a Git origin name. No other form accepts `verify`.
- `removal.path_templates.natedev` in `config/build_folders.conf` must name the form. Without that entry, or when the repository is not approved, the folder stays and goes on the manual list.
- The output records no checkout. Thus the rule does not look for an open worktree or for a program that builds in one. The owner check and the other checks apply.
- The sweep gives the output no first mark, so an output without a mark stays.
- A folder stays while the process that its lease names is alive, or when the sweep cannot read that owner (`finished_output.verify_owner_use`). The sweep checks this under the folder lock, before it lists the folder and before it removes the folder. A folder with no lease file has no owner check.
- A row with this form and another reason stays with `the folder form does not fit the reason of the row`.
- The removal also removes the lock and the lease beside the folder (`sweep.release_verify_pair`). When the next sweep completes a stopped removal, these two files stay, and the next Verify call for the checkout uses them.
- The sweep lists no part of a Verify output, so the kinds `build-output` and `old-unit` remove nothing in `.verify`. The guard refuses each such part.
- Git data in `tmp/cargo-berth-templates` also keeps the folder. No row of the kind `cargo-berth-output` names a Verify output.
- The empty `.verify` folder stays.
- On the Mac, a Verify output is one of the repository build outputs of the Mac sweep, of the kind `mac`.
- `VerifyOutputProofTests` proves in bubblewrap the age, the use mark, the owner, the approval, the proof record, the Git data, the removal of the side files, and that no part goes. `IdleOutputProofTests` proves the completion of a stopped removal.
- `FinishedFolderTests` proves the config entry, the approved repository, the reason of the row, and the checks under the folder lock.

A kind 3 row removes only when its proof record `old-unit-removal-proof.json` exists (`target_leftovers.OLD_UNIT_RULE`, the session proof idiom below).
Until then the line of the output ends with `kept n: kind 3 rows wait for the old-unit proof record`.
With the record, a kind 3 row also waits for nate's approval of `old-unit` ("nate's approval of each kind" below).
`sweep.remove_old_unit` uses the part lock form: it takes the Cargo locks of the profile, not the output lease.
A merge copy holds its lease for most of each day, so a kind 3 part under the lease form would never go.
Cargo selects units and crate folders only under its locks. The rule runs again before the lock, because its reads can take many seconds on a slow disk, and a build waits for the lock.
Before the lock it checks that no process of this user uses a path in the part. The process scan runs once for each profile in one removal list run (`sweep.profile_uses`, about 0.35 s on natedev).
Before the rule and again under the locks it reads the change times of the part, its siblings and the Cargo record folders (`target_leftovers.member_times`). A difference keeps the part for the next run. Then the part goes through the stage of the output. The line of the output gives the longest Cargo lock hold.
Under the Cargo locks are only the checks and one rename for each part (`finished_output.PartStage`). A build waits for these steps, and no maximum time is set for them.

- The rename moves the part into a stage beside the output (`build_folders.removal_stage`). The parts of one output use one stage. The sweep makes it before it takes the first Cargo lock.
- The sweep releases the Cargo locks. Then it deletes the part in the stage and writes the build log row with the path that the part had in the output.
- One hold of the publication names spans the rename and the delete. The sweep takes it under the Cargo locks with no wait.
- The stage has no lease until the sweep finds that the moved part is the checked part. The sweep deletes the lease after the part is gone.
- An entry that is not the checked part goes back to its place. If it cannot go back, it stays in the stage for a person.
- The sweep holds the lock of the stage until the stage is gone. If the sweep stops during the delete, or the delete fails, the next full sweep completes a stage that has its lease. A stage with content and no lease gets a row for a person. The lease is absent after a stop between the rename and the lease, or when the sweep cannot write it.
- After an entry stays in a stage, the next part gets a new stage. If the sweep cannot make a stage, only that part goes in place, and the next part tries again. The output gets one line on stderr for the same error.
- The sweep deletes the part in place, under the Cargo locks, when it cannot move the part. The causes are a full disk, another mount, no write permission, or a stage that the sweep cannot make.
- It also deletes in place on the Mac and in `ci`, `main` and `p-<suffix>` unit folders, because the full sweep looks for no stage there.
- `PartStageProofTests` proves this in bubblewrap.

`OldUnitProofTests` proves report mode, remove mode without the record, and remove mode with the record while the output lease is held. A held Cargo lock keeps its profile.
It also proves the order: each row is listed before its removal, and the second output is judged after each part of the first output is gone.
A per-repository folder (`<build root>/<repo>/<machine>` for a machine with `forms.build.<machine>=per-repository`) stays whole, and the sweep lists only its parts.
`finished_output.fixed_build_folders` names these folders. A folder in one of them is no worktree output.
The guard accepts such a folder only as a part anchor (`Form.FIXED` in `check_part`). `check` refuses it, so no sweep removes the whole folder.
A part of a fixed folder holds only the folder's own lease (`form_folder_locks(children=False)`). A build of the folder holds the same lease, so its parts stay.
`FixedFolderPartProofTests` proves report mode, remove mode and a held build in bubblewrap.
On the Mac, the use check reads only the Mac's own claims (`floor_claims.read_claims(local_only=True)`). The Mac sweep runs while natedev is offline.
The sweep uses `finished_output.assess_whole_folder` to check finished folders and folders selected with `--target-dir`.
Before the folder locks and the walks, `removal_guard.refuse_near_git` keeps a folder with `.git` at its top or below its `tmp` folder. The full walk checks each other place.
`sweep.py hand-check <path>` runs the same checks on one path before a removal by hand, and removes nothing.
For a kept target folder, it also lists the parts that no later build reads, from `target_leftovers` (`docs/as-built/removal-by-hand.md`, check 5).
The removal guard, the worktree maker and the phase reservation read the approved repository names from `build_folders.verified_main_checkouts()`.
The main checkouts are `~/.claude`, each Git checkout in `~/rust`, and each `main_checkout.<repo>` setting; a setting replaces the `~/rust` path.
A checkout gives its name only when it is the main worktree of its repository and its origin gives the same repo word, with the configured alias.
The origin lookup clears inherited Git variables and uses the configured Git timeout.
The guard applies the same build forms to `claude` as to other repositories.
The `<unit>` part accepts current and former names from unit rows.
`worktrees.py finish` alone also accepts the unit name of the one exact folder that the record of its worktree names. [Finish](worktrees.md#finish) gives the rule.
The guard reserves the unit name `scratch` and refuses legacy paths under `claude/scratch`. A worktree record approves no reserved name and no machine name.
The removal guard must accept the path. The sweep takes the folder locks without a wait and keeps the folder in these cases:

1. The folder or a child holds a build folder lease.
2. A process holds a Cargo lock of a build tree in the folder. `/proc/locks` hides a holder in another process namespace, so the sweep tries each lock.
3. A process runs from, works in or maps a file in the folder. One `/proc` scan serves all finished folders.
4. A build hold, a Mac claim or a live temporary entry uses the folder.
5. A waiting or running build step in the published queue view builds in the folder, in a child or in a parent. An absent or unreadable view, or a view older than its `fresh_until` time, keeps every folder. The Mac does not use this check.
   A step that arrives and is admitted between two view writes can be absent for about 2 seconds; the Cargo lock, folder lease and process scan still apply.

Without `--dry-run`, the sweep writes each free finished folder to a removal list with a fingerprint. Without test repositories of cargo-berth, the reason is `finished build folder`.
`removal.mode` in `config/build_folders.conf` sets what happens next. The default `report` removes nothing.
With `remove`, the sweep applies the published list through `removal_guard.remove_list`. The published list is the record, and it exists before the first removal.
Each removal checks the guard, the locks and the use again, and keeps a folder used after the assessment. The build log records each removal with the cause `finished worktree`.
`scripts/lint/test_sweep_finished.py` proves both modes in bubblewrap with private `/build` and home folders.
Its numbered copy test in bubblewrap uses the real process check.
`removal_guard.remove_list` checks the path template of a build row before it opens a folder. `scripts/lint/test_removal_bwrap.py` proves the refusal of a hash-valid row in `/build` and under `~/rust`.

In `remove` mode, the sweep also removes expired numbered copies and resumes saved copy removals. It needs nate's approval of `idle-copy` and the proof record `idle-copy-removal-proof.json` (`sweep.IDLE_COPY_RULE`). Without one of them, the sweep only lists the copies.
Numbered copies use the Git and process checks of `checkout_safety` before listing and under the removal claim.
The sweep keeps a copy with changes, a process in the checkout or an incomplete Git or process check.
The sweep, hand commands and unit release use the same commit check for HEAD and the reflog. See `copies.md`.
Each kept copy gets a line `kept '<copy>': <reason>`. The line identifies the process or lists the commits and their owner when applicable.
A checkout can change after its removal was saved. So a saved removal whose checkout is still at its own path gets every Git and process check.
A started delete renamed the checkout to its staging path, and a delete that stopped leaves deleted files there.
So the sweep checks a staged checkout for process use only, and then finishes the removal.
If the first delete fails with an OSError, the removal puts the partly deleted checkout back at its own path if that name is free.
If the name is not free, the hidden folder stays, and the sweep prints it for a manual removal list.
A restored checkout then gets every Git check, shows deleted files, and stays. The sweep sends the `build-folder-sweep-alerts` duty holder one keyed person notice for it.
The ignored `target/` folder and use stamp are generated files in a numbered copy.
The sweep checks a saved checkout at its staging path if the checkout still exists there.
The sweep checks expiry again under the claim and records each removal with the cause `copy release`.

The same sweep lists finished worktrees. It applies the rule of `make_worktree.sh`,
with `finished_worktrees.assess_unit_worktrees`, to each staff unit folder `~/worktrees/<repo>/<unit>`.
A worktree is finished when all of these are true:

1. It is not a unit home in staff, and it belongs to the unit.
   It is not a merge checkpoint's gate checkout: its Git directory has no `checkpoint-gate-owner` file.
   No production, including a test production, registers the worktree or its branch.
   For example, the sweep keeps each worktree that a production names as its `Merge checkout`.
   The sweep also keeps the worktree if the production check fails.
   No ref under `refs/checkpoint-groups` points at its HEAD: such a checkout is on a merge tip. A ref check that fails keeps the worktree.
   No process holds the `<worktree>.lock` file beside it.
2. HEAD is on `origin/main`, and the worktree is clean, untracked files included.
   The sweep only: a HEAD outside `origin/main` passes when main has [equal changes](worktrees.md#equal-changes-on-main) for each of its commits.
   It holds no ignored file except `__pycache__`, `.pytest_cache` and `.direnv` folders and the `target` link.
   The sweep only: an unchanged copy of the [settings template](worktrees.md#settings-template-copy) does not keep it.
3. No process has its working folder in it.
   On Linux the scan reads each thread's cwd link in `/proc`. A thread in exit has no cwd link.
   The scan skips that thread only when a second read of its stat proves the exit: the entry is gone, the state is Z or X, or the flags have `PF_EXITING`.
   When each thread of a process is in exit, the scan skips the process if its own stat shows the same proof.
   With no proof, the scan cannot prove the worktree free, and the sweep keeps every finished worktree for that round.
4. The sweep only: a commit was made in it. Its HEAD reflog has a commit, cherry-pick, revert, rebase pick or merge commit.
   This keeps a worktree that a unit made for its next work, also after a fast-forward to main.
5. No lint copy is in the worktree or in its build output (`finished_worktrees.worktree_lint_copy_keep`). `finish` makes the same check before its first removal.
6. The sweep keeps a worktree if any open phase or worker task names it or a folder inside it.
   A phase that is claimed in the unit home has a `phase_baseline` file and no `worktree` file. It keeps only the unit home.
   An open phase can have no phase folder, or none of these two files in it. Then nothing proves which worktree it uses, so each worktree that it can use stays.
   A phase of a unit or of its worker can use each worktree of that unit. A phase of a showrunner can use the worktrees of each unit below it, at any depth (`finished_worktrees.units_below`). No staff row names the producer of a showrunner, so a phase of a producer keeps the worktrees of every unit.
   With an owner that the staff record does not know, every worktree stays. The unit home always stays (point 1).
   The printed reason is `open phase <phase> of <owner> names no worktree`. End the phase, and the worktree gets its check again. A unit can also claim its phase (`phase_reservation.py claim`).
   The sweep checks all open staff runs again before removal and keeps the worktree if it cannot read the records.

Report mode lists each finished worktree with the reason `finished worktree` and removes nothing.
When only equal changes prove HEAD, the reason is `finished worktree, its changes are on main in other commits` and the kind is `finished-worktree-equal`.
This kind has its own approval and its own proof record `finished-worktree-equal-removal-proof.json` (`sweep.FINISHED_WORKTREE_EQUAL_RULE`). The approval of `finished-worktree` does not cover it.
Each check before the removal finds the kind again. If it is not the kind of the row, the worktree stays with `it is now of the kind <kind>`.
A worktree that gets no check has the line `kept '<path>': <reason>`:

- A repository folder with no usable main checkout has one line for all worktrees in it.
- A folder with content whose name is no unit in the staff record has one line. The sweep does not judge it as a unit folder. A worktree in it that a different unit claims still gets its check.
- A worktree that Git cannot read, or whose Git data belongs to a different repository, has a line.
- A worktree in a unit folder has a line if its record cannot be read, or if its record names a unit that the sweep does not judge for this repository.

If there is no staff record, one line says that every finished worktree stays.
In `remove` mode, the sweep ends each one with `finished_worktrees.finish`, the function of `worktrees.py finish`. It never uses `--discard`.
Four parts go, in this order: the checkout, the build folder, the branch on origin and the local branch. The worktree record goes last.
All checks of [Finish](worktrees.md#finish) apply, for example a free build folder and each branch tip on `origin/main`. For `finished-worktree-equal`, a tip can also have equal changes there. If HEAD is on main and another tip has only equal changes, the sweep keeps the worktree. `worktrees.py finish` by hand can end it. A failed check before the checkout removal keeps all four parts.
A worktree without a record from `worktrees.py make` stays, and the sweep prints the reason.
The sweep ends only the branch that the record names. A worktree with a detached HEAD, or with HEAD on another branch, stays with the reason.
`worktrees.py finish` by hand can end a clean checkout on another branch when the tips of that branch are on main or have equal changes there. It refuses a detached HEAD.
A worktree outside the publication roots stays.
Each Git command that reads origin for the sweep has the time limit `git_timeout_seconds` in `copies.conf`. The deletion on origin has a limit of 30 seconds.
A read that reaches the limit is an origin that gives no answer. The sweep then prints one line for each other finished worktree of that repository, and leaves it for the next sweep.
This rule also covers the marked ends. Another failed read stops only its own worktree.
The check of another machine reads only the home worktree of a unit. A second worktree on that machine does not keep the branch on origin. Its pushed commits or their equal changes are on main, so no pushed change is lost.
Both modes print `kept <worktree>: <reason>` for each worktree that stays, for example a merge checkpoint's gate checkout.
On Linux, a sweep that a land starts runs as a transient user unit. Its lines go to the user journal with the identifier `python3`.
The sweep checks the rule above again before `finish` reads origin, and again under the publication names of the checkout (`sweep.WorktreeEndCheck`).
Under the `<worktree>.lock` file it checks the open work, the lint copies and HEAD again, and requests normal release of the checkout's Berth reservations.
A refusal keeps the worktree and prints the reason. After the release, it takes the move lock and checks HEAD and the ignored files one more time. Then it runs `git worktree remove`, which refuses a changed worktree. It does not wait for the move lock.
If another worktree command holds the move lock, the checkout stays until the next sweep, without its reservations.
The sweep holds the worktree lock through the removal.
If a process takes that lock after the check, the sweep keeps the worktree.
A checkout with no lock file gets one, so a process that opens the lock later waits for the removal.
`worktrees.py finish` uses the same gate checkout and lock checks, and it holds the lock through its removal.
Before the checkout goes, the sweep writes a marker with its path and its removal kind in `worktree-ends` in the lint sweep state folder.
If a stop or a failure leaves the build folder or a branch, the next sweep reads the marker and ends the parts that are left, with the approval and the proof record of that kind.
A marker without a kind is of the kind `finished-worktree`.
When all parts are gone, the sweep removes the marker. An absent checkout without a marker does not continue by the sweep.
A sweep removes the marker of a checkout that Git still registers. A `--dry-run` keeps each marker.
If Git removed only a part of a checkout, the marker stays. Each sweep prints the reason and records a failure, so the second one sends a notice. A person removes the rest, and the next sweep ends the other parts.
If Git stops after its first deletions and still registers the checkout, the sweep records a failure and removes the marker. The next sweep keeps the worktree for its uncommitted changes and sends a notice. All branches stay.
A marked worktree with an unreadable record also records a failure at each sweep.
If the sweep cannot tell if Git registers the checkout, it keeps the marker, prints the read error and records a failure.
Directly after the checkout removal, the build log records the checkout with its size and the cause `finished worktree`. The build folder gets its own row with its size.
Then `finish` deletes `<worktree>.lease.json` and `<worktree>.lock`, also when Git gave an error or a later part stays.
If a stop or a held lock leaves these two files, the next end of the worktree deletes them just before its record.
`FinishedWorktreePartsProofTests` proves in bubblewrap that all four parts go, that each kept case keeps all four, and that a sweep continues after a stop.

Task and expired folder checks ignore tracking branches from file remotes that depend on storage inside the folder.
The checks follow Git directories, symbolic links and alternate object stores.
An unreadable local remote keeps the folder.
The checks inspect all fetch and push URLs. One internal URL makes the remote internal.
If an internal remote fetches into another namespace, neither check counts tracking branches.
The task check can count tracking branches for an absent local source. The expired check keeps the folder if the source is absent.
If the folder contains a linked worktree's common Git directory, the check covers its local branches and tags.
The expired folder check also ignores source branches and tags from internal remotes.
It ignores alternate refs if any alternate object store lies inside the folder.

The same sweep reads the session root (`scripts/lint/session_sweep.py`, List 2828, bob's rule set m2196).
It does not read a dot name, `claude-<uid>` (`tmp_sweep`) or `run` (`unit_runs`).

Claude starts share publication holds on `.holds`, `.id` and `.lock`.
Each start reads its candidate names in order without a hold. It skips a name that the record or the files show as taken.
At the first name whose record it could take, it reads the session registry one time for this walk.
It skips a name only when this read proves that the recorded session runs.
It holds each other name exclusively, one name at a time. If the name has a record, it tries the folder lock under this hold.
A busy folder lock needs no more registry reads. With a free lock, the start reads the registry again and checks the recorded session.
If that read finds an unreadable registry record, the start reads the registry one more time for that session.
It then takes the root lock and the folder lock. If the name is no longer free, it releases all and tries the next name.
Thus the count of open files at a start does not grow with the count of used names.
For a session without a usable index link, the session mover (`scripts/lib/session_move.py`) holds each candidate name at the same time, through the first name with no prior claim.
Until the migration of legacy records ends, each hold also includes the legacy names.
The launcher keeps a folder if its session runs or the launcher cannot confirm that the session ended.
The root lock protects the final selection, the records and the index.
Claude inherits the folder lock and uses `<session folder>/unit/tmp` as `TMPDIR`.
The launcher retries a busy lock until the earlier of the caller's deadline and the `session.lock_wait_seconds` limit.
The launcher skips retries when it borrows a publication hold.
If an interactive start cannot get a folder, Accounts records a fixed reason in `~/.local/state/accounts/launch_warnings.json`.
A successful start prints no warning about a held publication name.

The sweep checks paths under the configured session root when it lists folders and before it removes them.
Rule A keeps the whole folder if a source names the folder or any path below it.
Rule B keeps a clone target if a source names the target or any path below it.
A path elsewhere in the same folder does not protect the target.
A path with the recorded session ID or a failure in a shared source keeps the folder and all its targets.
The reader removes backslashes and expands a brace list immediately below the root, such as `/session/{first,second}/work`.
It does not expand wildcards or nested braces.

Rule A: an ended session folder goes whole. The session ended when all of these are true:

1. No process holds the folder lock.
2. The folder record in `.holds` is readable and older than `folders.unused_days`.
3. No staff row has the record owner's id, and no staff row has the record session as its id or current session.
   A worker folder can keep its launch id as owner when its staff publication fails. An open pass belongs to a worker, which has a staff row.
4. The recorded session does not run. Unknown liveness counts as running.
5. No process of this user uses a path in the folder. As on `/build`, the scan (`finished_output.user_process_uses`)
   reads only this user's processes, and a process that it cannot read does not count (nate, Dec 14).
   Session folders belong to this user, and root and service processes do not work in them.
6. Each Git repository has a clean work tree and no stash. The sweep keeps a folder with a bare repository.
   A symbolic link at `.git` or at the repository’s `HEAD` keeps the folder.
   The sweep keeps a repository with an assume-unchanged or skip-worktree index entry.
   Every commit from `HEAD`, local branches and the repository's own tags must be reachable from a main branch.
   Use `refs/remotes/<remote>/main`, or `refs/remotes/<remote>/master` if that remote has no main.
   The remote name must come from `git remote`.
   For a file remote, use the source's `refs/heads/main`, or `refs/heads/master` if the source has no main.
   Ignore a file remote if its source, Git directories or object stores depend on the folder under review.
   If the source worktree is gone, the sweep reads main from the verified main checkout of the repository.
   The temporary sweep uses the same Git check.
7. The folder has no loose regular file at any depth. The sweep skips links and keeps unreadable folders.
   The sweep exempts tracked files in a saved repository and its `.git` marker.
   The Git directory and the shared Git directory use the same metadata list.
   It includes `HEAD`, `config`, `description`, `index`, `packed-refs`, `FETCH_HEAD`, `ORIG_HEAD`, and `COMMIT_EDITMSG`.
   It also includes `shallow`, `info/exclude`, `info/refs`, `objects/`, `refs/`, `logs/`, and `hooks/*.sample`.
   A directory with a regular `CACHEDIR.TAG` exempts the files below it.
   The first line of the tag must be exactly `Signature: 8a477f597d28d172789f06886806bc55`.
   A cache exemption stops at a repository root. Only the metadata list applies inside Git directories.
   An invalid tag is loose. A Git ignored file is loose outside a valid cache.
   The copy tool writes `<copy>.lock` and `<copy>.lease.json` beside each copy. The sweep exempts these two exact names
   beside a saved copy when no process holds the lock (nate, Dec 23, List 6062). The removal holds the lock until the folder is gone.
   It exempts also the record files in the root of that copy: `.scratch.json`, and `.copy-session`, `.mac-test-mirror` and
   `.copy-record.json` when these three agree (`scratch.copy_record_files`).
   It exempts the lock file `.git/.claude-busy` of that copy when the file is empty and no process holds the lock.
   The removal holds this lock too. It takes both locks before it checks the work of the copy. A test makes a copy with the copy tool, so a new file of that tool fails the test first.
8. No repository outside the folder uses its Git objects. The sweep runs the borrow check of `copies.md` when it lists the
   folder and again before the removal. A check that cannot read each candidate keeps the folder.
   The temporary sweep runs the same check before it removes a scratch or run folder.

Rule B: in each other folder, only an old Cargo target of a clone goes, by the finished-build-folder rule.
A clone is a folder one to three levels below `<session root>/<folder>` that holds `.git` and `Cargo.toml`.
Its `target` folder holds `CACHEDIR.TAG`. The target goes when the rule 5 scan finds no process that uses the clone, no Cargo lock in it is held,
and its last use is older than `folders.unused_days`. The last use is the newest mtime in the target or of its use stamp
(`finished_output.form_last_used`, as on `/build`). No rule reads ctime. Links are not followed. Large files and other output stay.

Report mode prints `kept for a manual removal list: <path> (sweep, ended session folder)` or `(sweep, old session clone target)`,
and `kept <path>: <reason>` for each other folder and target.
Session rows stay report rows until the session proof record exists, as the Mac rows wait for the macOS sandbox proof.
Until then `removal.mode=remove` removes in `/build` and prints `session sweep: report only. The session proof record is missing or invalid.`
With the record, session rows also wait for nate's approval of `session` ("nate's approval of each kind" below).
After the tests are on main and three report runs in a row passed, `scripts/lint/sweep.py prove session <list> <list> <list>`
writes `session-removal-proof.json` in the sweep state folder. It names the three removal lists; each must be in the removal list folder and hold a session row.
`sweep.py prove old-unit <list> <list> <list>` writes the kind 3 record the same way (`scripts/lib/removal_proof.py`).
`sweep.py prove build-output <list> <list> <list>` writes `build-output-removal-proof.json` the same way. Each list must hold a `build-output` row.
`sweep.py prove idle-worktree-output <list> <list> <list>` writes `idle-worktree-output-removal-proof.json` the same way. Each list must hold an `idle-worktree-output` row.
`sweep.py prove cargo-berth-output <list> <list> <list>` writes `cargo-berth-output-removal-proof.json` the same way. Each list must hold a `cargo-berth-output` row.
`sweep.py prove idle-copy <list> <list> <list>` writes `idle-copy-removal-proof.json` the same way. Each list must hold a row with a reason of this kind.
`sweep.py prove finished-worktree <list> <list> <list>` and `sweep.py prove finished-worktree-equal <list> <list> <list>` write the records of these kinds the same way. Each list must hold a row of the kind.
`sweep.py prove ended-work-folder <list> <list> <list>` writes `ended-work-folder-removal-proof.json` in the sweep state folder.
Use three different tmp sweep lists from consecutive successful report runs. Each list must contain an ended work folder row.
A run was successful when its line in `~/.local/state/lint-sweep/tmp-sweep-summary.jsonl` has an end time and no `failed` entry.
`sweep.py prove retired-unit-run <list> <list> <list>` writes `retired-unit-run-removal-proof.json` in the sweep state folder.
Use three different tmp sweep lists from consecutive successful report runs. Each list must contain a retired unit run row.
A session record that the earlier `session_sweep.py prove` wrote has the same path and form, so it stays valid with no new prove step.
With the record, remove mode checks each rule again: rule A under the folder lock, rule B under the Cargo locks.
It then removes through `removal_guard.check_session`, which accepts only `<folder>` and `<folder>/<clone path>/target`.
The walk opens each name without links and refuses a mount. A target removal refuses Git metadata.
A folder removal (`removal_guard.remove_session_folder`) removes `.git` last in each folder, so a stopped removal leaves each clone readable.
The `.holds` record and lock stay. The build log records the cause `ended session folder` or `session clone target`.

Report mode prints `kept for a manual removal list: <copy> (sweep, <reason>)` for each idle numbered copy and puts it on the manual list.
Remove mode with the approval and the proof record prints `listed for removal: <copy> (sweep, <reason>)` instead, with no manual row. It then uses the numbered copy claim to check and remove the copy.
A copy gets one verdict: never "kept" and also removed.

Use `build_copies.unused_build_folders` to list free numbered copies.
The inventory also lists gone unit folders when all their numbered copies are free and the unit folder holds no other file.
It lists each unit folder after its copies.
It lists temporary `p-*` folders with a free lease lock when the process with the recorded owner PID has ended.
It marks temporary folders with Git storage or symbolic links that can point outside the folder as review-only.
Git storage includes a `pack` directory or a loose object file anywhere in the temporary folder.
The check recognizes full object hashes and the shorter names that Git uses in two-digit hexadecimal directories.
The inventory reads each symbolic link path without opening its target.
Each entry gives the path, disk usage in bytes, and reason.
The bytes for a unit include its directory and copy sidecars. Each copy has its own entry.
The inventory is a read-only snapshot.

`build_copies.claim_unused_build_folder(path)` takes one exclusive lock without waiting.
It accepts free numbered copies and ownerless temporary folders that pass the removal checks.
The inventory and the claim treat a numbered copy with a keep file as in use.
The lock file is `<build root>/.build-claim-locks/<relative folder path>.lock`.
The lock file stays outside the folder during removal.
Code that starts work inside a claimable folder takes the lock in shared mode.
Folder creation takes shared claim locks from the first folder under the build root to the target folder.
A nested temporary claim prevents lease creation on a parent with a temporary folder name.
Git source setup takes the shared lock for the folders that hold the source's object directory, its alternates, or a link to a Git directory.
Shared clone and worktree creation also hold the busy marks of Git directories that contain those paths.
The SSH source holds the shared lock through its fetch.
The claim checks lease locks, lease owners, busy marks, mounts, and current borrowers under the exclusive lock.
The borrower scan checks Git directories, Git directory links, and alternates for scratch and numbered copies,
and for each repository in the session and scratch roots.
The scan records the absolute path of a missing alternate when it can verify the existing parent folders.
An object store inside the removal tree keeps the folder even if the store is absent.
The borrower check verifies that a missing alternate is still absent before it approves removal.
Numbered-copy removal keeps the missing paths from the claim and checks them again under the deletion locks.
Each path must still be absent and outside the original removal tree.
Each existing ancestor must be a real folder.
Removal records the stage name and checkout identity in the copy lease before it renames the checkout.
A retry locks and removes the recorded stage before it clears the Git registration and copy lease.
Normal removal, unit release, and recovery delete only the recorded Git registration.
Scratch requests normal release of the linked checkout's Berth reservations before it stages or deletes the checkout.
A refusal keeps the checkout and its registration.
Each path scans for borrowers again under the copy claim, copy lease and Git registration busy lock.
The record stays if the final check keeps the Git registration.
Broken links and unreadable alternate paths or files still leave the borrow evidence unknown.
If a scratch checkout has no default object store, the scan keeps any Git objects it could use.
The scan accepts a missing local store if a removal record identifies the checkout and the checkout is idle.
One walk checks child leases and busy marks, including marks in external Git directories.
The claim releases these checks' locks before it yields.
The claim raises `BuildFolderInUse` with a reason when it cannot verify a folder.
In the resources cleanup script, remove each claimed folder inside the `with` block.
The claim refuses review-only folders.
Check the unit again under its allocation lock before removing the empty unit folder.
Keep the claim lock file in place.
Only Nate runs the removal.

Known limit: the claim cannot see a checkout outside the build root and the scratch root that has no copy record.
If that checkout's `objects/info/alternates` or `commondir` file is a symbolic link to a plain file in an ownerless temporary folder, the claim can admit that folder.
If that checkout's `objects/pack` folder is a symbolic link into a numbered copy, the claim can admit that copy.
Removal then breaks the outside checkout.
Only a hand-made link of a Git metadata file or folder makes these cases. No Git command makes them.

Known limit: the build root lookup opens the root to read it (`build_folders._build_root_path`). A build root without read access is refused, also at mirror receive.

Automatic owner cleanup for these temporary folders takes the exclusive claim lock without waiting.
Cleanup keeps the folder and lease record if a reader holds the lock or the borrower check cannot confirm that the folder is unused.
Cleanup also keeps review-only temporary folders.
The inventory can list the folder after the owner ends and all borrowers release it.

The guard excludes the legacy roots `cargo`, `paths`, `hana-ci`, and `session`.
The sweep lists `cargo`, `paths`, and `hana-ci` for manual review.
Run `scripts/lib/py scripts/lint/sweep.py --switch-removal-list` to list `cargo`, `paths`, `hana-ci`, and `old-claude` for manual review.
The list uses the `removal_guard.py` format.

### Kept numbered copies

`build_folders.kept_build_copies(root)` lists numbered copies with regular keep files.
It skips empty keep files with one link.
Each `KeptCopy` gives the path, the stripped reason, and the keep file's modification time in UTC.
If the keep file cannot be opened or read, the reason reports the error.
The listing reports a keep file with more than one link as an error before opening the file.
The listing reads no processes and takes no locks.
It skips protected root entries and does not follow symbolic links.

Use `hana_instances.scan_checkouts` on the host that owns the copies.
Pass the paths to one scan outside the masked walk.
Pass the scan and each row to `build_folders.recheck_kept_copy`.
The recheck takes the copy's folder lock without waiting and returns `Clear`, `NotClear`, or `CheckFailed`.
The last two results include a reason.
An empty or unreadable keep file gives `CheckFailed`.
A keep file with more than one link also gives `CheckFailed`.
The recheck uses the supplied scan and leaves the copy and its files in place.
The unused inventory and the removal checks continue to treat the kept copy as in use after a clear result.

See [Repository copies](copies.md) for the copy commands and [Worktrees](worktrees.md) for worktree removal.

### AWS test packages

The full Linux sweep checks `<build root>/claude/.aws/closure-cache/<key>`.
Each key has 64 lower-case hexadecimal digits.
The folder must belong to the user and share the cache mount.
It must contain only two regular files with one link each, `closure.export` and `sha256`.
A run adds a hard link to the export. Removal of that link changes the export ctime.
The folder and both files must have ctimes older than `folders.unused_days` (2 days).

Removal needs the proof and approval for `aws-test-package`.
For each package, the sweep locks `<trial root>/.closure-cache/controller.lock` and then `closure-cache.lock` beside the cache.
Both locks share one wait limit of `disk_cleanup.lock_wait_seconds`, including retries.
The sweep checks the package and its fingerprint under both locks.
It checks the stop request, proof and approval before each package and again before deletion.
It also checks that both lock names still identify the files it holds.
A lock timeout ends the batch. A changed lock file or a busy package name keeps only that package.
If removal stops after the export goes, the next trial rebuilds the package.
The sweep keeps the locks and the lease record. It leaves the cache use stamp unchanged.

### Change pictures

A full Linux sweep checks folders under `<review root>/change-images` before it publishes the removal list.
The folder name must have 12 lower-case hexadecimal digits.
The folder can hold only regular files. The guard refuses hard links, symbolic links and mounts.
Each row gives the disk space that the files use.

The sweep lists a folder only after `change_image_unclaimed_days` days and only if none of these sources names it.

- Saved List items
- Pending and reviewed rows in review lists
- Full commit messages from `git log --all` in each configured repository, including `origin/main` and local branches
- Text files on each local `origin/main`
- Account memory, showrunner and unit session state, direct Markdown notes in unit folders and unit queues
- Publication plans
- Review lists that local production documents name

The shared reader checks overlapping groups of 12 hexadecimal digits against existing picture names.
It reuses each commit tree result and reads only changed live files on later checks in the same process.

Only the full sweep can remove these folders. Removal needs the proof of three lists and nate's approval for this kind.
Before the first removal, the sweep reads all sources again without the lock. A damaged List item stops removal here.
The sweep then takes `image_reference_lock` for one picture at a time.
It checks all sources for that name again and releases the lock before the next picture.
The List scan checks for item files and decodes matching items. An empty List stops removal.
A failed read or a lock timeout keeps all remaining pictures.
A new reference or a change to the folder keeps that picture.
List writers can save text without the picture lock.
Immediately before deletion, the sweep searches the saved List items for the picture name again.
It then checks the stop request and approval. A stop or lost approval ends the batch.
After each removal, the sweep records `unused change picture` in the build log.
It then prints the result before the next removal.
The record gives the bytes freed and the extent `whole` or `partial`.
A partial removal, a failed record or a print error gives exit status 1. The sweep continues with the other folders.

### Old base folder of a List copy

The full sweep on natedev checks `shared_copy.folder` from the List copy settings.
The kind `left-list-base` stays off until it has a proof of three lists and nate's approval.
The list gives the allocated size and fingerprint of each free base.
The reason reads “The test copy of the List made this folder. No run uses it now.”

| Base lock file | Result |
| --- | --- |
| A run holds the lock. | The base stays. |
| The file is missing or unreadable. | The sweep prints the reason and keeps the base. |
| The file is readable and the lock is free. | The sweep lists the base even if the file is empty. |

The sweep tests the lock under `bases.lock` and releases both locks before it measures the base.
Each wait for `bases.lock` has the limit `disk_cleanup.lock_wait_seconds`. A timeout keeps the base.
Only the full sweep can remove a listed base. It takes both locks again for one base at a time.
A changed fingerprint keeps the base. The sweep checks for a stop and checks permission again before removal.
The List copy code removes the folder with its private Git data and then removes the lock file.
The build log records each whole or partial removal. A partial removal gives exit status 1.
The sweep continues with the next base unless it gets a stop request.

### nate's approval of each kind

A proof record alone does not start a kind. Each kind also needs its own approval (`scripts/lib/removal_approval.py`, List 2828 and List 6245).
A root record or a yes record approves a kind. A stop file switches off each approval that is older than the stop.
The kinds are `aws-test-package`, `left-list-base`, `unused-picture`, `build-output`, `idle-worktree-output`, `cargo-berth-output`, `finished-worktree`, `finished-worktree-equal`, `retired-unit-build`, `idle-copy`, `session`, `old-unit`, `mac`, `outside`, `ended-work-folder`, `retired-unit-run`, `astra-review`, `scratch` and `dataclass-code`.
`sweep.row_kind` gives the kind of each removal list row. On the Mac each row is `mac`.
The root record is `/var/lib/claude-removal/approvals/<kind>.json`. It holds `kind`, nate's `words`, and `first_run_sha256`.
Root must own the record, its folder and each folder above it, and no group or other user may write them.
The root record is a lock that no agent can open: an agent has no sudo, so an agent cannot write it.
Without a valid approval, remove mode keeps each row of the kind and prints `<kind> (<words>) waits for nate's approval: <path> is missing or not valid`.
The path is the root record. For a yes record that does not count, the text also gives the path of the yes record and the reason.
The sweep reads the approval of the kind of the row again before each row. When the approval of one kind ends, the rows of the other kinds continue.
The worktree, session and Mac sweeps print `... sweep: report only. <that text>.` and remove nothing of the kind.
Inside a user namespace root cannot be checked. There the root record is `~/.local/state/removal-approvals/<kind>.json`, owned by the user.
The bubblewrap proofs write these records (`removal_bwrap_test_support`). The live sweep runs in the first user namespace and does not read them.
`sweep.py first-run <kind>` prints the rows of one kind from the removal list of the newest full sweep that judged the session folders: path, size and reason, the total, and `first_run_sha256`.
The sweep does not measure each row. Such a row has size 0 in the list, and `first-run` prints `not measured`, except for the kinds that it measures itself.
`sweep.UNMEASURED_ZERO_REASONS` holds the reasons of these rows. For each other reason, 0 is a measured size, for example of an empty scratch folder.
For `finished-worktree` and `finished-worktree-equal`, it also prints the build folder with its size and the branch below each checkout, or the reason that the worktree stays.
For a checkout that exists, `first-run` runs the check that the sweep runs before the removal (`sweep.WorktreeEndCheck.keep_reason`).
For a checkout that is gone, `first-run` reads the marker of the started end. Without a marker of the kind of the row, the worktree stays.
A worktree that is now of the other kind, or that is no longer finished, gets the line `stays: <reason>`. It does not count in the worktrees that go or in the size.
These two kinds measure the build folder of each worktree that goes, and `idle-copy` measures each copy that exists (List 1161). A copy whose folder is not at its own path, because it is gone or renamed for its removal, is `not measured`. No other kind measures at `first-run`. A folder with a part that it cannot read is `not measured`. A folder without files has the size `0.00 GiB`.
`first-run` runs all checks of `finish` for each worktree (`finished_worktrees.check_finish`), also of the branch here and on origin. A worktree that the removal keeps counts as one that stays. The sweep checks each worktree again before the removal.
The digest is the SHA-256 of the list lines of those rows. The command removes nothing.
Then it prints the approve command with the kind and the list path, and two lines to show nate in the text that asks for the yes:
`A yes also covers later rows of this kind.` and `<kind words>: <total> (<kind> <first 12 characters of the digest>)`.
For `outside`, the first line is `A yes covers only the paths of this list.` A new list has a new code and needs a new yes.
The text in brackets is the list mark. The `total:` line has the same `<total>`, in one of these forms:

- Each row is measured: `<n> rows, <x.xx> GiB`.
- Some rows are measured: `<n> rows, <x.xx> GiB, <m> rows not measured`.
- No row is measured: `<n> rows, size not measured`.
- `finished-worktree` and `finished-worktree-equal`: `<n> rows, <g> go now and <s> stay, <x.xx> GiB of build folders`. It counts only the build folders of the rows that go. `, <m> rows not measured` can follow. Without a measured size, the end is `size not measured`. If no row that goes has a build folder, it is `no build folders to remove`.

`outside` has its own list, `outside-<hex>.jsonl`. `scripts/lint/outside_sweep.py list --review <file>` writes it on natedev and removes nothing.
It is for one cleanup of the reviewed folders outside the folder model. A review names each path, in groups. The program adds no path.
The program checks each path again. A path stays when one of these checks fails:

1. The path is absolute and plain, exists, has no link in it, and is a folder or a regular file.
2. It is not a folder that must stay, and not a folder above one: the home folder, a root of temporary data, a unit worktree, the session folder of a staff row or of a running session, or a mount point. It is not directly in the home folder. Neither its name nor the name of an entry in it has the id of a running session. The session folder of a staff row is the folder with the name of the row, and each folder with a record in `.holds` that names the row or its present session. A record that the program cannot read keeps its folder.
3. It is not in another path of the review.
4. It holds no Git repository and no Git objects (a folder with `info` and `pack`), and it is not in one. The one exception is `~/.claude/.git/worktrees/*/cloud-gates/*`, the saved results of cloud tests.
5. Each entry in it belongs to this user, and none changed after the time `unchanged_since` of the review file. The summary names this time. The check reads the change time (ctime), which a copy or a move with an old time also sets. No entry is a link into `/nix`, because such a link can keep a built system. No program accepts connections on a socket in it. The sweep connects to each socket file, and only a refused connection proves this.
6. No process of this user that the scan can read uses it, and no process names it, or a path in it, in its command line. The check does not find a relative path, a variable other than `HOME`, a pattern (`*`), or a path with a space in the text of a shell command.

Checks 2, 3 and 6 compare files, not names, because one folder can have two names (`/session`).
If the process scan is not complete, the program writes no list.

The program prints a summary of each group: the count, the size, what it is, what is not in it, and three examples. Then it prints each path that stays, with the reason.
The rows have the reason `outside the folder model, no work of a person`. `sweep.py prove outside` uses `outside-removal-proof.json`.

`scripts/lint/outside_sweep.py remove` removes the paths of the approved list on natedev, and no other path. The sweep timer does not start it.
It needs `removal.mode = remove`, the proof record of `outside`, and nate's yes. The yes must be newer than each stop of the kind.
The yes holds the rows of one list. A new yes for `outside` replaces the earlier yes, so finish the first list before a second one.
Each path gets all checks again immediately before its removal, and two more checks:

1. Its fingerprint is the same as in the list. So no entry in the path changed after the list.
2. No program holds an `flock` lock on it, if it is a file. The program holds the lock itself while it removes the file.

The removal takes only the entries that the last check read. A new or changed entry stops the removal of that path.
The program reads the permission again before each removal.
It reads the folders that must stay and the files in use again when the last read is older than the time that it took, about 1.4 seconds.
Two paths of the list can hold the same file (a hard link). The removal of the first path changes that file, so the second path stays and needs a new list.
It prints `removed`, or `stays` with the reason, for each path that exists. The totals at the end also count the paths that were gone.
`sweep.py stop outside`, a changed yes record, a signal or an incomplete process scan ends the run before the next removal.
If a removal stops in the middle of a folder, the rest of that folder stays and needs a new list.
The sweep judges `old-unit` and `idle-worktree-output` last, so a list can miss rows of these two kinds while that sweep runs or after it stops.
For `ended-work-folder`, `retired-unit-run`, `astra-review`, `scratch` and `dataclass-code`, `first-run` reads the newest tmp sweep list (`tmp_sweep-<hex>.jsonl`).
The approval words for `ended-work-folder` are `folders of ended work`.
This kind covers the whole folder of one piece of work: a List item, a plan phase, a style ticket, a merge order or a task.
The sweep finds the folder by its `work.json` (`scripts/direct/work_record.py`) and reads no folder name (`scripts/lint/ended_work.py`).
1. The work ended. Work with a List item ended when the item closed. Delivered is not Closed. If the work started after the item closed, the start time counts. Other work ended at the `end` time of its record.
2. `work_folder.keep_days` days passed after that time.
3. No open phase, worker, running command, process or file claim uses the folder. An open phase keeps the folder of a Closed item.
4. The folder has no `KEEP` file and no `bulk/KEEP` file.
5. Nothing in the folder changed in the last 4 hours, and its Git work is saved.
6. No work folder directly in the folder stays. Later work of a List item can be in `L<n>/<name>`.
A folder with an unreadable record, or with an item that the List cannot find or read, stays. The sweep names it.
A folder with no `work.json` is outside this kind.
`progress_history.py work-folder` writes the record when it makes the folder, also before the phase starts.
The scratch guard refuses a new folder that an agent makes by hand beside the `unit` folder (`build-memory-admission.md`).
The sweep lists a closed phase folder without `work.json` in `<run>/phases/` with no removal kind.
A `KEEP` or `bulk/KEEP` file keeps the folder off the list.
A folder with a `work.json` gets no row from another rule. A retired run goes as one `retired-unit-run` row.
`scripts/direct/record_old_work.py --dry-run` prints the record of each work folder that is older than work records. Without `--dry-run`, the command writes the records.
It removes no file and replaces no record. It reads the phase history, the List item and the merge order of the folder (List 1103).
A folder with no proof gets no record and stays. The command prints its reason.
`end_old_phases.py` ends the open phases that had no event for `work_folder.keep_days` days, because an open phase keeps its folder.
`scripts/direct/end_old_phases.py <unit> --dry-run` prints each such phase with its answer. `--all` covers each unit. Without `--dry-run`, the command ends the phases. It removes no file.
- A pass, a wait, a file claim, an open List item or a commit that is not on main keeps the phase open. The newest open phase of a unit stays open.
- A Closed item or a commit on main ends the phase as completed. A phase with no item, no commit and no style ticket ends as dropped.
- The style ledger gives the answer for the phase of a style ticket with no item and no commit. A merged ticket ends the phase as completed, and a dropped ticket ends it as dropped. For each other answer, the phase stays open.
- The work record ends at the time of the command, so the folder stays for `work_folder.keep_days` more days.
`tmp_sweep.py --work <List item or id>` prints the same judgment for the folders of one piece of work. It removes nothing.
Remove mode requires `ended-work-folder-removal-proof.json` and nate's approval of `ended-work-folder`.
The sweep reads the record, the List and the uses of the folder again before removal.

The approval words for `astra-review` are `folders of old Astra reviews`.
The sweep can remove a folder in `/tmp/claude/astra` seven days after its last change if no source names it.
It reads `~/.claude/docs` and the shared folder sources below. An unreadable repository document keeps every Astra folder.
It keeps open reviews, questions that await Nate's answer and open passes.
A review that broke off without an end record goes, because nothing can end it later.
A worker dispatch, a pending document job or a staff launch folder keeps the review.
A behavior check's `.run` pointer or clear result alone does not keep it. The next `run` replaces missing proof.
The sweep keeps unreadable data, unknown names, links, shared files, bare Git repositories and unsaved work.
It checks current run folders and processes again before removal.
After the rename it checks changes and both review locks. A failed check restores the folder.
Removal requires `astra-review-removal-proof.json` and nate's approval of `astra-review`.

The approval words for `retired-unit-run` are `retired unit runs`.
The sweep lists the whole run folder once when the recorded owner has no staff row.
A missing worktree alone does not qualify. Open phases, staff run pointers and active workers keep the folder.
Process use, recent changes and unsaved Git work also keep the folder.
The sweep checks every folder level for unsaved Git work.
Remove mode requires `retired-unit-run-removal-proof.json` and nate's approval of `retired-unit-run`.
The sweep checks the run again before removal.
The `scratch` kind covers only the scratch folder of an ended session that holds no file at any depth (List 748).
A folder that holds a file, a link, a socket or a FIFO gets no row of the kind `scratch`.
A tree of more than 1,000 folders also gets no such row (`holds_no_file`). The reason is `the folder holds a file or too many folders`.
The folder name must match a full session id under a project folder or the session temp root.
The folder must stay idle for `tmp_sweep.task_idle_seconds` (seven days by default).
A running session keeps it. A staff row with that `id` or `current_session` keeps it, even if the staff member paused or exited.
A member keeps its staff id when it moves to a new conversation, so the folder with that id stays.
Unreadable records, worker use and process use also keep it.
A path into the folder in any shared folder source keeps it. The reason gives the file or the repository and path.
A path has the session id as one component, also when the path is cut to `<id>/scratchpad/...`. The id alone keeps nothing.
Quotes, `*`, a backslash or a brace list can be between the id and the slash. The id can have upper case letters.
The shared reader in `scripts/lint/scratch_references.py` checks these sources for session paths and Astra names.

1. The vault under `vault_root` in `issue_score.conf`, except `.git`, and the List records.
2. Text files in `refs/remotes/origin/main` for every repository from `build_targets.repositories` and the `main_checkout.` keys in `build_folders`.
   The reader searches each commit once per process. A shallow tree suffices. A missing ref or Git error keeps all folders.
3. Each account's `projects/*/memory`. Accounts can share the same projects folder.
4. All files under `~/.local/state/showrunner/*/session`. The reader skips `behavior_checks` and `family-moves`.
5. Only direct `*.md` files in `<session root>/*/unit`. On natedev the root is `/session`.
6. All files under `~/.local/state/unit-queue`.

Pictures use sources 2 through 6 in addition to the picture sources above.
For sources 3 through 6 the reader reads each linked file by real path once and skips linked folders and broken links.
A live file can change or disappear. The reader tries up to three times and retains names from every read.
A read or directory error in sources 2 through 6 keeps all four kinds.
In the vault, it reads a linked file and skips a linked folder and a broken link. A link in a List folder keeps every session folder.
A missing vault or List root, an unreadable file or folder, or a damaged List item keeps every session folder. The reason names the file.
A sweep reads the files once, when the first folder qualifies. Before each removal, it reads the changed files again.
A name that the sweep read one time stays for that run, also when the note moves or changes.
The sweep does not see a path that a file gets after that check, an id that is cut short, a path to a parent folder, or text in a compressed file.
It also does not find UTF-16 text, a double percent code (`%252F`), an HTML or JSON character code of the slash, or an id across two lines.
A brace list hides an id more than 256 bytes from its slash. Backticks or brackets between the id and both slashes also hide it.
It can miss a note that moves during the first read.
The List folder of one owner that is missing from the start of the sweep is no fault, if another owner has a List folder.
The Mac has no List records, so a sweep there keeps every session folder.
Use three clean tmp sweep lists for `sweep.py prove scratch`.
Removal requires `scratch-removal-proof.json` and nate's approval of `scratch folders of ended sessions`.
The sweep checks the folder and permission again under the locks. After the rename, it checks the staff rows and the files one more time.
The removal deletes only folders (`RemovableEntries.FOLDERS_ONLY`). A file that comes during the removal stays, and the folder gets its first name back if that name is free.
The sweep records the cause `ended session scratch` in the build log. The recorded size is 0, because the folder holds no file.
The sweep only lists other temporary entries and `dataclass-code` rows. The latter have no proof record.
A kind gets no new class of row after nate approves it. `sweep.row_kind` maps a fixed set of reasons to each kind.
A row of another reason has no kind and stays: `kept <path>: the reason '<reason>' is in no approved kind`.

#### nate's typed yes

1. The producer runs `sweep.py first-run <kind>` and asks nate for a yes in its tab. One text holds the question and the last two lines of `first-run`, for each kind. It is the last text before the yes.
2. nate types yes in that tab.
3. The producer runs `sweep.py approve --words "<nate's exact words>" <kind>=<list> [<kind>=<list> ...]` without sudo.

One yes approves each kind that the command names. If one kind fails, the command records no kind and prints the reason.
If a save fails, the command also removes the older yes record of each kind up to the kind that failed. It gives no notice for this.
Each `<list>` is a file in `~/.local/state/removal-lists`, and each kind needs its proof record and at least one row.
The session is the caller. `--session <id>` names another session.
The command writes `~/.local/state/removal-yes/<kind>.json` (`scripts/production/removal_yes.py`).
The yes record holds `kind`, `words`, `time`, `session`, `producer`, `transcript_bytes`, `report`, `first_run_sha256` and the list `rows`.
The record alone approves nothing. The command and each later removal check use these rules. The command reads the whole transcript. A later check reads the saved part first:

1. The digest of the rows equals `first_run_sha256`.
2. The transcript is in the project folder of a producer's worktree. The transcript of a unit, a showrunner or a subagent does not count.
3. The whole prompt equals the recorded words at the recorded time, and the prompt record holds it as typed by nate. A peer message, a hook text, a pasted block, a script line and a tool result do not count.
4. The words are a plain yes. The first word is `yes`, `ok`, `okay`, `approve` or `approved`. Each other word is in `removal_yes.OTHER_WORDS`: `for`, `sure`, `to`, `all`, `that's`, `thats`, `it's`, `fine`, `good`, `please`, `delete`, `remove`, `them`, `it`, `go`, `ahead`, `recommended`, `thanks`. Case, dots, commas and brackets do not count. All other text is no yes, also `yes?`, an emoji or the name of a kind. The command prints the words that are not permitted, and the producer asks nate again for a plain yes.
5. The last producer text before the yes must show the list mark of each kind. It must follow the previous human turn. Each text block counts as one text. The check ignores empty text and a single `—`. Time sets the order. File order resolves ties between texts.
   A command, a paste and a prompt outside the prompt record each count as a turn. The check uses `sentAtMs` on each human user row that has this key, even without `promptSource`. The value must be a whole number of Unix milliseconds from zero through the row time.
   Each delivery consumes the newest unused `enqueue` row with the same words, if one exists. A queued prompt uses that time only when it lacks `sentAtMs`. Commands and pastes without `sentAtMs` keep their row time.
   All turns with the same delivery time must agree on one valid time of typing. If the time is missing, invalid or ambiguous, the user must type the yes again. If a mark is absent, the producer shows all list lines again in one text and asks again.

A process checks each record one time. It reads only the `transcript_bytes` part, and the whole transcript only if that part does not prove the yes.
The yes record stops a fault and a wrong record. A program that types into the producer's terminal can forge a yes. Only the root record stops that.
If the check of a yes record fails, the kind stays off. The sweep prints the kind and the reason and sends the producer one notice for each new fault.
The file `~/.local/state/removal-yes/<kind>.told` holds the reason of the last notice. The sweep removes it when the fault ends, so a fault that comes back gives a new notice.
If the sweep cannot read the producer from the record, the holder of the `build-folder-sweep-alerts` duty gets the notice.

`sweep.py stop <kind> [<kind> ...]` switches off kinds. It writes the time to `~/.local/state/removal-yes/<kind>.stop`.
Run it on the machine of the kind: the Mac for `mac`, natedev for each other kind. `outside` is permitted on both.
If one kind is of the other machine, the command names that machine and writes no file.
A running sweep reads the stop file before each row. A root record with no `approved_at` time is older than each stop.
A newer yes or a newer sudo approval starts the kind again. An unreadable stop file keeps the kind off.
A stopped kind gives no notice. A yes record that is damaged after the stop gives one.
The kind `mac` accepts only the root record, so only the sudo command starts it again.

#### The root record

nate writes a root record with `sudo ~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py approve <kind>` at a natedev terminal, or at a Mac terminal for `mac`.
It refuses without root, without `SUDO_USER`, or without a terminal. It reads the removal lists and proof records of `SUDO_USER`.
It shows the rule, the proof record and the first-run list with totals. A kind with a missing proof record cannot be approved.
nate types `yes` and then his words. The record holds them, the digest, the report path and the time.

## Cleanup of places outside the model

Run `~/.claude/scripts/lib/py ~/.claude/scripts/disks/cleanup_old_folders.py` to list old places outside the model.
The command refuses root before it reads any folder.
Each machine checks only the processes of the caller.
The kernel hides paths for processes with capabilities that the caller lacks.
It also hides paths for processes that prevent memory dumps.
Cleanup skips these processes, as the build folder sweep does.
Each other unreadable process keeps every row.
The first line gives the count and total size of the folders to remove.
The total includes known sizes only. The line gives the count of unknown sizes.
The list uses GiB when the total reaches 0.01 GiB. Otherwise it uses MiB.
The next line counts the folders that stay, if any.
`Programs checked` identifies the user in the local scan.
The table has four columns called `Machine`, `Place`, `Size` and `Result`.
Each folder that stays shows `stays:` and the reason.
A program use shows the program name, PID and action.
If the tool cannot read the program name, it shows `<command unavailable>`.
The command reads the configured places from `config/disks.conf`.
The list approves removal only for places that the cleanup settings name and their side files.
If no setting names a folder, its row can show `the cleanup settings do not name it`.
Each row shows the place, the machine, the size when measured, and the result of the checks.
On natedev it also reads the Mac list over SSH. When SSH fails, the command shows the first error line if available.
A machine with no list-only folder has no `cleanup.list_only` keys. The Mac has none.
`/build/sccache` is a shared tool cache from the system configuration. The cleanup lists it and keeps it.

Gate suites use `<build root>/test-runs/<repo>/<unit>/<copy>` for numbered copies.
Worktrees use their output name in place of the copy number.
The main checkout uses `<build root>/test-runs/<repo>/main`.
The Mac Linux guest gate uses `<roots.gate.mac-linux>/test-runs/<repo>/mac-linux`.
The guest runner reads `roots.gate.mac-linux` by its exact key. Bubblewrap binds the parent at the same path.
Direct tests in the fixed guest checkout use `<checkout>/target/test-runs`.
A direct test under `copies.py run` uses the gate parent of its copy, because the run holds the copy name.
`testing_folders.prepare_test_runs_parent` makes this choice when an inherited `COPIES_COMMAND_LEASE_FDS` descriptor is the copy's lease lock.
A gate without a modeled checkout uses `$TMPDIR/gate-test-runs`. Direct tests use `$TMPDIR/test-runs`.
Both routes reuse the temporary root when `DEVTOOLS_TEST_RUN_FOLDER` matches a `TMPDIR` run directly under either parent.
A test run keeps its run folder in the process as well as in `DEVTOOLS_TEST_RUN_FOLDER`, because a test can clear the environment.
When `CONF_DIR` names a fixture, `build_root()` refuses a root that holds the run folder and keeps the repository value of `roots.build`.
That root is the live build root (List 431). A private fixture root that holds a run folder stays usable.
The refusal is `LiveBuildRootInTest`. Give the fixture a private build root.
A claim or removal check of a path outside the root does not use the root, so it gets no refusal. A test socket folder under `roots.system` is such a path (List 431 base red on natedev).
A claim or removal check of a path in the test run folder or the gate module folder (`MERGE_GATE_MODULE_DIR`) gets no refusal either. On natedev both folders, and the `TMPDIR` in them, are under `/build`. A direct run uses the run folder; a queue gate run gives each module its own folder.
The AWS gate box runs its suites under `roots.gate` (`/dev/shm`), because its root disk makes the suites wait (bob, List 542 choice c).
The gate keeps the folders and recovery records of earlier runs.
The next process’s first socket allocation sweeps unlocked entries in `test-sockets` (`scripts/lib/socket_test_support.py`, `socket_parent`).
`send.py` makes the private folder of each relay socket in `claude-send` under `roots.system`, because a socket address must stay short.
A helper process removes that folder when the sender ends or stops.

The command lists each direct entry under `roots.gate`.
The list shows `t-` and `targeted-test-` rows first.
The size includes the folder records. The list shows the age in days when available.
The list reports each ended program once per row. The JSON keeps each record.
If a record name is too long, the folder stays. The list shows `this tool cannot check the folder records`.
The newest time includes the lock and lease files.
If the command cannot read the gate root, it shows one kept row for that root and lists the other places.
The list keeps a gate row that contains a `.git` file or folder at any depth.
It also keeps a bare repository that it identifies by name.
The list shows `it may hold a Git repository; a person must check it first` for these rows.
The command keeps folders with an `objects/info/alternates` file at any depth.
The list shows `it may use data from another Git repository; a person must check it first`.
The removal guard removes the lock and lease files after it removes the folder.
Cleanup can miss a write by a process with the same user ID between the entry's last check and source removal.
The gate check uses file names and runs no Git commands.
The command keeps other rows whose Git directory, registration, alternates, or local origin use the gate root's filesystem.
These rows show `Git names a place on the memory disk; a person must check it first`.
The command keeps every folder with a `run.json` recovery record.
It keeps unknown entries, top-level links, mounts, and folders in use.
It keeps orphan side files and entries with unreadable evidence.
On natedev, the parent uses `/proc` to check thread paths.
It checks the working directory, root directory, executable, open files, and file mappings.
If it finds a reference to the gate filesystem through a path outside the gate root, it keeps every gate row.
The list shows `a program can use the folder through another path, and this tool cannot check that`.
The command keeps a row if any entry belongs to another user.
The list shows `some files belong to another user, so this tool cannot check all program use`.
It also keeps a row if the lease start identity is invalid.
A gate folder that passes the checks shows `stays: the cleanup settings do not name it` if `cleanup.dead` omits it.

On natedev, the list finds `.saved-target-*` folders directly in `~/rust`.
It also checks `~/worktrees` and its subfolders to a depth of three for saved targets.
It checks each saved target for use and verifies the inner `target` folder.
The check accepts known Cargo, cargo-mend, rust-analyzer, Hana test, and nextest output.
The check reads known cargo-mend executable links without following them.
The check reads every entry under `target`.
It checks the entry type for each known name and requires regular files for output pairs.
Unknown output, other links, or extra entries beside `target` keep the folder for review.
Each configured `/build/p-*` row includes its `.lease.json` and `.lock` files.
The Mac row for `~/worktrees/claude-prioritize-index-refresh` also includes these files.
The command keeps the folder and both files if the lease PID is alive.
Cleanup takes the folder lock without waiting before it removes the folder.
The removal guard checks the held lock again before deleting each side file.
It removes the lease file before the lock file.

On natedev, the command also lists old `p-*` folders and old places directly under `~/worktrees`.
The command reads a link's target text before it checks whether the target exists.
It keeps links into protected paths without reading those targets.
For a live target, the command keeps the link if a process uses it in `PWD` or a staff row names it.
Other `PWD` read errors and staff record errors keep live links.
Removal unlinks the checked link and leaves its target in place.
Side files with an existing base entry stay with that entry.
Orphan side files are list-only. Their rows show lease or lock problems.
Discovered real folders outside the model are list-only unless a cleanup setting names them.
The list names the process and its staff row when it finds use.
For other real folders, it shows the Git branch when available, the uncommitted changes, and the commits that are on no remote-tracking branch.
If a repository has its own `.git` directory, the count covers `HEAD` and all local branches. The row also shows the number of stash entries, if there are any.
For a linked worktree, the count covers only `HEAD`. Its other branches and the stash belong to the source repository.

On both machines, the command also lists each folder directly in `~/rust` that `config/rust_roots.txt` does not name, and each folder in `~/rust/scratch`.
It skips links, files, folders of other users, protected paths, and places that the list already has.
These rows are list-only. No approval removes them, and the digest does not cover them.
Each row shows the size, the last change, and the program that uses the folder.
It also shows `owner:` with each staff row whose worktree is the folder or is in it, or `no staff row found`.
If the folder holds Git repositories, the row shows the same Git state for each one with its relative path.
For a bare repository, or if the command cannot read the whole folder, the row shows `it may hold a Git repository; a person must check it first`.
If the command cannot read `config/rust_roots.txt`, `~/rust` or `~/rust/scratch`, it shows one kept row for `~/rust` with the reason instead of all these rows. It lists the other places.
In the JSON, `rust_folder` holds the last change and the owner. A Mac row without this field shows neither.

The list checks each path, its identity, and mounts. It keeps model folders for known repositories and their parents.
The list shows `a keep file protects the folder` when a keep file prevents removal.
For a fixed build folder, the list shows `this tool cannot remove a fixed build folder`.
The list keeps folders with open files, a live lease, or a held lock. It also checks leases in child folders.
The command reads `/proc` when it is available. Otherwise it uses `lsof`.
An incomplete process scan keeps configured folders, worktree links, and orphan side files.
Missing file descriptor or environment data keeps the scan incomplete while the process still exists.
The list header and keep reason name each unreadable process by PID and command.
The list shows uncommitted changes, the number of commits that Git has not pushed, and the presence of a stash.
The command reads the checkout's Git config as text before it runs Git.
It keeps a checkout with an include and does not run Git on it.
The command checks Git metadata without following links. It keeps a row for review if the metadata contains a link.
Git pointers must stay within the row and its named registration.
Git skips system and global config during cleanup, including when it saves a checkout.
Cleanup disables Git hooks, file monitoring, and configured ignore and attributes files.
A local Git config value that names a protected path keeps the row for review.
Cleanup checks that Git uses the row path as its worktree root before it runs Git status.
The list keeps bare repositories, folders with nested Git metadata, and clones with no local source.
The list shows a clone's local origin and keeps the clone if another repository uses its Git objects.
The digest covers the rows, Git state, and stash reflog commit IDs. It does not cover the `~/rust` folder rows.
Cleanup skips `~/rust/hanadocs`, `/build/cargo`, and `/build/old-*` before it reads their folders or Git metadata.
On natedev, setup reads the names in `/build` and checks each protected entry without following links.
It stops if a protected entry is a link or is not a directory.
The child checks files, runs Git, and removes approved rows inside a `bwrap` mount namespace.
The namespace puts an empty, read-only filesystem over each existing protected folder.
If `bwrap` cannot set up the namespace, the command stops before the scan.
The child checks the names in `/build` before and after the scan. It refuses the list if a protected name has no mask.
The child checks those names again before it starts Git or calls the removal guard.
The parent reads the process table. It compares mapped paths and link targets as bytes.
It checks the descriptors, working directory, and root of each live task.
The Linux sweeps also keep a folder if a sealed program mounts it or a subfolder at another path.
For a single folder, it stops checking a process when it finds a use of that folder.
An unreadable task makes the process scan incomplete. The scan skips tasks and descriptors that disappear before the read.
It checks each path as printed and without a trailing ` (deleted)`.
It checks every combination of literal `\012` and newline for each of those paths.
More than four `\012` sequences in one path make the process scan incomplete.
The temporary sweep, build sweep, and cleanup use the same rules to decode process paths.
Both sweeps keep entries when the process scan is incomplete.
The temporary sweep reads only the processes of its own user. A process that the kernel hides does not count.
If another process of this user cannot be read, the temporary sweep repeats the scan once.
If the second scan is also incomplete, the sweep keeps every entry. The reason names the process and the failed read.
The standard natedev list includes the Mac folders unless the caller specifies `--host-list` or the Mac does not answer.
If any folder qualifies for removal, the last line gives the full command with `--go` and the digest.
`--host-list --json` gives the digest of the local list.
The digest of the default natedev list also covers the Mac response or the absence of a response.
The table quotes folder paths and Git paths. A list-only row also shows any scan error.
For each removal, the table says if the command also removes the folder records.
The JSON field `sidecars` gives the file names of these records.
Only Nate runs the command with `--go <digest>` by hand.
No timer, service, hook, or session runs it.
The command checks the fresh list against the digest. The Mac checks its own part of the list before removal.
The removal guard checks every approved entry under the folder locks before the first deletion.
After this check, the child requests a fresh process check with the locks held. It keeps the row if use is found or the scan is incomplete.
The process check includes the Git registration. It also counts processes that name a path in `PWD`.
It removes the `.git` entry after the other checkout entries.
The child checks side files again with the lock held before it removes them.
It keeps the side files if a process uses one or the scan is incomplete.
If removal stops after a deletion, the command lists each entry it deleted.
The child sends each removal result at once. The parent prints each result even if the child stops during a later removal.
It saves a registered linked worktree to `refs/rescue` in its source repository.
It checks the stash reflog again after the save.
The list and removal both keep a Git-locked worktree.
The guard removes only the approved worktree entries and the selected worktree's registration.
The list shows `Git work folder:` for a linked worktree. The digest covers its Git directory path before removal.
It saves a clone and pushes the saved commit and its unpublished branches to `refs/rescue/<place>/` in the local origin.
The command checks those refs in the origin. It keeps the clone if any save, push, or check fails.
The clone check reads Git object alternates under `~/rust`, `~/worktrees`, and the configured build root.
It skips absent rows before it resolves repository paths.
The check reads the immediate children of `~/rust`. It scans the other two roots to seven levels.

## Mirror receive

The receiver checks the executable and destination before it takes a lease or recovers a stage.
The receiver needs no activation record.
The receiver checks the move lease.
It opens existing path components without following symbolic links.
The configured Mac mirror root can be a symbolic link.
The receiver checks the identity of the directory that the configured root selects.
A fixed offload receive checks the holder receipt, the held dispatch fence, and the checkout identity.

The receiver takes the Mac repository group hold before the publication and mirror leases.
The destination must have a publication name.
The receiver checks that the move lease covers that name before it creates parents or changes metadata.
Recovery closes the shared descriptor that the launcher transferred.
The launcher repeats the checks and takes the exclusive group lease.
Another shared holder blocks recovery and keeps the pending authority intact.
The receiver starts the command in the pinned checkout.
An rsync receiver uses a relative destination in that checkout.
The receiver checks that it can inspect process groups before it starts the transfer.
It holds the leases while it checks for active children after the leader exits.
Before transfer, a separate process takes copies of the lease descriptors.
If a scan fails or cleanup exceeds its time limit, the receiver sends a stop signal and reports failure.
The separate process then holds the leases until the kernel reports that the group no longer exists.
A disconnect interrupts the transfer only if the group still has active members.
If the leader returned success and the group ended, the order of the two pipe closures does not affect success.
It retires recovered removal authority after the transfer succeeds.

## Folder operations that use a name

The removals through `CheckedRemovalTree`, the copy to a move stage and the moves through `rename_checked` use an open folder or a saved identity.
`rename_checked` moves a worktree and a conversation folder. It refuses a replaced source and an occupied destination.
Before it moves a linked worktree, `worktrees.py` makes the checks of `git worktree move`. After the move, `git worktree repair` records the new path.
The exit code of that command also covers other worktrees. The move thus reads the registration and the `.git` pointer of its own worktree.
If they are wrong, a move without a journal puts the folder and its registration back. A move with a journal completes on its next run.
After a stop between the move and the repair, the next run of the same move repairs Git and completes.
The operations in this table use the name of a folder or file after its check.
A program that replaces the entry between the two gets the write or the move.
All these operations keep the name because they can lose no work of a person.

| Operation | Place | What a replacement can change |
| --- | --- | --- |
| Creation of a linked checkout or a numbered copy | `lib/build_folders.py`, `_create_build_folder` | Git data in another repository: a branch, a registration, objects. No work file. |
| Fetch, push and `git worktree add` of a landing | `lib/land_main.py`, `run_git` | Git objects and refs. No work file. |
| Registration of a fixed build checkout | `lib/build_folders.py`, `_register_fixed_build_checkout` | Registration data of a build checkout. |
| `git worktree repair` after a move | `worktree/worktrees.py`, `_repair_linked_checkout` and `_publish_move_source` | Git pointer files or a registration. |
| Fetch for a Mac smoke folder | `mac_test/mac_queue_worker.py`, `run_smoke_folder` | More Git objects. Nothing is lost. |
| Write and removal of a Mac run bundle | `production/mac_run.sh`, prepare and cleanup | One temporary file with a random name. |
| Replacement of a `target` folder with its link | `worktree/worktrees.py`, `_link_with_held_target` and `_save_target_and_link` | Build output. |
| Clone into a copy | `copies/copies.py`, `initialize_git` | Data of a scratch copy. |
| Publication of a Mac queue run folder | `mac_test/mac_queue_run.py`, `run_directory` | Run state. |
| Move of a conversation entry | `worktree/worktree_links.py`, `MovedEntry` | One conversation file. Only its own session writes it, and that session is stopped. |
| Removal of a dispatch fence | `mac_test/offload_folder_record.py` and `mac_test/offload.py` | One empty lock file. |

## Publication root record

Each publication state keeps `roots.json`, the identity of each root that a hold names.
A root that a later hold finds with another identity is refused until the original root is back.
A tmpfs root record names its boot, and the next boot drops it.
Each hold takes a shared lock on its root before it records the root.
`build_folders.py prune-roots` lists the record of each missing root in this host's account state. It writes nothing.
`build_folders.py prune-roots --apply` drops each listed root that has no held name. A missing root with a held name stays.

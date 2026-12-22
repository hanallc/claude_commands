# Design: keep the build output folder clear of old artifacts

Status: draft 2 for nate's review, 2026-11-21 11:55 EST. Written by resources for bob and the builds showrunner. Draft 2 answers bob's nine review points of 11:40 EST and queue's two removal paths. It changes no code and no config. The removal hold stands until nate approves this design and its tests pass on main.

nate, 2026-11-21 11:28 EST: "our first priority was to move to the new build output folder model - and then i want to have a designed implementation, bubble wrap tested, to keep that folder clear of old artifacts prioritizing things not in use or that can't be used by any new warm build".

## 1. Scope

- The tool works only in the item 143 folder model, after the switch: `/build/<repo>/<unit>/<short-name>`, `/build/<repo>/<unit>/<number>` and `/build/<repo>/main` on natedev, and the same forms under `~/build` on the Mac.
- Section 8 lists every top entry of `/build` and what keeps it clear. A top entry in no form and not in that table gets an alarm to builds, never a removal.
- It removes only Cargo output. It never removes source, a Git folder, a lock file, a lease file or a link.

## 2. "In use": how the tool knows

A folder is in use when any one of these is true. The tool checks them in this order, and a failed or unreadable check counts as in use.

1. **The folder lock.** Every Cargo call through the Cargo front holds a shared lock on the folder lock (`scripts/lib/build_folders.py`). A numbered copy holds its kernel lock (`<number>.lock`). The tool takes the exclusive lock without waiting. If it cannot, the folder is in use.
2. **Cargo's own lock.** The tool also takes Cargo's `.cargo-lock` in each profile folder without waiting. A Cargo run that did not come through the front still holds it.
3. **The process scan.** No process has its working folder, its root, an open file or a mapped file under the folder (`/proc`). A process the scan cannot read is a kernel thread, a zombie, or a process of another user; the notes in `builds-resources-deletion-list.md` explain why none of these can build in a natepiano folder.
4. **The live worktree.** For a whole-folder removal only: the worktree that owns the folder has no live session and no process in its source folder.

Checks 1 and 2 are the real guard: a build cannot start without them. Check 3 finds a reader that holds no lock. Check 4 keeps a folder whose worktree is about to build.

The tool holds the exclusive lock only while it removes (section 5), never while it scans.

## 3. "Cannot be used by any new warm build"

Cargo names each compiled unit by a hash of its inputs: the crate version, the features, the profile, the target and the compiler. Each unit has one folder in `<profile>/.fingerprint/<crate>-<hash>` and its files in `deps/`, `build/` and `incremental/`. When an input changes, Cargo makes a new hash and leaves the old files. Nothing removes them. The 10282 old `hana-*` files in `hana-slot1/debug/deps` are this.

### 3.1 How a build marks its units as used (bob point 1)

Cargo writes a fingerprint only when it compiles a unit. A build that finds a unit `Fresh` writes nothing, but it reads that unit's fingerprint files. So the read is the mark of use.

`/build` is mounted `noatime` today, so a read leaves no mark. The design needs `relatime` on `/build`. With `relatime`, the kernel updates a file's access time on a read when the stored access time is older than its change time or older than 24 hours. Each fingerprint file then shows a read at most 24 hours old for every unit any build used, `Fresh` or not. The cost is at most one inode write per fingerprint file per day.

The mount option is a nixos change, so it is nate's (open point 1). Recommended: `relatime`, because it marks every Cargo call, including one that did not come through the front, and it adds no code.

If nate declines `relatime`, the fallback is a used-units record from the Cargo front: after each build, the front saves the list of `.fingerprint` folders that Cargo read. This needs a file-access trace of Cargo and misses Cargo calls outside the front. It is more code and less coverage, so the design does not recommend it.

### 3.2 The live set, for a folder many branches use (bob point 2)

A unit is **live** when one of these is true:

1. **Recent.** Its fingerprint files show a read or a write in the last `cleanup.live_hours` hours (proposed 48).
2. **Reached.** The walk reaches it from a recent unit. Each fingerprint JSON lists the fingerprint hash of each dependency, which Cargo writes as the little-endian bytes of the number in hex. The walk follows these hashes.

Every other unit is **dead**: no build in the last `cleanup.live_hours` hours used it, so it serves no warm branch of that time. A waiting branch whose last build is older than that limit loses its warm units. The limit is a key, so nate sets how long a waiting branch stays warm.

For incremental output: for each crate, the newest `incremental/<crate>-<id>` folder and each folder with a write in the limit are live. Older ones are dead.

A wrong live or dead call costs a rebuild of that unit, never a wrong result: Cargo checks each unit's fingerprint and rebuilds a missing one. A removal during a build is the only real damage, and section 2 prevents it.

**Measured, read only, 2026-11-21 11:45 EST, `/build/cargo/hana-slot1/debug`** (the shared hana pool: 6857 units, 168 GiB). Under `noatime` only writes are visible, so these numbers count fewer live units than `relatime` will.

| Live rule | Live units | `deps/` live | `deps/` dead | `build/` live | `build/` dead |
| --- | ---: | ---: | ---: | ---: | ---: |
| Newest root per crate only (draft 1) | 2700 | 34.5 GiB | 83.2 GiB | 1.2 GiB | 2.1 GiB |
| Written in the last 24 hours | 5572 | 85.8 GiB | 32.0 GiB | 2.3 GiB | 1.1 GiB |
| Written in the last 72 hours | 6487 | 115.0 GiB | 2.8 GiB | 2.3 GiB | 1.1 GiB |

Draft 1's rule would have made every branch but the newest cold. A 24-hour or longer limit keeps the branches of the pool warm and still finds about 33 GiB dead in this folder. `incremental/` (51 GiB) is not split yet.

## 4. The removal order

The tool removes only the shortfall (section 5). It takes each class in full before the next class. In a class, the oldest last use goes first.

1. **Dead units in a folder not in use** (section 3). No rebuild cost for any build in the live limit.
2. **Output folders with no worktree**: the worktree is removed, or its unit is retired (rules 27 and 28). No checkout can build there.
3. **Numbered copies not locked and unused for `folders.unused_days`** (2 days). The next test takes a new copy and builds it cold.
4. **Whole output folders of a live worktree unused for `folders.unused_days`**, by the `.lint-sweep-used` stamp. The next build of that worktree is cold; `sccache` stays warm.

Classes 1 and 2 are the two kinds nate named first. Classes 3 and 4 cost a cold build, so they run only when classes 1 and 2 do not reach the target.

## 5. When it runs: one trigger (bob points 3 and 5)

One systemd timer runs the tool every `cleanup.check_minutes` minutes (proposed 15). Each run does this:

1. Class 1 for each folder whose last class 1 pass is older than `cleanup.class1_hours` (proposed 6) and that is not in use. This keeps each folder clear with no space shortfall.
2. If the free space is below `cleanup.low_free_gib`, classes 2 to 4 in order until the free space reaches `cleanup.high_free_gib`.

Draft 1 had two more triggers. Draft 2 removes them:

- **After each build**: removed. It held the exclusive lock when the next build in that folder was most likely to start.
- **Nightly**: removed. Step 1 does its class 1 work every 6 hours, and class 2 and 3 work waits for low space. No work needs a night run.

**The wait a build sees.** The scan runs with no lock: about 8 seconds for hana-slot1's 6857 units. Then the tool takes the exclusive lock, checks each dead unit again (a build between the scan and the lock may have used it), and removes. Removal ran at about 1 GiB per second this morning (241 GiB in about 4 minutes). A build that starts in that folder during the removal waits:

| Case | Removed | Lock held, so the longest wait |
| --- | ---: | ---: |
| First run on hana-slot1, 24-hour limit | about 33 GiB | about 35 to 40 seconds |
| Steady state, one 6-hour pass | the dead units of 6 hours of builds | a few seconds |

To keep the first run short, the tool removes in batches of at most `cleanup.batch_gib` (proposed 5 GiB) and frees the lock between batches. So no build waits more than about 5 seconds.

## 6. The record (bob point 6)

- **One line per folder and run** in the removal log: time, folder, class, units removed, files removed, bytes, and the result of each section 2 check.
- **One list file per folder and run**: `~/.local/state/build-cleanup/<time>-<folder>.txt.gz`, with each removed path. The log line names its list file.
- List files older than 30 days are removed by the tool itself. They are its own output.

## 7. The bubblewrap tests

Each test runs the real tool in `bwrap --unshare-all --die-with-parent --ro-bind / /`, with a private fixture `/build` bound writable and a canary folder outside it bound writable. The canary lets a test see a write that the read-only bind would hide as an error. The test then checks the files, not only the exit code.

1. **Outside the build output folder.** The fixture puts links, `..` names and a bind mount in the tree that point at the canary. A test also swaps a folder for a link during the walk. Pass: no canary file changes, and the tool prints a refusal for each path. The tool removes through folder handles (`openat` with `O_NOFOLLOW`, no path string after the check).
2. **No form.** A top entry outside the forms of section 1 and the table of section 8 stays, and builds gets one alarm.
3. **In use.** One test for each check of section 2: a child holds the shared folder lock; a child holds `.cargo-lock`; a child has an open file; a child has its working folder inside; a child maps an rlib. Pass: nothing in that folder is removed.
4. **Lock order.** A build that starts while the tool holds the exclusive lock waits, and it then builds with no missing file. A build between the scan and the lock keeps the units it used.
5. **Live and dead, on a real Cargo workspace.** The fixture mounts its `/build` with `relatime`. A three-crate fixture builds with feature set A, then feature set B, then A again (all `Fresh`), then B again (all `Fresh`). Pass: within the live limit, the tool removes nothing of A or B. With the clock past the limit for A only, it removes only A's units that B does not use, and the next `cargo build --offline` of B reports every unit `Fresh`.
6. **Limit.** The tool stops when the free space reaches the high mark (an injected free-space reader), and it runs no class 2 to 4 above the low mark.
7. **Stop mid-run.** A `SIGKILL` during a removal leaves no file outside the class being removed. The next run continues with the same result.
8. **Report mode.** With `cleanup.enabled=report`, the tool writes its list and removes nothing.
9. **Batches.** A removal larger than `cleanup.batch_gib` frees the lock between batches, and a build waiting on the lock starts.

The tests run in the gate (the `integrate`, `test all` and `test nightly` jobs) on natedev and the Mac. The Mac has no `bwrap`. Open point 4 asks nate how the Mac run proves containment.

## 8. Every top entry of /build after the switch (bob point 4)

Sizes measured read only, 2026-11-21 11:00 to 11:47 EST, before the switch. Write rates from this morning. nate's rule: an exception goes to him by name. The rows marked **exception** are for nate.

| Entry after the switch | Size now | What writes it | What keeps it clear |
| --- | ---: | --- | --- |
| `/build/<repo>/<unit>/<short-name>`, `/<number>`, `/main` | (new) | Cargo through the front, for each worktree and copy | This tool, classes 1 to 4. |
| `/build/<repo>/ci/<number>` (the hana runner folders, now `/build/hana-ci`) | 194.6 GiB | The GitHub runners `hana-linux-1` and `hana-linux-2`, as their own users, 4.4 GiB/h this morning. queue, 12:11 EST: `target/` is 95 and 99 GiB | **Exception: almost nothing.** Each CI job end runs `sweep.py --target-dir` on the runner target (`hana-runners.nix:179-185`) with a 160 GiB budget per runner. In 20 runs since 2026-11-14 it removed about 0.3 GiB in total, because each target stays under its budget. The pair can grow to 320 GiB. This tool cannot remove a file of another user. Proposed: the runner job runs this tool's class 1 as the runner user in place of the budget sweep, with the same tests. This is nate's choice (open point 2). |
| `/build/sccache` | 80.5 GiB | sccache, for every Rust build | sccache's own limit (`SCCACHE_CACHE_SIZE=64G` in nixos) removes the least recently used entries. The disk size is 80.5 GiB against that 64 GiB limit; the cause is not checked yet. |
| `/build/session` | 82.8 GiB | One folder per Claude session (`roots.session`, bound at `/session`), 1.8 GiB/h this morning | **Exception: nothing today.** `tmp_sweep.py` reads `roots.session`, and its timer is masked. Session folders are not Cargo output, so this tool does not take them. The tmp sweep stays the owner, after its own re-arm with nate's word (open point 3). |
| `/build/old-cargo`, `/build/old-paths`, `/build/old-slot`, `/build/old-claude` | 2107.8, 623.8, 19.2 and 12.2 GiB | Nothing, after the switch | Removal by hand, by a list with nate's word. The tool never enters `old-*`. |
| `/build/origin` | 12 KiB | A test leak (`alpha/worktree`, made 2026-11-20 18:08 EST) | Its writer gets fixed and the folder removed by hand. Until then it is an alarm under section 1. |
| `lost+found` | 16 KiB | The file system | Not removed. |

No `old-*` root is left on 2026-11-23 at 12:08 PST. bob removed by hand, with nate's word, `old-cargo` on 2026-11-22 at 23:23 PST, `old-claude` and `old-slot` on 2026-11-23 at 12:02 and 12:04 PST (`by-hand.log`).

`/build/paths` was in no list in draft 1. After the switch nothing writes it, so it becomes `/build/old-paths`.

## 9. What removes files today (queue's two paths)

| Path | Can it remove a folder today? | Setting |
| --- | --- | --- |
| `scripts/lint/folder_audit.py` (lines 558 and 859 to 861, which call `scratch.py` line 3308) | **No.** It removes only when `~/.local/state/folder-sweep/armed` exists. That file is absent, and `folder-audit.timer` and its service are masked. Today it prints "would remove" only. | `folder_audit.py arm` creates the file. bob: no re-arm without the fix on main and nate's word. |
| `scripts/production/tidy_wrapped.py` (lines 239 to 242, which call `copies.remove_trees`) | **Yes.** When a production wraps, `production_lifecycle.tidy_state` (lines 579 to 584) calls it, and the `tidy_wrapped.py` command line calls it too. `remove_trees` removes each staff member's idle copies after the scratch idle check and the unsaved-work check. | **None.** It has no arm setting. This conflicts with item 152 ("no automatic removal until the bubblewrap proof"). Proposed: route it through this tool's report mode, so it lists and does not remove until nate's go. This is a code change for builds to assign. |
| `scripts/lint/sweep.py` floor and budget sweeps, `tmp_sweep.py`, transcript retention, `tmpfiles-clean` | No. Their timers are masked. | Masked by hand; bob: do not start them. |
| sccache | Yes, its own least recently used entries in `/build/sccache`. | `SCCACHE_CACHE_SIZE` in nixos. |
| `worktrees.py remove` and `retire` | Yes, the output folder of the worktree that a person or a command removes on purpose. | A command a person runs. |
| `cargo clean` through the front | Yes, the folder of the worktree that calls it. | A command a person runs. |

## 10. Keys (bob point 9)

New keys in `config/build_folders.conf`. New keys need no go; the values go to nate.

| Key | Proposed value | Takes effect |
| --- | --- | --- |
| `cleanup.enabled` | `report` | At the next run. A change to removal is a value change and needs nate's go. |
| `cleanup.live_hours` | 48 | At the next run. |
| `cleanup.class1_hours` | 6 | At the next run. |
| `cleanup.low_free_gib` | 400 | At the next run. |
| `cleanup.high_free_gib` | 600 | At the next run. |
| `cleanup.batch_gib` | 5 | At the next run. |
| `cleanup.check_minutes` | 15 | At the next timer start. The timer unit reads it when it is installed, so a change needs a new install. |

The tool reads every key at the start of each run (`conf.read_or_repository`), so a `/tune` change of any key but `cleanup.check_minutes` takes effect within one timer period. `folders.unused_days` (existing) works the same way.

## 11. What it reuses, and what goes

- It reuses the item 143 forms, the folder lock, the `.lint-sweep-used` stamp, `folders.unused_days` and the `removal_guard.py` record format.
- It replaces the masked floor and budget sweeps of `scripts/lint/sweep.py` for `/build`. Those stay masked until this tool is live. Their removal is a separate change for nate's go.

## 12. Open points for nate

1. `relatime` on `/build` (section 3.1), a nixos change. Recommended.
2. The runner folders under `/build/hana/ci` (section 8): the runner job runs class 1 as the runner user, or another owner.
3. `/build/session` (section 8): the tmp sweep stays its owner and needs its re-arm, or this tool takes session folders too.
4. The Mac: it has no `bwrap`, and nate's rule names both machines. Options: the Mac runs the tests with the fixture alone and the Linux run is the containment proof; or the Mac runs them in a `sandbox-exec` profile that allows writes only to the fixture.
5. The values of the keys (section 10).
6. Whether class 4 (a cold build of a live worktree) may ever run without a person's yes.
7. The go to change `cleanup.enabled` from `report` to removal, after one day of report output.

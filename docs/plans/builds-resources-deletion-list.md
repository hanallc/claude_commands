# Deletion list: kept lint copies on /build (item 152)

Read only. Built 2026-11-21 by resources for bob and nate. Nothing was removed; the removal hold stands until nate approves through bob.

**Status 2026-11-21 11:27 EST:** nate approved through bob at 11:21 EST ("remove"). resources removed the 30 folders marked REMOVED by hand, 11:23-11:27 EST, one typed path each, after the checks ran again. /build free went from 309.7 GiB to 550.5 GiB. Record: `~/.local/state/removal-lists/by-hand.log` on natedev. The hold stands for every other folder.

Checks for each path:
1. Realpath: `realpath` equals the literal path (no link in the path).
2. Root: the path is `/build/cargo/<worktree>/target/package/verify-lint-copy*`. It is a lint copy's cargo output, not a live target or a slot (`/build/slot`, `/build/session` and the worktree's own `target/debug` are outside it).
3. Process: no live process has its cwd, root, an open file or a mapped file under the path (`/proc` scan), and the owner pid of the lint run has ended.
4. Content: the folder holds only cargo build output of the lint copy (`tree/` with `CACHEDIR.TAG`, `debug`, `tmp`). The fixes live in the source copy under `~/rust`, which is not on this list.

Total: 254.5 GiB in 31 folders. All checks pass: 30 folders, 241.9 GiB.

| Path | Size | Realpath | Root | Process | Owner |
| --- | ---: | --- | --- | --- | --- |
| `/build/cargo/bevy_brp_input-modifiers/target/package/verify-lint-copy` | 2.34 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-handler-45/target/package/verify-lint-copy` | 2.42 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-handler/target/package/verify-lint-copy` | 10.12 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-style/target/package/verify-lint-copy` | 2.01 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-tile-32g/target/package/verify-lint-copy` | 3.14 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-tile-34/target/package/verify-lint-copy` | 5.54 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-tile-66/target/package/verify-lint-copy` | 0.00 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-tile-68b/target/package/verify-lint-copy` | 5.41 GiB | same | ok | none | no owner record — REMOVED 11:24 EST |
| `/build/cargo/cargo-liner-tile-71/target/package/verify-lint-copy` | 3.91 GiB | same | ok | none | no owner record — REMOVED 11:25 EST |
| `/build/cargo/cargo-liner-tile-72/target/package/verify-lint-copy` | 6.64 GiB | same | ok | none | no owner record — REMOVED 11:25 EST |
| `/build/cargo/hana_catalyst-assembly/target/package/verify-lint-copy` | 9.66 GiB | same | ok | none | no owner record — REMOVED 11:25 EST |
| `/build/cargo/hana_catalyst-build-speed-p109/target/package/verify-lint-copy-2236957-45d0965a1328116672d32baef90d04f4` | 2.89 GiB | same | ok | none | owner pid 2236957 ended — REMOVED 11:25 EST |
| `/build/cargo/hana_catalyst-build-speed-tests/target/package/verify-lint-copy` | 14.86 GiB | same | ok | none | no owner record — REMOVED 11:25 EST |
| `/build/cargo/hana_catalyst-cables-11m/target/package/verify-lint-copy` | 7.14 GiB | same | ok | none | owner pid 663305 ended — REMOVED 11:25 EST |
| `/build/cargo/hana_catalyst-cables-11m/target/package/verify-lint-copy-663305-914181d5640a027f152a8eda46550839` | 3.47 GiB | same | ok | none | owner pid 663305 ended — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-cables-p11/target/package/verify-lint-copy` | 10.88 GiB | same | ok | none | no owner record — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-errors-saved/target/package/verify-lint-copy` | 6.28 GiB | same | ok | none | no owner record — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-errors/target/package/verify-lint-copy` | 12.66 GiB | same | ok | none | owner pid 3086315 RUNNING |
| `/build/cargo/hana_catalyst-fps/target/package/verify-lint-copy` | 13.36 GiB | same | ok | none | no owner record — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-inspectors-fold/target/package/verify-lint-copy` | 10.84 GiB | same | ok | none | owner pid 860216 ended — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-inspectors-fold3/target/package/verify-lint-copy` | 6.32 GiB | same | ok | none | no owner record — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-inspectors-p17/target/package/verify-lint-copy` | 7.17 GiB | same | ok | none | no owner record — REMOVED 11:26 EST |
| `/build/cargo/hana_catalyst-inspectors-p18/target/package/verify-lint-copy` | 8.25 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-research-ime/target/package/verify-lint-copy` | 0.00 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-research/target/package/verify-lint-copy` | 17.92 GiB | same | ok | none | owner pid 1086071 ended — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-spacetime-lfo/target/package/verify-lint-copy` | 3.96 GiB | same | ok | none | owner pid 3562951 ended — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-spacetime-lfo/target/package/verify-lint-copy-169222-bb00c7f4d64bf6e255c2b2bb10cfbad2` | 3.04 GiB | same | ok | none | owner pid 169222 ended — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-spacetime-praxis/target/package/verify-lint-copy` | 21.42 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-spacetime-spacetime-server/target/package/verify-lint-copy` | 22.18 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |
| `/build/cargo/hana_catalyst-startup/target/package/verify-lint-copy` | 16.01 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |
| `/build/cargo/widget-enhancements/target/package/verify-lint-copy` | 14.69 GiB | same | ok | none | no owner record — REMOVED 11:27 EST |

## Notes for bob

- **`.claude-busy` files.** Four folders hold an empty `.claude-busy` file from Nov 18 or 19 (`bevy_brp_input-modifiers`, `cargo-liner-tile-66`, `cargo-liner-tile-68b`, `hana_catalyst-research-ime`). The file is a lock target (`scripts/lib/build_folders.py:87`): a process marks a checkout busy by holding a shared `flock` on it while it runs. The file stays on disk after the lock ends; only a held lock means busy. A lock holder must keep the file open, so the process scan (check 3) finds it. The scan found no holder, so the file does not block a removal. It came into the copy with the copied `.git` folder.
- **No owner record.** 21 folders have no owner record (they are older than the claim code of 2026-11-21 08:57 EST). For these, check 3 rests on the process scan alone. The scan runs again immediately before each removal, one path at a time.
- **"proc scan clean (N unreadable)" in the record lines (bob, 11:31 EST).** N counts the `/proc` entries whose open files or memory maps the scan could not list. A count at 11:36 EST classified all of them by `/proc/<pid>/status`:
  - about 596 kernel threads (`Kthread: 1`). A kernel thread has no open files and no working folder in a user folder.
  - about 136 zombies (`State: Z`). A zombie has ended; the kernel closed all its files and maps.
  - about 83 live processes of another user or without dump permission: the hana CI runners (`hana-linux-1`, `hana-linux-2`), root daemons (`nix-daemon`, `systemd`, NetworkManager and others), system users (`messagebus`, `avahi` and others), and natepiano processes that turn off dumping (`systemd --user`, `sd-pam`, `kwin_wayland`, the polkit agent, `kscreenlocker_greet`, the 1Password helper, `upsmon`).
- **Why a folder in use cannot hide there.** Each lint-copy folder belongs to natepiano with mode 755, so no other user can write in it. Cargo cannot use a target folder without a write: it takes `.cargo-lock` there first. So a CI runner or a root daemon cannot build in it. A lint run is `verify.sh`, `cargo`, `rustc` and `clippy-driver` started by natepiano. These are ordinary dumpable processes, so the scan reads them. Every unreadable natepiano process is a desktop or session service that does not build. No unreadable process ran in a separate PID namespace (`NSpid` has one value).
- **What remains.** A root process or another user could still read a file in the folder. A removal then ends that read, but it does no damage to a build. Seven of the 30 rows also had an ended owner run.

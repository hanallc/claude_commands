# Deletion list 2: old build output on /build (item 152)

Read only. Built 2026-11-21 by resources for bob and nate. Nothing was removed; the removal hold stands until nate approves through bob.

Selection: a cargo output folder `/build/cargo/<worktree>/<debug|release|crates|tmp>` with no file changed in the last 3 days. Excluded: slot pools and CI runners (`*slot*`, `*-ci*`), each worktree's `target/` folder (it holds the lint copies of list 1), and folders under 0.1 GiB.

Checks for each path: 1. realpath equals the literal path. 2. Root: under `/build/cargo/<worktree>/`, not a slot pool, a CI runner or a lint copy. 3. Process: no live process has its cwd, root, exe or an open file under the path (`/proc` scan at the time of the list); cargo output has no owner record, so check 3 rests on this scan, which runs again immediately before each removal. 4. Content: cargo build output only; a later build makes it again.

Total: 231.7 GiB in 13 folders. This is short of the 300 GiB goal: no other folder outside the slot pools is idle for 3 days. The slot pool `hana-slot1` (168.3 GiB, about 10282 stale `hana-*` artifacts) is in use and excluded.

| Path | Size | Newest file | Realpath | Root | Process | Worktree on disk |
| --- | ---: | --- | --- | --- | --- | --- |
| `/build/cargo/hana_catalyst-fps/debug` | 83.7 GiB | 2026-11-17 | same | ok | none | yes |
| `/build/cargo/hana_catalyst-inspectors-p17/debug` | 60.5 GiB | 2026-11-18 | same | ok | none | yes |
| `/build/cargo/hana_catalyst-inspectors-p18/debug` | 21.9 GiB | 2026-11-18 | same | ok | none | yes |
| `/build/cargo/hana_catalyst/debug` | 18.8 GiB | 2026-11-18 | same | ok | none | yes |
| `/build/cargo/bevy_brp_input-modifiers/debug` | 17.2 GiB | 2026-11-16 | same | ok | none | yes |
| `/build/cargo/cargo-liner-style/debug` | 8.9 GiB | 2026-11-16 | same | ok | none | yes |
| `/build/cargo/hana_catalyst-assembly/release` | 8.2 GiB | 2026-11-17 | same | ok | none | yes |
| `/build/cargo/cargo-liner-tile-71/debug` | 6.1 GiB | 2026-11-18 | same | ok | none | yes |
| `/build/cargo/cargo-liner-tile-61/debug` | 2.7 GiB | 2026-11-18 | same | ok | none | yes |
| `/build/cargo/bevy_brp_input-modifiers/release` | 2.1 GiB | 2026-11-16 | same | ok | none | yes |
| `/build/cargo/hana_catalyst-fps/crates` | 1.2 GiB | 2026-11-17 | same | ok | none | yes |
| `/build/cargo/claude-natedev-trunk/debug` | 0.3 GiB | 2026-11-16 | same | ok | none | no |
| `/build/cargo/hana_catalyst-spacetime-spacetime-server/release` | 0.1 GiB | 2026-11-17 | same | ok | none | yes |

## Added after the hana CI cache move

Added 2026-11-21 14:06 EST. The nixos change `build-hana-ci-move` (d981e30) moves the hana CI cache root from `/build/hana-ci` to `/build/hana/ci`. After nate's rebuild, no service uses the old root. The size is from the top-entry count of the cleanup design. Before any removal, check again that no runner service names `/build/hana-ci` and that the process scan is clean.

| Path | Size | Newest file | Realpath | Root | Process | Worktree on disk |
| --- | ---: | --- | --- | --- | --- | --- |
| `/build/hana-ci` | 194.6 GiB | in use until the rebuild | same | CI cache root, retired by d981e30 | runners until the rebuild | n/a |

Update: under option 1 (accepted 2026-11-21), nate moves `/build/hana-ci` to `/build/hana/ci` with `sudo mv` before the rebuild. The folder is moved, not removed, so it leaves this list. The row above stays only as a record.

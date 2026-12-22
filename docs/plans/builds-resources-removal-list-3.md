# Removal list 3: leftover test folders at the /build root

Read only. Built 2026-11-23 at 12:35 PST by resources for bob and nate. Nothing was removed.

Hold: remove nothing on this list until natest says its fix for these writers is on main (builds, 12:32 PST). After that, each removal needs nate's word through bob and follows `docs/as-built/removal-by-hand.md`. Run the four checks again just before each removal.

Writers: hand-made direct test runners. `p-hlvomrad/run.sh` sets `TMPDIR` to its own folder and runs single test functions through `p-f0k3fxl8/individual.py`. The others hold `baseline-`, `after-` and `branch-` logs of single test runs. Each folder has a build-folder lease with purpose `p-`. They were made 2026-11-22 from 07:23 to 09:15 PST. verify owns the `p-*` runners and said "not needed" on 2026-11-23 at 12:35 PST (through builds). Removal still needs nate's word through bob. `/build/test-runs` has no owner answer yet; it is empty, and verify is the likely owner (same time window), not proved. It is made by `testing_folders.test_run_folder` when a run inherits `TMPDIR=/build`.

Checks for each path:
1. Realpath: `realpath` equals the literal path.
2. Root: the path is a direct child of `/build` and is not part of the build folder model (`/build/<repo>/...`, `/build/sccache`, `/build/session`).
3. Process: no live process has its cwd, root, exe, an open file or a mapped file under the path (`/proc` scan), and the lease owner pid has ended.
4. Content: test logs, test runner scripts and empty folders only. No source and no Git data.

| Path | Size | Newest file (PST) | Realpath | Process | Lease owner pid |
| --- | ---: | --- | --- | --- | --- |
| `/build/p-_5sb323i` | 0 B | 2026-11-22 08:28 | same | none | 412981, ended |
| `/build/p-9om5yz3a` | 1.2 MB | 2026-11-22 08:38 | same | none | 286793, ended |
| `/build/p-f0k3fxl8` | 9 KB | 2026-11-22 07:25 | same | none | 1218638, ended |
| `/build/p-hlvomrad` | 7 KB | 2026-11-22 09:17 | same | none | 1151945, ended |
| `/build/p-nbppoc1y` | 16 KB | 2026-11-22 08:47 | same | none | 1580099, ended |
| `/build/p-n_s_43bh` | 3 KB | 2026-11-22 07:36 | same | none | 2848690, ended |
| `/build/p-z1w_2_l_` | 34 KB | 2026-11-22 08:21 | same | none | 2663794, ended |
| `/build/test-runs` | 0 B | 2026-11-22 08:51 | same | none | no lease |

Each `p-*` folder also has a `<name>.lease.json` and a `<name>.lock` file beside it. They go with their folder.

Total: about 1.3 MB in 8 folders.

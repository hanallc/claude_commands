# Build cost: scoped test builds, scratch rows and the disk table

## What it is

`verify.sh test [<pkg>[,<pkg>...]]` builds and runs the selected test programs.
Without a package, it selects every workspace member.
A single name selects one package. A comma list selects several packages for one nextest run.
The nextest `Summary` line gives the total for all selected packages.
The daily build report (`buildlog report [day]`) shows four costs:

1. The Rebuilds section groups compile time by crate count and compares nextest compile time with test time.
2. A temporary table compares daily test build time with fixed baselines.
3. The `scratch (temp folders)` row groups builds in temporary folders across callers.
4. The Disk table shows space for fixed folders and the current Hana CI runners. It also shows disk capacity.

The buildlog tests write to a temporary log and do not scan real disks.
They do not add records to the real build log.

## How it works

### Key files

| File | Role |
| --- | --- |
| `scripts/direct/verify.sh` | `take_test_targets` reads the saved metadata answer into `TEST_SELECTION`; the `test` arm uses that selection. |
| `scripts/direct/verify_metadata.py` | Answers `test-targets` from the call's saved Cargo metadata. |
| `scripts/buildlog/report.py` | `report()` assembles the day. `rebuilds_section` uses the rebuild-bin constants, `RebuildClasses`, `PACKAGE_PATTERN`, `KnownCrateStep`, `RebuildTiming`, `PackageRebuilds`, `known_crate_steps`, `rebuild_timings`, `rebuild_rows`, `whole_percent`, `nextest_rebuild_lines`, `rebuild_package` and `package_rebuild_rows`. `moments_section` uses `RebuildClasses` for its p50 groups. `SCRATCH`, `GROUP_AS_SCRATCH`, `SCRATCH_LABEL`, `kind_section` and `summary` give the scratch rows. `test_builds_section` and `disk_section` show test builds and disk use. |
| `scripts/buildlog/disk.py` | Disk folders (`scanned_folders`), disk measurement (`measure`), the disk floor (`read_floor`), and the snapshot file. Disk floor alerts use the snapshot's directory sizes outside the build caches. |
| `scripts/buildlog/filesystem.py` | `FilesystemUsage` and `filesystem_usage(path)`, shared by `disk.py` and the 60 s sample. |
| `scripts/buildlog/index.py` | `build_keys(argv) -> CargoBuildKey \| NonCargoBuild` and the step build-key columns (Rebuilds section). |
| `scripts/buildlog/cli.py` | `buildlog disk`, listed in the usage docstring. |
| `scripts/buildlog/store.py` | `root()` (`BUILDLOG_DIR` moves it), `DISK_NAME`, `host_name()`, `utc_iso()`. |
| `scripts/lint/sweep.py` | `directory_blocks(directory, seen=None)`, `floor_bytes`, shared with the lint sweep. |
| `scripts/buildlog/test_index.py` | `use_test_log`, `point_root_at`, `LogIsolationTests`, and the record builders other tests import. |
| `scripts/buildlog/test_report.py`, `test_disk.py`, `scripts/lint/test_sweep.py` | Report sections; the walk on fake trees; a hard link across two `directory_blocks` calls sharing `seen`. |
| `commands/unit/direct.md` | The workers' command table; its `--filter` row reads `--filter <name> [--filter <name> …]`. |
| `pyrightconfig.json` | The buildlog environment uses the repository root in `extraPaths`. |
| `/etc/nixos`, `nate.jobs.buildlog-disk` | The 10-minute timer that runs `buildlog disk` on natedev. Not in this repo. |

### Report layout

`report(connection, day)` emits, in order. Every step-based number counts natedev's steps only (`host = 'natedev'`, `mac_outcome.natedev_step_predicate`); the Mac's steps appear only in `### Mac`.

1. `## Builds, <Weekday YYYY-MM-DD>`
2. `### Waiting` (build-folder turns behind another worker and behind its own call, memory admission, CI queue; see `docs/as-built/build-memory-admission.md`)
3. `### Rebuilds`, always present: compile and other time by rebuild bin (none, edited crate, cascade, first build here, cold), nextest's compile against test time, and edited-crate nextest rebuilds by package (Rebuilds section below)
4. `### <kind>` for each kind seen that day (`KIND_ORDER` first), one row per caller by run count, the scratch row among them
5. `### Memory pressure`, always present: memory waits, the sccache, unsliced-step and memory-kill lines, the stall table and the sample line (`docs/as-built/buildlog-memory-stalls.md`, `docs/as-built/build-memory-admission.md`)
   - `### CPU and disk pressure` shows machine CPU pressure, IO pressure in `builds.slice` and CPU idle time for each sampled host.
     It counts iowait as idle time. Without valid pairs, it shows `CPU and IO samples: none.`
     See `docs/as-built/buildlog-memory-stalls.md`.
6. `### Agent calls (verify.sh)`
7. `### Test builds (temporary)`, only on a day with a measured `verify.sh test` call
   - `### Power profile`, once any natedev sample carries a profile: the current profile, then like-with-like step timings before and after each profile change in the last 7 days (`docs/as-built/build-targets.md`, "What the reports read")
   - `Tests by target`, on a day with test calls, then `### Mac`: the Mac's steps by caller and kind, or `No steps recorded on the Mac.` (`docs/as-built/mac-test-offload.md`, "Build log and report")
8. `### cargo-port calls (port-lint)`
9. `### CI`
10. `### Tests per edit` (`docs/as-built/buildlog-tests-per-edit-rust-release.md`)
11. `### Disk: <host>`, only when a snapshot exists
12. `### Summary: successes`, `failures`, `all`, or `### Summary` / `No build steps recorded.` on a day with no steps
13. The calls, port-lint and CI totals lines and the Rust release line, then the Mac-sync and peak-memory notes

Every average carries a `p95` beside it, by nearest rank (`nearest_rank(values, percent)`, sorted index `(percent*n+99)//100-1`): each kind table (`COMMON_HEAD` is `Runs, Failed, Avg, p95, Range`; each `AverageColumn` adds `<title> p95`), the summaries (`Kind, Runs, [Failed], Total, Avg, p95, Peak memory`) and the CI table (`Workflow, Runs, Failed, Cancelled, Avg, p95, Range`).

### Rebuilds section

`report()` calls `rebuilds_section(connection, day, classes)` immediately after `waiting_lines(waits)`. The function emits `### Rebuilds`.

**Steps and times.** `known_crate_steps` reads the day's (`ON_DAY`) `steps` rows with `step <> 'sweep'` and a known `crates_compiled` into `KnownCrateStep` rows. Compile is cargo's own `finished_s` (its "Finished … in" time; NULL counts as 0 and leaves the step's compile time unknown). Other is duration minus compile, floored at 0 per step. `RebuildTiming` sums both for a group of steps (`rebuild_timings` builds one per bin). Shares are whole percent through `whole_percent`, `0%` when the total is 0.

**Bins.** `RebuildClasses.label(crates_compiled, warm)` is the one definition of rebuild bins. `known_crate_steps` and `profile_step_durations` get `warm` from `warm_step_clause()` in SQL. That clause is the one warm rule. The clause checks all indexed steps with an earlier `started_at_us` and a known `finished_s`. These steps must share the host, `target_folder`, and `build_base`. Together they must cover every item in `build_items` for the current step. A step with a null key is never warm. `--bins`, `--tests`, `--examples` and `--benches` cover their named members. `--all-targets` covers every item except `--doc`. It also covers `[]`. In other cases, only `[]` covers `[]`.

| Crates compiled at the shipped value of 3 | Label source | Label |
| --- | --- | --- |
| 0 | `NO_REBUILD_LABEL` | `none` |
| 1–3, warm | `RebuildClasses.edited_label` | `edited crate (1–3 crates)` |
| 4–49, warm | `RebuildClasses.cascade_label` | `cascade (4–49 crates)` |
| 1–49, not warm | `FIRST_BUILD_LABEL` | `first build here (1–49 crates)` |
| 50+ | `COLD_BUILD_LABEL` | `cold (50+ crates)` |

`RebuildClasses` reads `report.max_edited_crates` from `config/buildlog.conf` at first use. All sections of a report share the same instance. The config accepts whole values from 1 through 48. The edited-crate range starts at 1. The cascade range starts one crate above the configured maximum and ends at 49. `RebuildClasses.labels()` returns the five labels in table order.

**Recorded build identity.** Step rows keep `compiled_crate_names` in counted log order, including repeats, with the same length as `crates_compiled`; both are null when compilation was not measured. `target_dir` is the absolute, resolved `CARGO_TARGET_DIR` path, or `"unset"` (`record.TARGET_DIR_UNSET`). `repo_identity` is the repository key from `repository.repository_key` (the origin remote through `repository.remote_identity`, the one key rule admission also uses; else `git-root:<first root commit>`), or `"unknown"` (`store.UNKNOWN_IDENTITY`). The index stores those fields and derives `target_folder` (an absolute `target_dir`, else `worktree`, else `cwd`), `build_base` (cargo command, profile, target set, package scope and features), `build_items` (sorted target selectors; `[]` is the default selection), and `started_at_us` (UTC epoch microseconds). Non-cargo steps have null `build_base` and `build_items`. The index `steps_build_history (host, target_folder, build_base, started_at_us)` serves the warm rule.

`index.build_keys(argv)` is the one argv key function. `base` is sorted JSON of the command (`nextest run` reads as `test`), profile, the sorted `--target` set, workspace, packages, excludes, features (split on commas and spaces), `all_features` and `no_default_features`. `items` is the sorted target-selector list. Run options (`-E`, `--test-threads`, `--target-dir`, …) and words after `--` are dropped. `compiled_crate_names` comes from `parse.log_facts`. `record.py` writes `target_dir` and `repo_identity` on every step row, never null; resources's sweep (`scripts/lint/sweep.py`) reads them, so the wire values `"unset"` and `"unknown"` are its contract.

Missing matching history puts a step that compiled 1–49 crates in `first build here`. Older rows without `target_dir` and `repo_identity` index them as `"unknown"`; their build keys still come from recorded argv and their folder falls back to `worktree` or `cwd`, so a `CARGO_TARGET_DIR` folder reads `first build here` until it builds once with the current recorder. A symlinked `target/` or `.cargo/config` `target-dir` is not discovered when `CARGO_TARGET_DIR` is unset, so the folder also falls back to the worktree. These gaps can miss shared output history. A `--target-dir` argument also reads as the worktree, so a step that builds into another folder shares the worktree's history and can read warm. A sweep that deletes output leaves no build-log row, so it is invisible to the warm rule and can leave a step classified as warm after its output was removed.

**Layout**, top to bottom:

- `nextest: <compile> compiling, <other> running tests (<n>% compiling).` (`nextest_rebuild_lines`), summed over the day's nextest steps, then a blank line. With no nextest step both are left out.
- `rebuild_rows` prints the columns `Rebuild | Steps | Compile | Other | Total | Share of compile | Share of time`. It shows all five bins in the order from `RebuildClasses.labels()`. An empty bin shows `0` steps and `—` in the remaining data cells. Share of compile is the bin's compile over all bins' compile. Share of time is the bin's total over all bins' total. Directly below the table: `Source: steps with a known crate count; compile is cargo's own "Finished … in" time, other is the rest of the step. Edited-crate and cascade rows count only steps whose folder had built the same target with the same features before.`
- Only when warm edited-crate nextest steps exist: the title `Edited-crate rebuilds by package (nextest):`, a blank line, the table `Package | Steps | p50 | p95 | Compile` (`package_rebuild_rows`), and directly beneath it `Source: warm nextest steps that compiled 1–3 crates (the edited-crate row), by the first package(…) in the test filter; p50 and p95 are of compile time.` The package table counts only warm steps. The rows are the top 5 packages by compile, ties by name. A step's package is the first `PACKAGE_PATTERN` (`package\(([^)&|\s]+)\)`) match in its argv (`rebuild_package`), else `(unknown)`. p50 and p95 come from `nearest_rank()` over the package's steps with a known compile time (`PackageRebuilds`), `—` when there are none; Compile is the package's total.

### Test target selection

Verify reads `cargo metadata --no-deps` once. It asks `verify_metadata.py` for the test targets of each named package.
The helper expands the default features and the features with a matching package prefix.
It selects the library, each binary and each test or benchmark that permits tests.
It excludes examples. The example scan rejects examples that contain tests or set `test = true`.
If a target needs a disabled feature or shares its kind and name with another member's target, the helper selects `--bins --tests`.
It also selects `--lib` if the package has a library. An empty selection uses `--bins --tests`.

Verify combines the target flags and removes duplicates. It runs `cargo nextest run --no-fail-fast --workspace <selection>` with the feature flags.
One package uses `-E 'package(a)'`. The list `a,b` uses `-E '(package(=a) | package(=b))'`.
One `--filter` adds `& test(x)`. Several add `& (test(x) | test(y))`.
Without a package, the name filters apply across the workspace.
`test [<pkg>] --test <integration_test>` selects one integration target. It accepts at most one package.

### Call package names

`scripts/buildlog/record.py` reads the package from the parsed verify command.
It records `workspace` when no package is given, including `check --features foo`.
`final <package>` records the named package and saves no gate pass.
`WorkspacePackages` and `NamedPackage` in `step_record.py` separate package selection from display words.
The Cargo and cache selectors do not use the display word `workspace`.
The index, report, Mac outcome reader, and step estimator read the recorded package.

### Test builds table

`test_builds_section(connection, day)` reads `calls` rows with `tool = 'verify.sh'`, `verb = 'test'` and a non-null `build_s`. A call is `--filter` when `--filter` is a whole word of its `command`, otherwise whole-package. The section is a source line, a `Period | Scope | Build/day | p75 build/call` table holding three fixed baseline rows and then one row per scope seen that day (total build time and nearest-rank p75, `nearest_rank(values, 75)`, both through `seconds()`), and the line `Temporary: kept until the user calls the result settled.`

### Scratch rows

`SCRATCH` is a SQL predicate on `cwd`: `/tmp/%`, `/var/folders/%`, `/private/var/folders/%`. `GROUP_AS_SCRATCH` is `SCRATCH` for every caller except `brp-launch`: a BRP launch from a temp folder stays under its own caller, `example launches (brp)`. `kind_section` selects `GROUP_AS_SCRATCH` as `is_scratch` and nulls host and caller on those rows, so `GROUP BY is_scratch, caller_host, grouped_caller` folds every other temp-folder step of a kind into one row labelled `SCRATCH_LABEL`, across hosts and callers. `kinds` and `summary` apply no scratch filter, so kind discovery and all three summaries, totals and peak memory included, count scratch steps. The host count in `report()` leaves out the rows `GROUP_AS_SCRATCH` folds: it decides whether caller labels carry a `(host)` suffix, and the scratch row names no host. The memory-pressure stall table labels by `SCRATCH` itself.

### Disk table

The walk is too slow for report time, so a job measures and the report reads.

**Measuring.** `buildlog disk` runs `disk.write_snapshot(disk.snapshot())`, then the floor check `sweep.check_floor()`, and prints nothing on success. A floor check error prints `buildlog disk: floor check: <error>` and exits 1. `snapshot()` reads the floor first. Without a newer walk request, `snapshot()` walks when no full previous snapshot exists. Otherwise, it walks when the last walk is at least `disk_walk_minutes` old and the hour is `disk_walk_hour` in the user's zone. Other runs refresh free and used space only and set `capacity_measured_at`. Folder freshness uses `measured_at`; a capacity refresh does not refresh folder sizes. A large unnamed fall requests one walk through `disk-walk-request.json`. A request newer than the last walk permits a walk outside the configured hour. The request needs recent floor records with the same held roots and filesystem. The floor sweep deletes the request after it sends the folder growth follow-up. `write_snapshot` writes `<store.root()>/disk.json.tmp` and renames it over `disk.json` (`store.DISK_NAME`). A malformed floor raises `InvalidFloor` before any walk. The command prints `buildlog disk: <key> in <config> must be a non-negative number of GiB` to stderr. It exits 1 and keeps the previous `disk.json`.

Before a full walk, `snapshot()` sets CPU nice to 19. On Linux it also requests the idle I/O class. It continues if the request fails.

`FOLDERS` holds the fixed rows for `~/rust`, `~/.local/state`, and `/tmp`.
`scanned_folders()` adds the numbered Hana CI folders and the scratch folder if it is separate.
The drive walk uses the fixed label `CI runner <N>` for each of those CI folders.
It lists each CI folder once, under its unit.

`drive_rows()` measures each top-level directory under `build_folders.build_root()`.
A repository has a `main` or `ci` directory, or a unit with a directory and its `.lock` or `.lease.json` file.
The walk lists each repository's units and each unit's immediate folders. It lists `main` as a leaf.
Folders such as `sccache` and `test-runs` each get one row.
Each parent adds its child totals to the size of its loose entries. A child row names its parent in `within`.

When the build root is a separate mount, `<root> other` shows used space minus the top-level drive totals, with a minimum of zero.
On Linux the drive walk excludes nested mounts listed in `/proc/self/mountinfo`.
An existing Cargo output gets a separate row if its resolved path is outside the build root and the fixed folders.
The row uses the saved path as its label.
`SCCACHE_DIR` can add a row for a cache outside the build root. The drive walk covers caches inside the root.

```python
class DiskRow(TypedDict):
    label: str
    bytes: int
    within: NotRequired[str]

class MeasuredDiskSnapshot(TypedDict):
    measured_at: str     # store.utc_iso, stamped after the walk
    host: str            # store.host_name(), the short name
    rows: list[DiskRow]  # Measurement order
    used: int
    free: int
    floor: int | None    # bytes; None when lint.conf sets none
    previous_measured_at: str | None
    outside_build_caches: list[OutsideBuildCacheDirectory]
    outside_build_cache_totals: list[OutsideBuildCacheTotal]

def measure(folders: list[tuple[str, str]], usage: Callable[[], FilesystemUsage], floor: int | None,
            previous: PreviousOutsideMeasurement = NO_EARLIER_OUTSIDE_MEASUREMENT) -> MeasuredDiskSnapshot
```

`read_snapshot` returns a `DiskSnapshot` and can read older snapshots that lack the last three fields above.
The disk floor alerts in `scripts/lint/sweep.py` use these three fields.
They track growth since `previous_measured_at` for directories one or two levels below a measured folder.
The snapshot includes these directories when they hold at least 1 GiB outside Cargo target directories.

The walk uses one inode set for the drive and external rows. It excludes child folders when measuring the parent's loose entries.
Each file or symbolic link contributes its allocated blocks (`st_blocks * 512`).
The first folder measured for an inode gets its size. The walk skips entries it cannot read and does not follow symbolic links.
The outside-cache report measures growth from the fixed folders, Cargo mappings, and `SCCACHE_DIR` with its own inode set.
The snapshot stamps `measured_at` after the walk and the root filesystem usage reading.

`filesystem.filesystem_usage(path)` is a frozen `FilesystemUsage(used, free, total, device, device_name)` from `os.statvfs` and `os.stat`: used is `(f_blocks - f_bfree) * f_frsize`, free is `f_bavail * f_frsize`, the numbers `df -B1 /` prints as Used and Avail; total is `f_blocks * f_frsize`, and the device is the path's `st_dev` as `major:minor` with its block name. `disk.py` and `sample.py` both import it from `filesystem.py`, which imports neither `sweep` nor `record`.

`read_floor() -> int | None` reads lint.conf (`conf.path("lint")`, so `CONF_DIR` selects a test folder) through `scripts/lib/conf.py`, and takes `sweep_free_floor_gib.<host>`, else `sweep_free_floor_gib`, through `sweep.floor_bytes`, with the host from `socket.gethostname()` as the sweep reads it.

**Rendering.** `disk_section()` takes no connection and no day. `disk.read_snapshot()` returns the parsed `disk.json`, or None when it is missing or not JSON; None leaves the section out (the Mac, or before the job's first run). Otherwise:

```
### Disk: natedev

| Where | Size |
|---|--:|
| /build/hana | … GiB |
| /build/hana/ci | … GiB |
| CI runner 1 | … GiB |
| CI runner 2 | … GiB |
| ~/rust | … GiB |
| /tmp | … GiB |
| other | … GiB |
| free (floor 500.0 GiB) | … GiB |

Measured by the buildlog disk job at 12:14 EDT: allocated blocks, each hard-linked file once.
```

After a capacity refresh, the report shows both times:

```text
Folder sizes measured by the buildlog disk job at 03:14 EDT; free and used space at 12:14 EDT: allocated blocks, each hard-linked file once.
```

The report keeps walk order, with each parent before its children.
If the snapshot has no filesystem capacity rows, `other` is used space minus the rows without `within`, with a minimum of zero.
The free label is `free` alone when the floor is None. `sync_time` adds the date for a measurement from a previous day.

### Test log isolation

`test_index.py` creates one `TemporaryDirectory` per process and calls `use_test_log()` at import, setting `BUILDLOG_DIR` to `<tmp>/buildlog`; `store.root()` reads that variable. Every test module imports `test_index`, so the variable is set before any test runs; modules that import `use_test_log` by name also call it. `point_root_at(test, root)` points one test at its own folder and restores the previous value through `addCleanup`. `LogIsolationTests.test_each_module_uses_a_temporary_log` imports each `test_*.py` alone in a subprocess with `BUILDLOG_DIR` removed, and fails, naming the module, when `store.root()` is `~/.local/state/buildlog`.

## Invariants

- Disk tests use a temporary build root for CI discovery. They pass temporary trees to `measure` and replace the fixed folders for tests of `snapshot()`.
- A new `test_*.py` imports `test_index` or calls `use_test_log()`; `LogIsolationTests` fails until it does.
- `store.py` carries no test-only default location.
- `verify.sh test` builds under `--workspace`, never `-p <pkg>`. The selection decides what builds; `-E 'package(<pkg>)'` and the `--filter` union decide what runs.
- The package's integration tests stay in its test build.
- A temp-folder step is counted, never dropped: one scratch row per kind, and in every summary.
- The report never walks the disk; it reads `disk.json` only. `buildlog disk` is its one writer and replaces it by rename, so a reader sees a whole snapshot, old or new.
- The measurement counts each inode once across all Disk rows. When the report shows `other`, it subtracts the rows from used space and applies a minimum of zero.
- `disk.json` stays at the log root beside `sync.json`. `buildlog sync` pushes only this host's folder and natedev's `ci/`, and pulls only the `record.SYNC_HOSTS` folders, so the snapshot never reaches the Mac, and the Mac's report has no Disk section.
- `report.py` keeps one style: `table()`, `seconds()`, `count()`, `gib()`. Times carry their zone, and their date when not today.
- Nothing sits directly under a report table but its one `Source:` line, which carries any explanation of the table: the Waiting, both Rebuilds, the Power profile and both Tests per edit tables have that line, and so does any new table; every other table ends at the next blank line (Memory pressure and Test builds put their `Source:` line under the heading, above the table).
- `report.warm_step_clause()` is the one warm rule. Order step rows by `started_at_us`, never by the `started_at` text: the log mixes `.mmmZ`, `.ffffff+00:00` and `+00:00` endings.
- `RebuildClasses.label()` is the one definition of rebuild bins. The rebuild table, the package table and the moments p50 groups use it. The labels come from the edges, and code compares against the named labels, never a tuple index.
- The test-builds table stays until the user calls the result settled.

## Calibration / gotchas

- Measured 2026-10-04: hana runs the same 2,251 tests with 78 → 4 test programs built. hana_catalyst runs the same 418 tests with 78 → 33 (33 derived from the broad listing; a direct listing was killed by earlyoom). obsidian_knife has no lib, so the selection leaves `--lib` out (`--lib --bins --tests` fails there with "no library targets found"); it runs 135 tests from 1 program.
- `--lib` cannot be narrowed to one member under `--workspace`, so a package with a lib still builds every member's lib tests.
- Baselines: 2026-10-01/02 whole-package 5.2 h/day, p75 137 s; 2026-10-04 from 00:07 EDT whole-package 5.0 h, p75 103 s, and `--filter` 14.4 h, p75 71 s. They come from earlier measurement, and whether those p75s used the nearest-rank convention is unverified.
- A command with `--filter` inside a word (`test demo--filter`) counts as whole-package.
- Hana Rust builds are killed by earlyoom under memory pressure (two SIGTERMs on 2026-10-04).
- Temp-folder rows in the real log (read 2026-10-04) come from agent scratch clones and worker session folders, none from buildlog's own tests.
- The leak check runs one short subprocess per test module.
- The disk walk takes 13 s warm and 67 s cold.
- The warm clause takes about 8 s over all steps with no host or kind filter; filter first.
- The timer (`nate.jobs.buildlog-disk`, every 600 s) lives in `/etc/nixos` and runs the live `~/.claude` copy, so a change to `disk.py` reaches it only from `~/.claude` main, and a snapshot can be ten minutes old.
- The Disk table is the latest snapshot whatever day the report covers; `sync_time` dates it against now, not against the report's day.
- Rows and used are read at different moments, so churn during the walk moves `other`; that is why it clamps at zero.
- A directory the walk cannot read (each runner's `rustup/tmp`) is skipped and its blocks fall into `other`. The runner folders read because `natepiano` is in groups `hana-linux-1` and `hana-linux-2`; without that membership a runner row drops to zero and its bytes move to `other`.
- All rows sit on the one ext4 filesystem `/`; `/tmp` is not a separate mount. `other` means something only while that holds: a row on another filesystem (a tmpfs `/tmp`) would subtract bytes that `used` never counted.
- Rows, `other` and free add up to less than the disk: ext4's reserved blocks are in neither used (`f_blocks - f_bfree`) nor free (`f_bavail`), about 93 GiB on natedev (`stat -f /`, 2026-10-04).
- `read_snapshot` casts the JSON to `DiskSnapshot` without checking its shape. A change to the snapshot's keys must still render the old `disk.json`, or the report raises `KeyError` until the job's next write.
- The heading's host is `store.host_name()` (short); the floor key's host is `socket.gethostname()` (full), as the sweep reads it.
- Run this block from the worktree root to check a disk change without replacing the live snapshot.
  Compare used and free space in the report with the `df` output.

  ```sh
  (
    set -e
    BUILDLOG_DIR=$(mktemp -d)
    trap 'rm -rf "$BUILDLOG_DIR"' EXIT
    export BUILDLOG_DIR
    scripts/lib/py scripts/buildlog/cli.py disk
    scripts/lib/py scripts/buildlog/cli.py report
    df -B1 /
  )
  ```
- In a worktree, `./scripts/buildlog/buildlog` execs the live `~/.claude` CLI; render the worktree's report with `scripts/lib/py scripts/buildlog/cli.py report <day>`.
- Run the Buildlog suite through the queue from the repository root.

  ```sh
  (
    set --
    for file in scripts/buildlog/test_*.py; do
      set -- "$@" --module "${file#scripts/}"
    done
    ~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run \
      --repo "$PWD" --commit HEAD --apply-uncommitted "$PWD" -- \
      scripts/lib/py scripts/production/gate.py --tests-only "$@"
  )
  ```
- `disk.py` imports `scripts.lint.sweep` by package name and changes no `sys.path`.
- `basedpyright scripts/buildlog` exits 0 when clean. Its summary reads `0 errors, 0 warnings, 0 notes`.

## Why

- **Only the package's targets.** `--bins --tests` linked every member's test executables to run one package's tests, and the filter then skipped all of theirs.
- **`--workspace`, not `-p`.** Cargo resolves features per invocation. `-p <pkg>` gives each member its own feature set and its own compile of bevy and the rest of the tree, nine to eleven copies of bevy_render evicting one another under the sweep budget. One workspace resolution reuses one compiled copy, which is also why `--lib` stays workspace-wide.
- **The broad fallback.** A target named explicitly whose required features are off errors where `--tests` would skip it, and a name shared with another member selects both; `--bins --tests` is correct in both cases.
- **Integration tests stay in.** Lint compiles them under clippy; leaving them out of `test` would let a change lint an integration test and pass its gate without ever running it.
- **A temporary table.** It shows whether the narrowed build lowers daily test-build time against the baselines; the user removes it once that is settled.
- **Rebuilds by crate count.** A step's crate count tells a cold build from a cascade from an edited-crate rebuild, so the bins show which kind of rebuild the day's compile time went to, and nextest's split shows how much of a test step is compiling rather than testing. The cold row carries the cold-build count, time and shares, so no separate cold-build line sits under the table (ruled out).
- **Scratch builds count.** Builds under temp folders are agent work (scratch clones, worker session folders), not throwaway crates or buildlog's own test runs, so leaving them out understates what builds cost the machine. With tests held to a temporary log, nothing under a temp folder comes from the suite.
- **Isolation in `test_index`, not `store.py`.** Every module already imports `test_index`, so one call at import covers the suite and production code carries no test logic. The subprocess check imports each module alone, so a module that only worked because another had set `BUILDLOG_DIR` first still fails.
- **A snapshot job, not a report-time walk.** A walk costs 13–67 s; a report should cost a file read.
- **Allocated blocks, each inode once, across rows.** Cargo hard-links artifacts within a target directory, and a `git clone --local` under `/tmp` hard-links its objects to the repo in `~/rust`. Counting apparent sizes, or each row on its own, counts those blocks twice, and the rows could exceed used. One `seen` across all rows makes rows plus `other` equal used.
- **Usage read once, after the walk.** It puts used as close to the rows in time as the walk allows, and `measured_at` marks when the numbers were complete.
- **Floor read before the walk.** A malformed lint.conf fails in milliseconds instead of after a minute's walk, and the last good snapshot stays.
- **Reuse the sweep's walk and config reader.** One block counter and one lint.conf parser; the floor shown is the one the sweep enforces, against free measured the same way (`f_bavail`).
- **CI runner rows.** The build folder model supplies these rows so the report follows changes to the runner folders.
- **natedev only.** The user scoped the Disk table to natedev; the Mac is not measured.


## Synchronous verify helpers

`verify.sh` shares one Python process across synchronous helper calls.
See [Synchronous verify helpers](build-targets.md#synchronous-verify-helpers) for the protocol, process exceptions, recovery, and trace format.

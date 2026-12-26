# Build log: memory stalls

## What it is

The build log records how long each build step waits for memory. The sampler records machine and slice counters and the power profile once a minute. The daily `buildlog report` shows machine memory and CPU pressure, build IO pressure and CPU idle time. Memory stall time measures how long tasks wait for memory. The peak memory of a step includes page cache and cannot show competition between steps.

## How it works

### Files

| File | Role |
| --- | --- |
| `scripts/lint/invoke.sh` | `BUILDLOG_SCOPE_SH`, the shell run inside each step's systemd scope. It writes the scope cgroup's `memory.peak` and `memory.pressure` to the scope file. |
| `scripts/buildlog/cgroup_capture.py` | `read_cgroup()` is the one typed reader of scope and slice files; `read_slices()` keeps builds and CI separate. PSI parsing is shared here and reexported by `sample.py`. |
| `scripts/buildlog/record.py` | `scope_resources()` parses raw CPU and IO sidecars saved by the scope shell; `peak_and_stall()` parses the scope file into a `StepScopeMemory`. `step()` writes `peak_mem_bytes`, `mem_stall_some_s` and `mem_stall_full_s` into the step record. It also owns the pending launch and step records, the test-phase sidecar read and `SYNC_HOSTS` (below). |
| `scripts/buildlog/health.py` | Recorder health: `calculate_snapshot()`, `write_snapshot()`, `read_snapshots()` and the freshness states (below). |
| `scripts/buildlog/filesystem.py` | `FilesystemUsage` and `filesystem_usage(path)`, the one filesystem capacity and device reader. It imports `cgroup_capture` only. |
| `scripts/buildlog/sample.py` | `sample()` (the `buildlog sample` command), the parsers `parse_meminfo`, `parse_pressure`, `parse_cpu_ticks` and `parse_boot_id`, the readers `read_pressure` and `read_cpu_ticks`, and `read_power_profile` with its path `POWER_PROFILE_STATE`. The `/proc` paths are module values (`MEMINFO`, `PRESSURE`, `CPU_PRESSURE`, `IO_PRESSURE`, `STAT`, `BOOT_ID`) that tests patch. Also the types `MachineMemoryUse`, `StallTotals`, `PartialStallTotals` (shared by memory, CPU and IO), `CpuTicks`, `PowerProfile` and `Unmeasured`. |
| `scripts/buildlog/machine_facts.py` | `sample_once(path, at, probes)` saves the machine facts file; `read_facts(path)` reads it for the Mac Linux load check, or returns `FactsUnread.VALUE` for a missing or invalid file. `Machine` names the three machines. `Probes` holds the command runner, the TCP connect, `/proc/loadavg`, the CPU count, the Mac SSH settings (`eligibility.SshProbeSettings`) and the gate box reader, which tests replace. `STALE_SECONDS` is three timer periods. |
| `scripts/buildlog/store.py` | `sample_file(host, epoch)` names `<root>/<host>/samples-<YYYY-MM>.jsonl`. `append_line`, `locked_append`, `last_whole_row_end` and `read_last_whole_row_end` keep each monthly file whole (below). `note_error(context)` writes one timestamped line to `errors.log`. |
| `scripts/buildlog/index.py` | The schema number is in [build-memory-admission.md](build-memory-admission.md). This module owns the step stall columns, `SAMPLE_COLUMNS`, `samples`, `add_sample`, `samples_host_at`, and `steps_host_started`. |
| `scripts/buildlog/cli.py` | The `sample` command takes no arguments and exits 2 if given any. `usage-hours [YYYY-MM-DD]` reports the preceding 24 hours. |
| `scripts/buildlog/report.py` | `memory_pressure_section()`, `cpu_disk_pressure_section()`, the pairing helper `sample_counter_deltas()` with `SampleCounterInterval` and `CounterNotRecorded`, and `MAX_SAMPLE_GAP_S`. It reuses `SCRATCH` and `SCRATCH_LABEL`. The samples' power profile feeds `power_profile_section()` (`docs/as-built/build-targets.md`, "What the reports read"). |
| `scripts/buildlog/test_{record,index,store,sample,report,memory_records}.py` | Fixture tests; see Tests below. |

### App launches and admission waits

`hana_shot.launch()` imports `scripts.buildlog.record` at the call, after its atomic launch-state write. The call is inside the cleanup block, so interruption also shuts the new process down. The recorder reads the state once and records a `step: launch`, `caller: hana-shot` process-start event. Its stable identity uses the launching host, PID, port and recorded start time. The event has no measured startup duration and leaves the screenshot unit's launch-state file unchanged.

Before publication, `record.launch()` saves the complete row under the build log's own `pending-launches/` directory using a temporary file, fsync and rename. `record.finish_pending_launch()` publishes one complete immutable `launch-<identity hash>.jsonl` using a hard link, then removes the pending record only after the row is durable or already present. The launcher and `buildlog launches` share that completion function and lock. A failed publication remains recoverable even after Hana shutdown removes its cache state; interruptions and repeated recorder, collector or report calls keep one row per launch.

Launches skip memory admission by design. Their `mem_wait_s` is null and the report's **App launches** section displays **no admission**, ignoring ambient wait values and admission-record paths. Legacy BRP rows keep their existing recorded/missing wait wording. Rows start with this recorder change: there is no Hana transcript or cache backfill, and the collector continues its existing legacy BRP transcript collection while finishing build-log-owned pending records. `verify.sh build` compiles and prints binary paths; it does not start an app. Its existing build-step records retain their own admission wait. No resources admission follow-up is needed for app launches.

### Recorder health

`health.calculate_snapshot()` runs on the machine that owns the data. It counts the `.json` files under `record.pending_launch_root()` and `record.pending_steps_root()`, and keeps each timestamped `errors.log` line except a `pending record <path>` line whose path no longer exists. `write_snapshot()` writes `RecorderHealthSnapshot(machine, generated_at, unfinished_records, error_timestamps)` to `<host folder>/recorder-health.json` (`v: 1`) under an exclusive `flock` on `store.root()/recorder-health.lock` (outside the synced host folders), through a temp file, fsync and `os.replace`. On a failure it notes `recorder health snapshot`, keeps the old snapshot and returns False. `launches.collect()` and `sync` refresh it (see `docs/as-built/build-memory-admission.md`, Mac sync).

`read_snapshots()` returns one state per `Machine`: `FreshRecorderHealth` (at most `SNAPSHOT_MAX_AGE_SECONDS`, 2 h, old), `StaleRecorderHealth`, or `RecorderHealthUnavailable` (absent, unreadable or invalid). `machine_for_host()` maps every non-natedev `record.SYNC_HOSTS` folder to `Machine.MAC`, and the newest usable Mac folder wins. A snapshot more than `SNAPSHOT_CLOCK_SKEW_SECONDS` (300 s) in the future is skipped. A stale or unavailable machine reads as unknown, never as 0.

`report.recorder_health_lines()` gives each machine the action its fresh health snapshot needs: unfinished records say `run buildlog launches on <machine>`; recorder errors say `see ~/.local/state/buildlog/errors.log on <machine>`, using `store.ERRORS_DISPLAY_PATH` from the shared default root. When both counts are nonzero, both actions appear on the same line. Completing pending records does not clear the error log. Stale or unavailable health stays explicitly unknown. `recorder_health_lines(day)` applies the reader's own local midnight, picks singular or plural nouns by count, and adds no line for a clean, fresh machine. Forms: `Mac: 2 records the recorder has not finished; 1 recorder error since 00:00 EDT — see ~/.local/state/buildlog/errors.log on the Mac; run buildlog launches on the Mac`, and `natedev: recorder health unknown (snapshot stale; last updated <time>) — run buildlog launches on natedev`.

### Step records: pending record, publication and rerun

`record.py step` saves a `PendingStep` (`pending-steps/<row_key>.json`: `row_key`, the full `row`, `held_log`, `peak_file`, `month_row_end`, `test_phase_file`, `test_phase`) before any save. Every row field is in the pending record before the save starts. `_finish_step` owns the order: save the gzip log, append the row to the host's monthly file, delete the held log, the peak file, its CPU and IO sidecars and the test-phase sidecar, then rename the record to `<row_key>.done`. Only `_finish_step` (and the invalid-argument cleanup) deletes a source.

- A rerun finishes an existing `.json` and records nothing new. A call that names a held log or peak file and finds `.done` records nothing. A retry whose held log left with the folder of its run finishes the row with a null `log`. A call that names no source always records. A named peak file that never existed is the normal `fallback` slice, so an absent source never proves a finished step.
- `_resume_step_line` scans the monthly file from `month_row_end` and counts a row only on a newline-terminated line. `record.step` takes `month_row_end` from `store.read_last_whole_row_end(month_file)`, never `st_size`. A record with only the legacy `month_offset` key scans from 0.
- `launches.collect()` drains `pending-steps/*.json` and deletes `.done` markers older than `STEP_COMPLETION_MAX_AGE_SECONDS` (2 days). `_finish_step` sets the `.done` mtime at finish time.
- `store.locked_append` takes `LOCK_EX` and cuts an unfinished tail with `os.ftruncate` to `last_whole_row_end` before the caller writes. A row counts as written only when its newline lands. `_resume_step_line` publishes a step row lost this way again; other rows stay lost. `last_whole_row_end(handle)` reads only the last byte when the file ends in `\n`, else maps the file and uses `rfind(b"\n") + 1`. `read_last_whole_row_end(path)` takes `LOCK_SH`; an absent file gives 0.
- Launch rows use the same durable-before-delete shape (`_save_pending_launch`, `finish_pending_launch`). A new record that must survive a failed save reuses these, with no second atomic-save routine.

### Test-phase memory peak

The one admission sampler `buildlog_sample_anon` in `scripts/lint/invoke.sh` opens a test-phase window on the first tick when a running executable in the step's scope has a direct parent folder named `deps` (`/deps/[^/]+$`), under any target folder name. Build scripts run from `<profile>/build/<pkg>-<hash>/` and do not open it. For `cargo nextest run`, the sampler also opens the window on the first tick after the step's progress log (`$BUILDLOG_PEAK.progress.log`) shows a `Starting N tests` line. Thus a short run whose tests end between two ticks still opens it. The sampler reads only the new log bytes, from 256 bytes back for a split line. The peak is the scope's `memory.stat` `anon`, so it counts all parallel tests. The sampler writes the anon peak, the start time and the context from `record.py test-phase-context RESERVATION ARGV...` to `$BUILDLOG_PEAK.test-phase.json` (temp + `mv`). The same loop still writes admission's `.max` and `.wave` files.

The sampler waits up to one second on a pipe between readings.
Step cleanup closes the pipe and waits for the sampler before it releases memory.
The sampler finishes its current reading and exits when it reads EOF.
The stop pipe also closes if the step shell exits before cleanup.

`record.py step` reads `BUILDLOG_TEST_PHASE_FILE` and validates the sidecar before it saves `PendingStep.test_phase`. An absent sidecar records null. An unreadable sidecar retains the sources and the pending record for a retry. The recorder writes one `pending record <path>` line to `errors.log`. The JSON row contains `test_phase_peak_bytes`, `test_phase_started_at`, and the selection fields from `TestPhaseContext`. The selection fields are `repo_identity`, `test_scope`, `package`, `filters`, `call_id`, and `test_threads`. The recorder and admission use `parse.test_threads` to read the width.

The row keeps the sidecar's `reservation_id` when the sampler records one.

`test_phase_charge` copies the charge that admission used for this reservation. The object contains `bytes`, `selected_at`, `reservation_id`, and `need`. The sampler saves the reservation identity before admission selects the charge. Each service pass that uses a test-phase charge keeps it on the reservation. A changed charge replaces the kept one with a new `selected_at`. Admission release saves the evidence in `admission/anon_peaks.jsonl` before the recorder starts. The recorder finds that reservation's completed history row and copies `test_phase_charge_use` without a new estimate. Terminal and tee steps use the same path. A step without recorded charge evidence retains null. Admission publishes history only for a scoped step with a positive sampled peak, and never for a first-step handoff; other steps record a null charge. The `steps.test_phase_charge_bytes` index column contains the charge bytes. Older rows and rows without a charge have SQL NULL. The other test-phase fields remain in the JSON rows.

### Old field names

The index maps each former step and call field name in `index.FORMER_FIELDS` to its current name (`worker`, `unit_session`) at index time, keeps a present new field's value, and never writes a source `.jsonl` file. The live logs still hold old-name fields, so a reader that opens the `.jsonl` files directly maps `FORMER_FIELDS` too.

### Per-step stall: scope file → step record → `steps`

1. On natedev, `buildlog_exec` runs each step through `systemd-run --user --scope --collect … --slice=builds.slice -- /bin/sh -c "$BUILDLOG_SCOPE_SH" "$BUILDLOG_PEAK" "$@"`:

   ```sh
   exec 2>&3 3>&-; { : > "$0"; } 2>/dev/null || exit 125; "$@"; s=$?; cgroup="/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)"; cat "$cgroup/memory.peak" "$cgroup/memory.pressure" > "$0" 2>/dev/null; exit $s
   ```

   `$0` is the scope file. The empty marker written before the step proves the scope ran it. After the step, the shell is still inside the scope. It finds its cgroup v2 path and overwrites the marker with three lines: the peak in bytes, then the `some … total=N` and `full … total=N` lines, whose totals are microseconds. It then exits with the step's own status.
2. `record.py step` receives that path as its `PEAK` argument. `peak_and_stall()` reads line 1 as the peak. It passes the remaining lines to `sample.parse_pressure(…, require_both=False)` and converts each total to seconds. Each value that is missing or malformed becomes `sample.Unmeasured.VALUE`. Only at the record boundary does `step()` turn `Unmeasured` into JSON `null`. The scope file is deleted afterwards.
3. `index.add_step` copies the fields into `steps.mem_stall_some_s` and `steps.mem_stall_full_s`, both `REAL` seconds. `some` is time during which at least one task waited on memory; `full` is time during which every task waited.

### Machine samples: `buildlog sample` → monthly JSONL → `samples`

1. `sample()` checks and reads `/proc/meminfo`, `/proc/pressure/memory` and `/proc/sys/kernel/random/boot_id`.
   It reads `/proc/pressure/cpu`, `/proc/pressure/io` and `/proc/stat` once each.
   It also reads the slice counters and the power profile.
   `store.append_line` removes any incomplete last line from `store.sample_file(host, now)`.
   It appends one sample with `O_APPEND` under the same file lock.

   `{"kind":"sample","host":…,"at":<UTC ISO ms Z>,"boot_id":…,"mem_used_bytes":…,"swap_used_bytes":…,"builds_anon_bytes":…,"sccache_in_service":…,"ci_anon_bytes":…,"stall_some_us":…,"stall_full_us":…,"cpu_stall_some_us":…,"cpu_stall_full_us":…,"io_stall_some_us":…,"io_stall_full_us":…,"cpu_idle_ticks":…,"cpu_iowait_ticks":…,"cpu_total_ticks":…,"power_profile":…,"power_profile_since":…,"slices":…,"filesystem":…,"jobserver":…,"zram":…}`
   - `mem_used_bytes` is MemTotal minus MemAvailable.
   - `swap_used_bytes` is SwapTotal minus SwapFree.
   - Machine stall counters measure microseconds since boot.
     `read_pressure` reads `cpu_stall_some_us` and `cpu_stall_full_us` from `/proc/pressure/cpu`.
     It reads the machine counters `io_stall_some_us` and `io_stall_full_us` from `/proc/pressure/io`.
     The sample stores `null` for each missing or invalid machine counter.
     Some kernels omit CPU `full`.
   - `read_cgroup` reads `io.pressure` once for each present slice.
     Each slice in the `slices` JSON stores `io_stall_some_us` and `io_stall_full_us` in microseconds.
     Each missing or invalid counter has the value `unavailable`.

   - `cpu_idle_ticks`, `cpu_iowait_ticks` and `cpu_total_ticks` come from the aggregate `cpu ` line in `/proc/stat`, in USER_HZ ticks.
     `parse_cpu_ticks(text)` returns `CpuTicks` with the `user`, `nice`, `system`, `idle`, `iowait`, `irq`, `softirq`, and `steal` counters.
     The `total` property sums those counters. The `user` and `nice` counters already include the guest ticks.
     The parser raises `ValueError` if the aggregate line is missing, short, or has a malformed counter.
     `read_cpu_ticks(path)` returns `Unmeasured` on `ValueError` or `OSError`. The sample then records all three fields as `null`.
   - The slice fields (`builds_anon_bytes`, `sccache_in_service`, `ci_anon_bytes`) are in `docs/as-built/build-memory-admission.md`.
   - `power_profile` is power-profiles-daemon's `Profile=` value under `[State]` (`performance`, `balanced`, `power-saver`); `power_profile_since` is the state file's mtime as `store.utc_iso`, the moment the daemon last wrote it. Both are `null` when `read_power_profile` answers `Unmeasured.VALUE`.
2. The file sits in the host folder beside `<YYYY-MM>.jsonl`. `index.update()` already reads every `<root>/*/*.jsonl` and dispatches on `kind` through `ADDERS`, so `add_sample` picks the lines up incrementally with no special case. The hourly `buildlog sync` copies the host folder, so the Mac's index gets natedev's samples too.
3. The `samples` table stores the machine counters, power profile, slices, filesystem, jobserver, and zram.
   The resource objects use JSON `TEXT` columns.
   The index uses `(host, at)`. Older source rows retain NULL for fields that they lack.

### Machine facts: `buildlog sample` → `~/.local/state/machine-facts.json`

On natedev, `buildlog sample` then calls `machine_facts.sample_once(state_path(), at)`.
`MACHINE_FACTS_FILE` moves the file; the default is beside the `BUILDLOG_DIR` folder.
The pass probes three machines in parallel threads. Each machine records its own state, so one failed probe keeps the others.
- natedev: the 1-minute load from `/proc/loadavg`, `os.cpu_count()`, and the UPS from `upsc cyberpower` (`battery.charge`; `ups.status` `OL` is mains, `OB` is battery). Without `upsc`, `battery` is `"no_battery"`. A `upsc` failure, or a status without `OL` or `OB`, records `battery` `"unreadable"`.
- Mac: `eligibility.SshProbeSettings(conf.read("mac_test"))` gives `host`, `connect_timeout_s` and `probe_timeout_s`. `ssh -G <host>` resolves the `host` alias. A TCP connect to its SSH port gives `link_ms`, with `connect_timeout_s`. A name lookup or connect that fails or passes `connect_timeout_s` records `unreachable`; the lookup runs in a daemon thread, because `getaddrinfo` has no time limit. A lookup error, for example a `UnicodeError` from a bad host name, fails at once and does not wait for the time limit. Then one SSH call, with `offload.ssh_prefix()` options and `probe_timeout_s`, runs `sysctl -n vm.loadavg hw.ncpu; pmset -g batt`. A failed SSH call after a good connect records `load_unreadable` with `link_ms`. A Mac without `InternalBattery` in `pmset` records `"no_battery"`.
- AWS: the newest `GateRunning` reservation in the cost ledger that has not expired. No such box records `no_box`. A running box records `box_running`: `GateSecurityGroup` has egress rules only, so natedev cannot connect to it.
The file is `{"version":1,"written":<epoch>,"machines":{"natedev"|"mac"|"aws":{"state","link_ms","load","cpus","battery","detail"}}}`.
`state` is `read`, `load_unreadable`, `unreachable`, `no_box`, `box_running` or `failed`; `battery` is `{"percent","mains"}`, `"unreadable"` or `"no_battery"`. A probe that reads no battery (`unreachable`, `no_box`, `box_running`, `failed`) also records `"no_battery"`.
`failed` means the probe could not start: the `mac_test.conf` or `ssh -G` read failed, the cost ledger is unavailable, or a probe raised another exception.
A failed write prints `buildlog sample: machine facts not saved: <error>` and the sample still exits 0.

### Memory stop notices

The natedev minute sample reads the journal after the machine checks. The first sample saves the journal tail cursor and sends no notices.
Each later sample reads through the sample time. The journal record must show an earlyoom kill, a kernel `global_oom` kill, a kernel OOM at the `builds.slice` limit, or a kernel OOM at the limit of an agent pane scope or a direct test scope.
The kernel limit must give the full path of the queue slice in `oom_memcg`.
The watch gets the queue slice path from `cgroup_capture.builds_path()`.
The watch skips journal records that have no boot ID.

The journal read uses `size.fast.seconds` in `waits.conf`. The current limit is 8 seconds.
If the read reaches the limit or the setting is unusable, the sample reports the reason and keeps the cursor.
The next sample reads again. Reports and `loan_starts.py` use their existing result for an unavailable journal.

Each stop sends a session message to the `machine-outage-alerts` duty holder. The message gives the stop time, process name, and PID.
The key contains the host, boot ID, journal cursor, and duty. The sender accepts each key once.
The cursor advances after the sender confirms acceptance of all notices from that read.
A failed send uses the same key on the next sample.

A stop at an agent pane limit (List 890) goes to the pane owner, not to bob and builds. The `oom_memcg` path is a scope in the `agents_slice` of `codex_daemon.conf`.
`pane_owner` reads the processes still in that scope. The first one with `CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID` gives the address `codex:<thread>` or `session:<id>`.
When no process in the scope has a session, the message goes to the `unrouted-alerts` duty holder through `duty_alert.recipient`.
The message gives the stop time, the limit, the process name, its PID, and the scope.
It reads `memory.max` and `memory.swap.max` from the stopped scope.
It shows values below 1 GiB in MiB and other values in GiB.
The value `max` gives `no limit` for memory and `no swap limit` for swap.
If either file is unavailable, the message gives `not known` for the limit.
The message says that the pane used more memory than the limit and that the other processes continue.
The key ends in `:pane`. The Memory stop switch on the Alerts page also turns this message off.

A stop at the memory limit of a direct Python test (List 6147) goes to the agent that started the test. The `oom_memcg` path is a `claude-direct-test-` scope, and its name carries the session of the agent.
The message names the agent, `direct_test.memory_limit_mib` of `test_times.conf`, the stop time, and the stopped program with its PID. It gives `not known` when the journal record names no program.
When no agent is known or its session is stopped, the message goes to the `unrouted-alerts` duty holder.
The key contains the host and the scope, so one stop that kills more than one process sends one message.

On a stop, the watch names each queue step that ran at the stop time: admitted before the stop and not ended at it.
`loan_starts.queue_starts` reads these steps from the queue lifecycle log, `admission/queue_times.jsonl`, over `DEFAULT_LOOKBACK_HOURS`.
The sample comes up to a minute after the stop, so a step that ended in that time is still named (List 889).
Each line gives the step, folder, PID, need and peak. The peak comes from the memory trace, else from the end record.
A retry names the same steps.
The message still goes when no step ran at the stop or the log is not readable.

An ended queue step with outcome `killed` adds context to the closest journal stop in the same sample window.
Only minute samples set the window boundaries. The watch sorts them by time.
If the watch cannot read the queue history, it sends the stop notice without queue steps and reports the read failure.
If the watch cannot read the sample history, it reports the read failure and omits the killed steps.
The watch uses the existing sample times for those windows, including on retry. A queue outcome alone sends no notice and gives no cause.

A sample adds one journal command and decodes the records since its cursor. A stop adds a queue snapshot read and a read of the queue history tail.
The watch scans the monthly sample files in the window only when it has queue ends to join. The cursor file is the only new saved state.
The slowest probe sets the pass time. For the Mac it is at most three times `connect_timeout_s` (`ssh -G`, the name lookup, the connect) plus `probe_timeout_s`: 33 s with today's `mac_test.conf`, under the 60 s timer period.

### Hourly Rust cache readings

`buildlog hourly` records sccache statistics before sync. It writes a
`sccache_sample` record to the monthly sample log. The index reads it into
`sccache_samples`.

The reading uses Rust hits and misses from the sccache JSON. Their sum counts
Rust requests that reached the cache lookup. The hit rate is a fraction. It
has no value when no requests reached the cache. The reading also records
`cache_size` and `max_cache_size` in bytes. A size is null when sccache
cannot measure it.

`ExecMainStartTimestampMonotonic` identifies the start of the service's main
process. It changes when systemd restarts that process. The host and boot ID
identify the clock for that start time. The sampler checks the PID and start
time before and after the statistics read. It reads the server's `SCCACHE_*`
settings from `/proc/<MainPID>/environ`. The client starts in
`/proc/<MainPID>/cwd` so relative socket paths resolve from the server's directory.
The sampler skips the reading if it cannot read the environment or use the directory.
It removes the server start flag because it conflicts with `--show-stats`.
The sampler sets the logging level and disables log colors.
It requires the sccache client to log `request_stats` at debug level and exit
successfully. The client can return default counters after a connection failure
without this message.

`buildlog sccache START END` uses inclusive dates in the user's time zone.
The earliest accepted date is 2000-01-01. With no dates, it uses today.
It sums hit and miss deltas between readings inside the range from the same
server life. A counter decrease starts a new
baseline. The rate is unavailable until a measured delta contains requests.

Baseline before the 128G cache (bob, 2026-11-19 about 11:37 EST, server up 4 d 16 h 45 min): Rust hits 76,653, misses 101,899, hit rate 42.93%.

### Raw resource readings and hourly use

`cgroup_capture.read_cgroup(path)` supplies `memory.slice_state()` and the sample's
`slices` with one reading of each file.
See [Slice snapshots](build-memory-admission.md#slice-snapshots) for tick rows and the memory window reader.
The builds and CI slices remain separate. An absent cgroup has `state: absent`.
An unreadable scalar is `unavailable` and does not discard other readings.

`EarlyoomKill.is_build` counts the configured `build_oom_score_adj` as a build kill.
It also counts an absolute program when a resolved parent folder satisfies `sweep.is_cargo_target`.
`outside_build_gate` uses that folder rule only when the kill lacks the configured build adjustment.
Removed Cargo folders provide no build evidence.

- `current_bytes` is `memory.current`, the whole charge enforced by `memory.max`.
  It already includes children, sccache, file cache and kernel memory. Nothing
  is added to it. `swap_current_bytes` is `memory.swap.current`, kept separate.
  `max_bytes` is the cap at the same reading; `max` remains its legacy spelling.
- `stat` keeps the printed `anon`, `file`, `kernel`, `shmem`, `file_mapped`,
  `file_dirty`, `file_writeback`, `active_file`, `inactive_file`, `slab`, `sock`
  and `zswap` counters. A missing line is omitted. These overlap: `shmem` is
  already part of `file`, and the report does not sum them.
- `cpu` is measured `usage_usec`, `user_usec`, `system_usec` from `cpu.stat`, or
  `state: unavailable`. `io` is measured `devices` from `io.stat` or unavailable;
  each device keeps `device` (major:minor), `name`, `raw`, and the printed
  `rbytes`/`wbytes`. The cgroup `identity` is its inode, paired with the boot id.
- A sample's `filesystem` records measured `total`, `used`, `free`, `device`,
  `device_name` and `path`, or unavailable. `filesystem.filesystem_usage()` obtains
  total from `f_blocks * f_frsize`; used plus free omits reserved blocks.
  `BUILDLOG_TARGET_FILESYSTEM`, else the build root, selects the target
  filesystem. A sample pass runs no `cargo` process (item 2734). Its `st_dev` maps through `/sys/dev/block` to its top
  device. IO reports only that device, never stacked children or zram swap.
- A sample's `jobserver` keeps builds and CI `free_pool_tokens`, measured by
  `stevie -t` and `stevie -s /dev/steve-ci -t` with a 0.5 s timeout each, or
  unavailable. These are free pool tokens, not CPUs in use; each client also
  has an implicit slot. No `FIONREAD` is used.

`BUILDLOG_SCOPE_SH` saves raw `cpu.stat` and `io.stat` with plain `cat`
to `PEAK.cpu.stat` and `PEAK.io.stat` after the command returns, before the
scope shell exits. Python runs outside the scope, so recording does not raise
the command's memory peak or CPU counters. `record.step()` parses these files
through `cgroup_capture.parse_cpu()` and `parse_io()` and puts only `cpu` and
`io` in `scope_resources` before saving `PendingStep.row`. Interrupted
publication reuses that saved row without reading the scope again. Missing
or empty sidecars are unavailable; any other read failure retains the sources
for retry instead of publishing an unavailable reading. `_finish_step()`
deletes both raw sidecars after publication. CPU **excludes compiles run by
sccache.service**; slice totals count those compiles once. Step IO is typed
unavailable until NixOS ee6d018 (`DefaultIOAccounting=yes`) is built at the
user's next rebuild. No code change is needed when scopes expose `io.stat`.

The index stores `steps.scope_resources` and the `samples` columns `slices`, `filesystem`, `jobserver` and `zram` as JSON text.
A schema change rebuilds the derived index from immutable source logs; old rows have no
current-use reading. The rebuild writes `<index name>.building` under its own lock,
`<index name>.build-lock`. It holds no `index.lock`, so updates of the older schema do not wait.
The file has no write-ahead log during the rebuild, so the rebuild needs no more disk than the new index.
The rebuild moves the file to the index name only when it is complete. A stopped rebuild starts again
from the first line at the next `index.update()`, which removes the unfinished file.

On natedev, only `buildlog hourly` and `buildlog reindex` build a missing index. Until it is complete,
each reader uses the newest older complete index (`index.read_path_in`). A command prints one line on
stderr with the time of the older rows (`index.refresh`). With no complete index, the command prints
"The build log index is not ready. The hourly service makes it." and exits 1. A gate reader needs an
index with the same gate tables. With none, it has no history and prints nothing.
Another machine has no hourly service, so a reader builds its index. A reader also builds the index of
a scratch `BUILDLOG_DIR` on natedev. `buildlog reindex` writes the same
`.building` file. Readers and updates keep the current index until the new one replaces it, so the disk
needs room for two. An update removes the `.building` file of a stopped `reindex`.
A new build removes the unfinished file of each stopped build of another schema.

Worktree verification uses a scratch `BUILDLOG_DIR`,
never the live index that the installed copy uses: `index.open_for_update`
deletes an index of another schema version.

The Memory pressure section adds `Build memory held (60 s samples, last 24 h):
average … GiB (`anon` … GiB, `file` … GiB, of which `inactive_file` … GiB) of the
… GiB cap; busiest hour HH:00 at … GiB.` With no `current_bytes` it prints
`Build memory held: no readings yet.` It reads natedev's builds slice
from `samples.slices`, alongside that same sample row's `filesystem` and `jobserver`.
This section uses sample rows only. Step peaks are not used. Each component averages its own readings,
including hours without a current-use reading; the busiest hour uses its mean
current charge. Missing values are skipped, never zero.

`buildlog usage-hours [YYYY-MM-DD]` shows each UTC hour, labelled in the user's
zone with local date and UTC offset. Thus both 01:00 hours at the autumn DST
change have distinct rows. The window is 24 elapsed hours ending now, or at
the end of the requested local date. Columns show mean held/process/file GiB,
sample counts, builds and CI CPU cores and disk traffic separately, the lowest
free disk, and each pool's average free tokens. Every metric has its own count;
missing readings show `— (0)`. CPU cores use valid microsecond deltas divided by
covered seconds. Counter intervals crossing an hour are apportioned by seconds. Selection and
hour buckets use the same parsed UTC instant, including fractional edge times.
Daily pressure totals instead count each interval once, by its end in that day.

### The power profile: `read_power_profile(POWER_PROFILE_STATE)`

- `POWER_PROFILE_STATE` is `/var/lib/power-profiles-daemon/state.ini`; tests patch it like the `/proc` paths. `read_power_profile(path) -> PowerProfile | Unmeasured` returns `PowerProfile(name: str, since_epoch: float)`.
- It opens the file once, takes `os.fstat` on the descriptor, and reads that same handle. It scans the lines for `Profile=` under `[State]`.
- It returns `Unmeasured.VALUE` on `OSError`, undecodable text, a file of 1 KiB or more, no `[State]` section, or a missing or empty `Profile=` value. A missing file (the Mac, or any machine without the daemon) gives two `null` fields, and the sample is still written.
- It starts no process and opens no D-Bus connection.

### The report section

`memory_pressure_section(connection, day, hosts)` runs after the per-kind sections, followed by `cpu_disk_pressure_section(connection, day)`, then the verify.sh calls section. `day` is the local day of the machine running the report.

The section always has its heading `### Memory pressure`, then `Source: 60 s machine samples and step cgroup stall counters.`, then the memory-waits line and the sccache, unsliced-step and memory-kill lines (`docs/as-built/build-memory-admission.md`), then:
  - **Stall table**, shown only when a step stalled: `| Caller | Kind | Stall | At once |`.
    - Rows are natedev's five steps (`host = 'natedev'`) with the largest `mem_stall_some_s > 0`, largest first. `full` is recorded but not shown.
    - Caller is `caller_label()`. The section counts natedev alone, so no host is appended. A step whose cwd is under a temp folder shows as `scratch (temp folders)` instead.
    - "At once" counts the steps on the same host for which `started_at <= s.started_at < ended_at`. The count includes the step itself, every caller and scratch steps. Only natedev's steps count. `steps_host_started` serves this subquery. It compares ISO strings, which works because `store.utc_iso` writes one fixed-width UTC format.
  - **The sample line**, after the stall table's blank line (or after the instrument lines when there is no table), either:
    - `60 s samples: peak used memory X GiB, peak swap Y GiB; peak builds B GiB, peak CI C GiB (process memory); machine stall: some A, full B.` Each slice peak is the day's highest `builds_anon_bytes` or `ci_anon_bytes`, or `unavailable` when no sample has it., or
    - `60 s samples: none; machine stall: unavailable.` when there are no samples.
- **How the machine stall is summed:**
  - `sample_counter_deltas(connection, day, columns) -> list[SampleCounterInterval]` holds the one pairing rule for memory, CPU and IO counters. `SampleCounterInterval(host, elapsed_s, deltas, started_at, ended_at)` keys `deltas` by counter name, never by position. A NULL at either end gives `CounterNotRecorded.VALUE`, which adds nothing to that counter or its denominator.
  - The day's samples are taken per host, in time order. For a host's first sample of the day, the baseline is that host's latest earlier sample from any day.
  - A pair counts only when elapsed time is above 0 and at most `MAX_SAMPLE_GAP_S` (300 s), with unchanged boot and cgroup identity.
  - A nondecreasing counter with continuous identity adds `later − earlier`. A reset, boot change, cgroup change or longer gap is unknown, never zero; the next valid pair can resume.
  - The stall totals are summed over all hosts, and the peaks are the maximum over all of the day's samples.

### CPU and disk pressure

The report shows CPU and disk pressure after memory pressure.
The CPU counters cover the machine. The IO counters cover only `builds.slice`.
The kernel counts idle `io_uring` waits in machine IO pressure and iowait ticks, even when no disk work occurs.
The report excludes machine IO pressure and counts iowait ticks as idle time.

Each host with a valid pair has one line.

`<host>: CPU some X%, full Y%; builds.slice IO some X%, full Y%; CPU idle X% (of <duration> sampled)`

The report divides each pressure counter increase by the elapsed time of its valid pairs.
Build IO pairs require the same boot and slice inode. Samples without slice IO counters give `—` for IO.
The report adds idle and iowait tick increases and divides the sum by the total tick increase.
Only pairs with all three tick increases count for CPU idle.
The report shows each share to one decimal place and uses `—` for a missing or zero denominator.
It shows `CPU and IO samples: none.` when no host has a valid pair.

### Tests (what is pinned)

- `test_sample.py`:
  - The meminfo arithmetic and the pressure totals in microseconds.
  - `require_both=False` leaves a missing or invalid counter `Unmeasured`, while the default raises.
  - The boot id is trimmed, and an empty one is rejected.
  - Without `/proc`, `sample` prints exactly `buildlog sample is Linux only (requires /proc).` to stderr, exits nonzero and writes nothing.
  - A real `cli.py sample` appends one sample row with zram to `<host>/samples-YYYY-MM.jsonl`.
    Its memory and stall counters are integers ≥ 0. It creates no index file at `index_path()`.
  - The power profile reads its name and mtime from one open file; a state file replaced by rename after the open keeps the open file's profile and mtime; a missing, unreadable, sectionless or valueless file is `Unmeasured`; a sample writes `power_profile` with a UTC `power_profile_since`, or two `null` fields with no state file.
- `test_store.py`: `sample_file` is `<root>/<host>/samples-YYYY-MM.jsonl` and is not `host_file`.
- `test_record.py`:
  - Stall seconds are read from a three-line scope file.
  - `StepScopeMemory` marks absent stalls `Unmeasured`.
  - A file with only some counters gives `some` and a `null` `full`.
  - A peak-only file still records the peak, with null stalls.
- `test_index.py`: schema 5 or higher; the stall columns ingest, as null when absent; sample rows ingest; a second `update()` reads 0 lines; `buildlog schema` lists `samples` and both stall columns; the profile columns index from new lines and stay NULL for old ones, and an index at the previous schema rebuilds them from the JSON lines.
- `test_sample.py` checks the seven machine fields and excludes guest ticks from the total.
  It checks missing and invalid counters and CPU pressure without `full`.
  It checks one read of `io.pressure` per slice and both totals.
  Missing slice IO pressure leaves other readings intact.
- `test_memory_records.py`: its subprocess fixture points `CPU_PRESSURE`, `IO_PRESSURE` and `STAT` at scratch files.
- `test_index.py` (schema 23): the seven columns index new counters and stay NULL for old lines, and an index at schema 22 rebuilds them from the JSON lines.
- `test_report.py` checks section order and the CPU and disk pressure lines for two hosts.
  It checks high machine IO with low build IO and counts iowait as idle time.
  A change of slice identity excludes IO and preserves CPU shares.
  Tests cover reboots, long gaps, the maximum gap, a baseline before midnight and incomplete pairs.
  They also cover empty, old, single and tick-only samples.
- `test_report.py` (memory section):
  - The top five ranking, with "at once" counted on the same host only.
  - The section placed after the kind sections.
  - Scratch rows labelled and counted in "at once".
  - Sample peaks, with unknown counter deltas across a reboot.
  - Samples with no stalled step give no table.
  - Pairs are taken within each host and the totals summed across hosts.
  - A pair more than 5 minutes apart is ignored.
  - A pair across local midnight that is close enough counts, with `TZ=UTC` pinned.
  - An empty day keeps the heading, `memory waits: none` and `60 s samples: none; machine stall: unavailable.`

## Build cost definitions

Phase time is `phase_active_seconds`: the finish time minus `phase_started_at`, less the waits for the user or a supplier.
A finish without `phase_active_seconds` has no phase time. Its day reads `phases ended before waits were recorded`.
The phase finish time selects the window. Cost categories can overlap.

Memory wait is the recorded wait time. A cold rebuild compiles at least 50 crates.
A failed run has a counted nonzero step status, a nonzero gate run status or a failed CI result.
A failed gate run costs its wall time on the machine that holds its file.
A gate run also counts as a recorded event of that machine. AWS records only gate runs, under `aws`.

A rerun after a pass repeats nextest within 60 minutes for the same worker.
The recorded tree, worktree, and build input must match.

CI cost sums job wall times. When job records are absent, CI cost uses the run wall time.
Cancelled CI counts cancelled workflow attempts.

Mac idle time starts with candidate wait intervals. It excludes Mac execution and recorded holds.
Missing records remain unknown.

## Invariants

- **The sampler never opens the SQLite index.** `buildlog sample` appends one JSON line and exits; the index ingests that line on the next query. A test checks that no file appears at `index_path()`.
- **A test never writes the real log at `~/.local/state/buildlog`.** Every test module imports `test_index`, whose import calls `use_test_log()` and points `BUILDLOG_DIR` at a temp dir for the whole suite. `point_root_at()` moves it for a single test. Subprocess tests also pass `BUILDLOG_DIR` explicitly. The real `cli.py sample` test runs against a temp root.
- **Nothing sits directly under a report table but its one `Source:` line.** That line carries any explanation of the table; a table without one ends at the next blank line. This section's `Source:` line sits under the heading, so its stall table ends at the blank line (`docs/as-built/build-followups.md` lists which tables carry the line).
- **`report.py` has one style.** Cells are formatted through `table()`, `seconds()`, `count()` and `gib()`, with no new formatters.
- **Unmeasured stall is null, never zero.** Inside Python it is `sample.Unmeasured.VALUE`; in JSON it is `null` and in SQLite `NULL`. Zero means measured with no stall. The report's `> 0` filter drops null rows, and SQL `avg()` skips them.
- **The scope string must not change the step's outcome.** It keeps the step's exit status, prints nothing, and writes the marker before the step runs. Callers run under `set -euo pipefail`, and a missing marker means the scope never started the step, so `buildlog_exec` runs it without the scope.
- **`peak_and_stall` never raises.** An empty path, an unreadable file, a peak-only file and malformed lines all give `Unmeasured`, because a recorder never fails its caller. Peak-only files still arrive from long-lived shells that sourced an older `invoke.sh`.
- **CPU and IO readings never stop a sample.** Each is optional and `null` when unreadable; only the memory readings are required.
- **One pairing rule.** Memory, CPU and IO deltas all come from `sample_counter_deltas`; a new section uses it, not its own pairing.
- **A machine sample is all or nothing for its memory counters.** `parse_pressure`'s default is `require_both=True`, typed by its overload to return `StallTotals`, whose counters are `int`, never `Unmeasured`. A sample row with a missing counter would break the per-host delta chain.
- **The power profile never stops a sample.** `read_power_profile` never raises; an unreadable profile is two `null` fields. The power-profile read never forks a process or opens D-Bus; jobserver readings use their required bounded `stevie` calls.
- **Old samples stay as written.** A sample line without the profile fields indexes as NULL; nothing infers or backfills a profile for it.
- **Units differ by table, deliberately.** `steps` stores stall in seconds (`REAL`, the scope's own total). `samples` stores the raw counters since boot in microseconds (`INTEGER`).
- **The file name hashes the schema SQL.** Bump `SCHEMA_VERSION` only when the way rows are derived changes.
  The indexes in `UNHASHED_INDEXES` stay outside this hash.
  The updater adds them to the existing file under the update lock, including after a shared refresh.
  It keeps the file name and saved log offsets.
- **`sample.py` has no import side effects.** `record.py` imports it after every step for `parse_pressure` and `Unmeasured`.
- **The build-log modules import without a cycle.** `record.py` imports `memory_admit`, `memory_admit` imports `index`, and `scripts/lint/sweep.py` imports `record`. So `index.py` imports only `store` and `parse` of the buildlog modules, never `record`, and `sample.py` takes `FilesystemUsage` from `filesystem.py`, never from `disk.py` (which imports `sweep`). Check import cycles on a trial merge with builds; one branch alone may not hold every edge.
- **The index never writes a source log.** A source `.jsonl` file is appended and never edited. To rewrite a month file by hand, truncate and write it in place under its flock; never rename a new file over it, since an appender that waits on the lock holds the old inode. Fix a bad line in a Mac host folder on the Mac: `sync.py` pulls those folders with `rsync -rt`, so a natedev edit is lost at the next sync.

## Calibration and gotchas

- **Full rebuilds and spill, 2026-11-08.** SQLite 3.51.2 reads the spill boolean through 8 bits.
  `PRAGMA cache_spill = 65536` disables spill because `65536 & 255 = 0`.
  `open_for_update` now applies `PRAGMA cache_spill = ON` after the threshold; spill stays enabled at 65,536 pages.
  The index now uses WAL mode because spill takes no exclusive database lock; readers read the last committed snapshot.
  Every measurement used 4096-byte pages, `cache_size=-2000`, and a private disk root without an index.
  Phases 35 and 36 used rollback journal mode `delete`.
  Phase 35 measured spill off: 132.73 s wall, 102.02 s CPU, and peak RSS 3,846,340 KiB (3,756.2 MiB).
  Its one-minute load rose from 48.4 to 58.5.
  The Phase 35 wrapper enabled spill: 252.73 s wall, 109.89 s CPU, and peak RSS 1,372,548 KiB (1,340.4 MiB).
  Its one-minute load rose from 63.9 to 102.8.
  Phase 36 used the repaired code with 443 JSONL files, 1,250,849,618 bytes, and 276,466 records.
  It took 154.33 s wall and 98.01 s CPU, with peak RSS 1,378,896 KiB (1,346.6 MiB).
  Its one-minute load rose from 47.2 to 68.9; peak RSS was 35.9% of the spill-off measurement.
  The writer reported `cache_spill=65536`; the first spill grew the database past 307,200 bytes at 9.975 s.
  During Phase 36 spill, `read_only()` failed after 30.214 s with `database is locked`; selection returned `NoCompleteGateIndex` after 1.006 s.
  Phase 37 rebuilt 444 JSONL files, 1,256,597,996 bytes, and 276,884 records with WAL enabled.
  It took 240.09 s wall and 119.54 s CPU, with peak RSS 1,386,436 KiB (1,353.9 MiB).
  Peak RSS rose 0.55% from Phase 36; the one-minute load fell from 108.2 to 61.3.
  The first spill grew the WAL beyond its 309,032-byte schema at 12.252 s.
  Reader processes took 0.097 s (`read_only`), 0.103 s (selection), 0.205 s (`costs`), and 1.709 s (`moments`); all exited 0.
  Each reader saw zero indexed steps, calls, samples, and gate runs; selection returned `NoCompleteGateIndex` during this first rebuild.
  Costs reported no recorded costs; moments retained its fixed sections and external journal data.
  The WAL reached 3,094,976,992 bytes, about the rebuilt index size of 3,076,661,248 bytes.
  This WAL file adds disk use during a full rebuild; no WAL or SHM file remained after the writer closed.
  A reader open when the writer closes keeps the WAL and SHM files; read-only readers cannot remove them, and the next update that closes alone removes them.
  An update that converts a `delete` index to WAL waits for open read transactions, up to the 30 s busy timeout.
  Phase 35 CLI readers waited on the update file lock and then succeeded; Phase 36 measured the direct SQL timeout.
  Load and source records differed between measurements, so wall times do not isolate the effect of spill.
  `index_spill_pages` remains 65536; the private roots were deleted.
- **The 5-minute gap rule.** `MAX_SAMPLE_GAP_S = 300`, five 60 s intervals. A counter rise across a longer gap cannot be placed on a day, so it is dropped. That happens when the timer stopped or the machine was off. A `boot_id` change also makes the interval unknown; a new counter cannot reveal its start time.
- **Temp-folder steps are in the stall table.** They appear as `scratch (temp folders)` (`SCRATCH_LABEL`), and they count in every step's "at once". `SCRATCH` matches a cwd under `/tmp/`, `/var/folders/` or `/private/var/folders/`.
- **Linux only.** `buildlog sample` without any of its three `/proc` files prints one line and exits 1. That includes a Linux kernel without PSI. A malformed `/proc/pressure/memory` raises and writes no row, and the next minute tries again. Step stalls need the systemd scope as well: a user manager, `systemd-run`, and `BUILDLOG_SCOPE` not set to `0`. That means natedev only, the same as `peak_mem_bytes`.
- **The 60 s timer lives in `/etc/nixos`, on natedev.** It is a `nate.jobs` entry like the hourly `buildlog` job in `modules/linux/buildlog.nix`, not anything in `~/.claude`. Without it the `samples` table stays empty. The report then shows the stall table, if any, and `60 s samples: none; machine stall: unavailable.`
- **Cost.** One `buildlog sample` run takes 0.04 s (median) without the machine facts step. On natedev that step adds about 1.8 s (one live pass, 2026-11-22), mostly the Mac SSH round trip. The Mac probe imports `scripts.mac_test.offload` for its SSH options; that import costs about 100 ms once a minute (15-run median, 2026-11-22). The `eligibility` import in `machine_facts` costs about 21 ms. The CPU, IO and stat reads add about 0.11 ms to the in-process `sample()` call (20-run median 0.234 ms → 0.347 ms). A month of samples is 43,200 rows; ingesting it costs 0.32 s the first time and 2 ms after that, because the index reads only bytes past its stored offset. `invoke.sh` prices the scope at 8 ms per step (natedev, 2026-10-02); that figure predates the stall read. Each step also waits for its recorder.
- **A heavy sample pass reloads program files (item 2734, 2026-12-13).** A pass reads no data file over 1 MB. Its disk read and memory peak depend on the page cache. At high memory pressure (PSI memory full avg10 near 75%), the kernel removes the pass's program files from the cache between passes. The next pass then reads them from disk again, and the systemd memory peak counts that page cache. Live passes went from about 0 MB to about 100 MB read with no code change. A pass with its program files cold reads about 40 MB: the Python code, its libraries and gpg. `ci.check_runner_losses` starts `gh api` in some passes (5 of 25 at low pressure, 2026-12-13). Each of those passes read about 40 MB while `gh` ran, also at PSI memory full avg10 below 1%, so the `gh` binary (41.8 MB) was not in the cache. The 25 low-pressure passes had a memory peak of 70.5 to 120.4 MB (mean 85.4) and read 10.0 to 98.3 MB (mean 32.6). A `head_stall` alert to a Claude session runs `send.py`, which starts `claude -p` (417 MB binary) in the same cgroup. This is a rare heavy case. `cloud-gate-launches.jsonl` (263 MB) is read in full only when the launch index mark does not match it; live passes read about 0.6 MB of it. A bwrap tmp overlay changes `st_dev`, so the mark does not match and a probe reads the full file. A probe must not overlay the AWS state folder.
- **A sample pass reads each input once (item 2734).** `buildlog sample` reads each config file one time per pass (`conf.one_read_per_file`). It reads each verify step record one time per pass, and only a record whose files changed since the last pass (`step_record.saved_reads`). `step_reads.json` in the buildlog store keeps the size, mtime and inode of each record file and its decoded text; a record of an ended process keeps only its pid and start. Each pass still checks each record's process. A file changed less than 2 s before its read is read again in the next pass, because a rewrite in the same clock tick keeps its stamp.
- **The machine line has no host label.** It merges every host that has samples. Today only natedev samples, so it is natedev's figure. A second sampling host would add its stall into the same number.
- **The scope file keeps its old name.** It is still `BUILDLOG_PEAK`, a `*.peak` file in the folder of the run and `record.py step`'s `PEAK` argument, but it now holds peak and pressure.
- **Peak still counts page cache.** The report's closing note says so. Stall, not peak, is the evidence of memory starvation.
- **A step's peak and stall leave out its compiles.** `rustc-wrapper = "sccache"` hands every compile to the one shared sccache server, which runs as the `sccache.service` user service inside `builds.slice`. The server starts rustc (and rustc starts the linker) in its own cgroup, so a step's scope holds cargo, build scripts, the sccache clients and test processes, but not the compiler or the linker. The machine sample, and the `builds.slice` figures in the samples and snapshots, do see the compiles.
- **The daemon replaces its state file by rename.** A path `stat` followed by a separate read can pair the new profile with the old file's mtime. `read_power_profile` keeps one open handle, `fstat`s its descriptor and reads that handle once.
- **The profile read costs 21.9 µs** per call (natedev). The state file holds 168 bytes on natedev.
- **`power_profile_since` is the last write, not the last switch.** The daemon can rewrite its file with the same profile and a newer mtime. The report counts a change only when the profile name differs from the previous profiled sample.
- **A subprocess test reads live `/proc` unless told otherwise.** A test that runs `sample()` in a subprocess must point `CPU_PRESSURE`, `IO_PRESSURE` and `STAT` at scratch paths, as `test_memory_records.py` does.
- **The `(of …)` duration counts pressure intervals only.** The report counts each interval once if any machine CPU or build IO pressure pair qualifies.
  A host with only tick readings shows `0.0 s` sampled beside its CPU idle share.
- **A `SCHEMA_VERSION` raise changes `test_index.py`'s schema expectation.**
- **The cgroup path assumes cgroup v2.** The scope string reads the unified `0::` line of `/proc/self/cgroup`.
- **basedpyright** exits 0 when clean. Its summary reads `0 errors, 0 warnings, 0 notes`.

## Why it is this way

- **Stall rather than more peak figures.** Peak memory includes page cache and is per step, so it cannot say whether memory held a build back. PSI stall time is the kernel's direct measure of that waiting.
- **Read the scope's own cgroup, inside the scope.** Each step gets a fresh scope, so its `memory.pressure` totals are exactly that step's stall, with no subtraction and no sampling. A scope's cgroup is removed when its last process exits, so the read happens in the shell that ran the step, before that shell exits.
- **`total=` counters, not `avg10`/`avg60`/`avg300`.** The totals only grow, so the difference between two samples is the exact stall time between them, whenever the samples land. The rolling averages would lose the time between samples.
- **JSONL, never a direct table write (ruled out).** The sampler runs every minute. Opening the index would take `index.lock` and `BEGIN IMMEDIATE`, contending with every query's update. The index is derived and can be rebuilt from the JSON lines, so the lines are the record.
- **A separate monthly samples file.** At 1,440 lines a day, samples would bury the step and call records in `<YYYY-MM>.jsonl`. The index needs no change to find the new file.
- **"At once" is computed at report time, per host.** Every step's start and end are already in the index, so a query gives the overlap for any step without recording state at step start. Only steps on the same machine compete for its memory.
- **Scratch steps are labelled, not dropped.** A temp-folder build, such as a `git clone --local` under `/tmp`, takes the same RAM as any other build. The report shows such steps as one scratch caller everywhere, the same as in the per-kind tables.
- **Ticks share against the total-tick delta (ruled out: wall time times CPU count).** The total-tick delta of the same pair stays correct when CPUs go offline; wall time times CPU count does not.
- **`parse_pressure` has two overloads.** The step side tolerates a partial file, because a missing counter becomes `Unmeasured`. The machine side requires both counters. The `Literal` overloads give each caller its exact return type with no casts, and one parser serves both.
- **The power profile comes from the daemon's state file (ruled out: `powerprofilesctl`, D-Bus, `platform_profile`).** Forking `powerprofilesctl` or opening D-Bus every 60 s costs a process or a connection per sample. `/sys/firmware/acpi/platform_profile` is not driven by this daemon (`PlatformDriver=placeholder`), so it does not show a switch. NixOS sets no profile, so the state file survives a reboot.
- **The file's mtime records the switch time.** The first sample after a switch carries the moment of the switch, so the samples alone hold every change and no hand-kept marker exists.
- **The timer lives in `/etc/nixos`.** Machine jobs on natedev are `nate.jobs` entries in the system config. `~/.claude` holds the command, not when it runs.

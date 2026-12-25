# Config Files

## One common way

1. **Format.** Write each tunable setting as a `key=value` row in a `.conf` file.
2. **Location.** Use `~/.claude/config/<stem>.conf` and give each tool or area one stem.
   Use only the shared config folder for live files.
   Do not use a per-file environment variable to select a config file.
   Use only `CONF_DIR` to select a test folder.
3. **Full key name.** The full name is `<stem>.<key>`.
   The stem is the file name without `.conf`.
   Write only `<key>` in the file.
4. **Key form.**

   - The stem is the first part of the full name.
     The `hand_made.claude.model` key in `config/cli.conf` has the full name `cli.hand_made.claude.model`.
   - Start the key with the feature name.
     Use the same first part for all keys of the feature.
     Each part narrows the meaning.
     The last part names the field.
   - Use lowercase snake case for each descriptive part.
     Put the unit on the field, such as `_seconds`, `_bytes`, `_minutes`, `_kib`, or `_chars`.
   - Use `paths` for a list of folder paths.
     Use `path_templates` when the values contain substitution names.
   - Use one value for all machines that need the same setting.
     Add a machine part only when the machines need different values.
     Put a comment above the row to explain the difference.
   - Use the lowercase machine or host name, as in `enabled.mac-linux` and `cleanup.dead.natedev`.
     Keep the host override form `<key>.<short-host>`.
   - Use the name that the code looks up for a repository, program, build step, path, model, or ID.
     Write it in lowercase.
   - Approved examples include `machines.window_days`, `enabled.mac`, and `cleanup.dead.<machine>`.

5. **Groups.** Use dots in keys and a plain comment to name a group of keys.
   Omit `[section]` lines.
   `conf.py` ignores `[section]` lines, so sections can cause a read to return the wrong value.
6. **Comments and limits.** Put a comment above each key to describe what it controls.
   Put `# whole: A..B` or `# range: A..B` directly above each numeric key.
   Use `# one of: a, b` for a closed text choice.
   Use `# agent: claude` or `# agent: codex` to check an `agent[:effort]` value against that family in `config/models.conf`.
   Use `# text: <form>` to state the form of a text value. Its reader checks the form; `conf.py` does not.
   A text value that looks like a number, such as a color or an account ID, needs this line directly above it.
7. **One reader.** Use `conf.read(stem)` in Python and `conf_value` in shell.
   Read values at use on each pass.
   Keep cached values within the pass and define defaults in config.
8. **Change and approval.** Get the user's approval for each value change.
   Run `/tune` with the user's words.
   Send each key change, rename, or deletion to the showrunner for Nate's approval before merge.
   Merge a new key with the working name that the producer gives through the showrunner.
   The producer asks Nate about the name after the merge.
   A later name change is a rename.
   You can delete a key without approval if no code reads it.
9. **Tests.** Set `CONF_DIR` and write fixtures with `write_config_fixture`.
   Use `CONF_DIR` as the only config path variable in tests.
   The gate uses the confsweep audit hook in `scripts/test_times/module_run.py` on main.
   This hook alone fails tests that write to the live config folder or read a file through its path.
10. **Data files.** Keep the formats of lists, tables, and documents that people do not tune.
    Examples include `config/names.toml`, `config/cargo-fmt-allowlist.json`, `config/aws-build-tailscale.json`, and the `.md` prompts.
    Keep runtime state outside `config/`.
11. **Model registry.** Keep the sections, parser, and `/default_models` for `config/models.conf`.
    The catalog sync and the publisher use the sections.
    The CLI task rows live in `config/cli.conf`.
12. **Blank lines.** Put one blank line between a key row and the next comment or `[section]` line.

## Live values

Python callers use `scripts/lib/conf.py`. Each `conf.read(file)` reads and parses
one file once. Its `ConfigRead` supplies `text`, `number`, `whole`, `words` and
`values` for one pass. A new `conf.read` sees the next file change.
Do not retain a `ConfigRead` between passes.

Bash callers source `scripts/lib/conf.sh` and call `conf_value <file> <key>`.
The file name is its stem. Reads use `~/.claude/config`.
`CONF_DIR` selects a test folder. Installed scripts refuse that override.
The first key wins. A `key.<short-host>` value takes precedence over `key`.
A comment directly above a key sets its limits: `# whole: A..B`,
`# range: A..B` or `# one of: a, b, c`.

The reader resolves a missing or invalid key when the caller uses it.
A path to a `.conf` file in the active configuration folder recovers like its stem.
An absent default file or key can use the repository value when `CONF_DIR` is unset.
Otherwise, the reader warns and uses the newest valid committed value under that revision's limits.
Recovery prefers a value that also passes the current setting's limit.
With no usable value, it raises `conf.Unusable`.
`ConfigRead.origin(key, convert)` distinguishes a usable live value, a recovered value and an unavailable value without a warning.

`conf.py` splits and trims lines with ASCII whitespace, as `conf.sh` does.
It removes the text from a `#` that follows white space, so a value cannot hold ` #`.
A `<key>.<short-host>` row uses the limit line directly above it.

In a hook, an alert or a `finally` path, catch `conf.Unusable` at use, so the other results still go out.
`conf.diagnostics(report=False)` collects the warnings of a read for the caller to print.

A limit that guards saved or accepted work reads `ConfigRead.whole_upper_bound(key)`.
That is the upper bound of the key's `# whole:` line, and it recovers like the value.
A new request reads the live value.
A key whose value goes to a file seek or read converts with `conf.file_byte_count`, which refuses a value above `sys.maxsize`.

`/tune` and `/zone` make an approved value live on both machines at once.
They do not push. The row waits for main: the next merge push adds it under
the main push lock that the merge holds, and pulls main on the Mac. When no
merge runs, the notes timer adds it. Main never moves under a running merge
because of a Save.

`readers` in `config/live_settings.conf` lists the jobs to start for each config file.
Each entry pairs a file stem with a reader name, as in `accounts:quota`.
`/tune` starts each reader after it writes the value on natedev.
Main synchronization, publish setup and promotion record the changed file stems before they move the live checkout.
They start the readers after the checkout move and the restoration of waiting rows.
On Linux, each reader runs in a transient systemd user service.
On macOS, each reader runs in a detached process.
The journal records pending readers by config stem, so a rebase preserves failed starts.
Main synchronization retries those readers even when the checkout is current.
The `aws-page` reader publishes the AWS page from saved readings and live settings.
Each successful regional Spot reading saves the requested instance types, including types with no offers.
The `builds-report` reader requests a refresh on the next Builds feed cycle.

## Checks

`scripts/lib/test_config_form.py` checks the rules above on `git ls-files config/` and on the code under `scripts/`.
It checks the row format, the key form, section lines, comments and limits, and blank lines.
It finds a config read outside the one reader and a `*_CONFIG` or `*_CONFIG_FILE` environment variable.
It finds a module-level number literal with a tunable name, such as `MAX_*` or `*_BYTES`.
It reports a `.json` or `.lock` file in `config/` that Git does not track.
The typed allow lists are in `scripts/lib/config_form_exceptions_test_support.py`.
Each row states its reason and its lifetime. The test fails on a stale row.

`scripts/production/fixture_conf_keys.py` lists the config key reads that a branch breaks.
It refuses a branch that removes a key that the same source on main still reads.

## workflow.conf

`scripts/production/workflow.py` reads the shown words for List states, marks and types.
No page or tool uses the reader yet.

## accounts.conf

`trust.folders` lists the folders to trust in Claude homes.
`accounts.py` reads the list before a trust or setup operation.
Separate paths with a colon. Use absolute paths or paths that start with `~`.
Leave the value empty for no folders.

`login_sitting_first` sets the first sitting and its time zone offset.
`login_sitting_interval_days` sets the number of days between sittings.
Each sitting selects the account with the earliest unreported login end.
`login_safety_margin_days` sets the number of days before a login end that requires a safety reminder.
Only the safety reminder can name more than one account.
`login_card.error_days` and `login_card.warning_days` set the Logins card color limits.

## session_retries.conf

`registry_reads` counts the initial read and all retries.
`registry_delay_seconds` sets the delay between reads.
`scripts/message/session_records.py` reads both keys for each registry operation.

## agent_notes.conf

`job.interval_seconds` records the job interval. The systemd timer sets the schedule.
`job.timeout_seconds` limits each job pass.
The `parts.<part>.interval_seconds` and `parts.<part>.timeout_seconds` keys set each part's interval and time limit.
The `vault` and `watchdog` keys control the work inside those parts.
The job reads the current settings on each pass.

## herdr_upkeep.conf

`job.interval_seconds` sets the minimum time after a successful run before the next run.
`job.timeout_seconds` limits one upkeep run.
`scripts/maintenance/herdr_upkeep.py` reads both keys on each pass.

## waits.conf

Use `scripts/lib/waits.py` to read wait limits from `waits.conf`.
Choose a kind or a size from the file.
Use a key in the `# own` group only when its comment explains the separate limit.
`wait_memory_limit_kb` is the most memory of one wait process, Pss plus swap.
A tool that only waits for another process to end replaces itself with `scripts/lib/wait.sh` (exec).
`scripts/lib/test_wait_shell.py` fails when the wait file uses more than this limit or starts python.

## Document jobs in production.conf

`document_job_idle_limit_minutes` sets the idle limit for designer and reviewer jobs.

## disks.conf

Only hosts with a `tonnage_file` setting read a version 2 cargo-tonnage report.
The setting `tonnage_file.natedev=/run/cargo-tonnage/sizes.json` applies only to natedev.
A missing or unreadable report triggers an immediate fault and alert.
Hosts without a report path show only capacity for the mounts in `drives`.

The page checks the report every `page.poll_seconds` seconds.
`cache_seconds` sets the maximum age for capacity and triggers a new walk for an old report.
`measure.timeout_seconds` limits the time the page waits for a walk.

## list_copy.conf

`scripts/list_copy/list_copy.py` reads this file. `docs/as-built/list-copy.md` describes the sealed copy.
Each `store.<name>` row selects a file or folder at the same path in the box.
`shared_copy.stores` lists folder stores that share a read-only base. Each run writes to its own layer.
`shared_copy.folder` names the private base folder on the system disk. Keep it outside the build root.
`shared_copy.max_age_minutes` limits the age of a base when a run selects it.
The run records, Git data and pictures can be older than the List by up to this limit.
Use `--new-base` only for the last sealed proof before a live stop.
`cutover_start_seconds` limits how long the cutover waits for the page server and both pages after each restart.
A store with no row is missing in the box. Add the row in the change that adds the store.
`leave_out.<name>` lists the patterns that the copy of a store leaves out.
Each `checkout.<name>` row names a main Git checkout. Local production documents select its worktrees.
`library_address` is the one address that the box browser answers, from a file.
The `proof_` rows set time limits and name the places that the box must not reach.

## list_stop.conf

`scripts/list_stop/list_stop.py` reads this file. `docs/as-built/list-stop.md` describes the List stop.
Each `store.<name>` row names one file or folder that the backup of a stop holds and a restore gives back.
`only.<name>` lists the patterns of the paths that the backup holds from that folder. Without it, the backup holds the whole folder.
`leave_out.<name>` lists the patterns that the backup leaves out. A restore does not change these paths.
`backup_folder` must be outside each store.
A stop ends with no change when an operation in flight runs longer than `drain_limit_seconds`.

## machines.conf

`aliases` lists the workstation SSH aliases.
Each alias has a `<alias>.platform` value and a `<alias>.hosts` list.
The platform selects the local workstation.
`send.py --machine` accepts an alias or a listed host name without regard to case.
The command uses the alias for SSH.
`build_targets.conf` keeps its separate `sync.hosts.*` settings.

## bake_textures_example.json

Example configuration for the `/blender:bake_textures` command. Copy and modify this template to specify blend files, objects, texture maps, and export settings for texture baking.

## models.conf

The shared registry stores role profiles, compact windows, service tiers, and model catalogs.
In `[roles]`, use `role=family:model:effort` for a default.
Use `role.name` for a named instance and `worker.staff-id` for a staff worker.
Add the other family's entry after a comma to keep it available.
The first entry is active. An empty effort uses the native client default.

Each `[section]` line comes before the comment of its first key block.
A registry write adds the first row of a section below that comment.

`config/models.conf` is the shared registry on both machines; there is no
local override file. `/default_models` and `/showrunner:effort` write the edit live at once,
then publish a `config(models): …` commit containing only this path to origin.
While a merge runs, the edit does not publish: the merge push adds it to main.
A publication that fails keeps the edit live; the notes timer publishes it later
when no merge runs.
The publisher fetches and fast-forwards, and replays all pending
local row changes on a newer remote tip if a push races another writer (three
tries). Repeating an interrupted edit finishes its publication, even when the
requested value is already in the local file. A lost push acknowledgement
reconciles the accepted commit without creating another one.
Other staged and unstaged work is preserved. Tests set
`MODELS_CONFIG_PUBLISH=0`; temporary registries never publish.

The Codex catalog sync reads `~/.codex/config.toml` and
`~/.codex/models_cache.json`. It adds models and efforts without removing
anything another machine knows, and publishes only additions. Retired catalog
models require an explicit edit to `[codex.agents]` in the shared registry;
`/default_models` does not delete catalog rows. The freshness check runs at login, every
five minutes, and when a source is newer than the last successful sync. The
Claude catalog is hand-maintained; the sync warns when the Claude CLI
advertises a model alias that `[claude.agents]` does not yet list.

Each unit and showrunner on Claude runs in Code Mode. Set `unit` or `showrunner` to `false` in `[code_mode]` to turn it off for new sessions of the role.
Each start and restart in Code Mode also turns Remote Control on.
An ordinary session of the role changes to Code Mode at its next restart or account move. A session in Code Mode stays in it.
Use the same key in `[compact_windows]` for a Claude window or in `[service_tiers]` for a Codex tier.
Use `unit.east/duplicate` for a namesake unit. Encode the parent and unit name separately.
A named row inherits the role default when the named row is absent.
A worker checks its staff ID, its kind, then `worker`.
Use `worker.implement`, `worker.test`, `worker.fix`, or `worker.review` only when the kind needs a different value.
Use `designer` and `design_reviewer` for the two design roles.

`[claude.context]` sets the windows for the auto-compaction trigger.
It contains `default=<window>` and one `<family>=<first version>:<window>` row per Claude family.
For example, `opus=4.7:1m` sets a window of one million tokens for Opus 4.7 and later.
Use a finite positive window in tokens. The hook skips windows that it cannot parse.
The hooks and stall watcher check the Claude process for an explicit window.
The per-call message uses `context_usage.conf`.

## cli.conf

Use `<tool>.<family>.<field>` for family settings and `<tool>.<setting>` for shared settings.
Copy a block and change `<tool>` to add a CLI tool. Add a `.role` row only when its code reads one.
Use `<tool>.family=claude|codex` to select the family for a tool with model rows.
`/default_models` puts CLI rows on the `/tune` waiting list; the next merge push or the notes timer adds them to main.
Each CLI Codex task can have a `.codex.service_tier` row. Select `inherit` to remove it.

## codex_daemon.conf

`agents_slice` selects the systemd slice for agent panes and Codex app-server processes.
Both callers read the value when they use it.

## gate.conf

`nightly_result_push=on` enables `nightly.not_run` when a nightly run on `main` ends without a result.
The gate assigns failed scheduled checks to a unit.
It sends `nightly.unassigned` only if it cannot assign a unit within `nightly_assign_minutes`.
Use `off` to disable both pushes.
`memory_stop_reruns=1` sets the reruns alone after a module exceeds `gate_memory_limit_gib` from `build_admission.conf`.
The gate reads the retry count at use. It must be a whole number of at least zero.
Each memory stop sends the module, peak, limit, gate, and next action to the `gate-alerts` duty holder.
A gate that reaches its time limit sends its report to the run owner.
An exhausted retry count fails the gate. A failed message does not change the result.

## Staff duties for alerts

Use `agents duty move DUTY --to STAFF` to change the holder.
If the duty has no holder, the console owner in `console.conf` under `owner.default` receives the alert.
The alert names the missing duty.

| Duty | Alerts |
| --- | --- |
| `account-launch-warnings` | Accounts page launch warnings. |
| `move-faults` | Account moves that cannot run, do not start or do not finish, and sessions that do not start after a move. |
| `build-folder-sweep-alerts` | Build folders that need manual removal and failures in the nightly sweep. |
| `gate-alerts` | Gate memory stops. |
| `template-fix-notices` | Push templates that need a fix after failed review. |
| `quota-notices` | Quota notices in addition to the notices to showrunners. |
| `aws-gate-faults` | AWS gate faults and CPU gate image faults. |
| `aws-cost-changes` | Billed Spot hours gaps, changes to settled costs, and the paid-read limit. |
| `build-queue-alerts` | Queue outages, stall and space alerts, admission faults, and Mac queue repairs. |
| `machine-outage-alerts` | Machine outages and memory stops. |
| `disk-floor-alerts` | Disk floor, lock, folder walk, and sweep alerts. |
| `no-worker-mode-notices` | Copies of no-worker mode notices for information only. |
| `go-copies` | Copies of List Go messages. The ask target receives the main Go. |
| `change-record-alerts` | Reserved for change record alerts. Checkpoint failures go to the unit that sent the checkpoint. |

In `showrunners.conf`, `always=quota-notices` selects the duty for the standing quota recipient.
In `accounts.conf`, `no_worker_mode_fyi=no-worker-mode-notices` selects the duty for each no-worker mode copy.

## behavior_check.conf

`enabled = false` skips the required review of changed tests and stops new reviewer launches.
`enabled = true` enables both operations.
The check reads the setting on each call. `find` and `status` ignore the setting.

## context_usage.conf

`message = off` disables the per-call context message for main threads and subagents.
`on` enables the existing thresholds and messages.
A missing file, missing key, or invalid value means `on`.
The hook reads the file on each call through `scripts.lib.conf`.
The hook uses `transcript.tail_bytes` for the first scan.
If this value is unusable, the hook scans once with the 4 MiB retry limit.
Tests select a temporary config folder with `CONF_DIR`.
The hook still reads the transcript.
It writes a debug log only when `CLAUDE_CONTEXT_HOOK_DEBUG=1`, in the session folder.
Compaction runs by itself during work.

## context_deferral.conf

`window` sets the maximum region length in characters, after whitespace is collapsed.
The hook reads the positive whole number through `conf.read` at each stop.
`context_deferral_patterns.txt` contains `kind: expression` rows.
`#` starts a comment in the data file.
The kinds are `action`, `marker`, `state`, `later`, and `exclude`.
The regular expressions are case-insensitive.
The hook joins the expressions of each kind with `|`.
It blocks an `action` with a `marker`, or an `action` with both a `state` and a `later` phrase.
Each region must fit the window and contain no `exclude` match.
`action` and `exclude` are required.
A missing `marker`, `state`, or `later` entry disables its rule.
Tests select the folder for both files with `CONF_DIR`.
The hook removes code, paired quotations, and block quotes, including continuation lines, before it collapses whitespace.
It blocks once with exit 2 and permits a stop with `stop_hook_active` set.
The hook uses a valid `window` recovered by the common reader.
A repeated `window` row uses the first value, as in every `.conf` file.
An unusable `window` permits the stop without output.
A missing or invalid pattern file or a hook error permits the stop without output.

## lint.conf

The `# operations` group lists the lint switches.
The switches are `cache`, `mend`, `style_review`, `clippy`, `doc`, and `fmt`.
Each switch accepts `on` or `off`.
The current reader uses `on` if the file or key is missing.
Each switch applies to all callers.
`clippy=off` disables cargo clippy in a `/unit:direct` phase and in the lint CLI.

Use `/lint_config` to view or change them. Consumers read it on their
next run, so a change is immediate:

- `/unit:style_review` — the phase's reviewer worker or a run by hand
- `scripts/lint/invoke.sh` — the lint CLI and
  `scripts/direct/verify.sh`'s `lint` and `fmt` arms

Use `bash ~/.claude/scripts/direct/verify.sh lint [<package>] [--check]`.
Without a package, lint covers the workspace. `--check` prevents repairs with
or without a package. See `<VerificationContract/>` in `docs/direct/verification.md`
for all command forms.

Deliberately not gated: `verify.sh check`/`test`/`example`, the workspace check
and test inside `verify.sh final`, `pre_release_checks.sh`, and
`validate_ci.sh`. Those are correctness gates rather than lints, and a release
check that silently no-ops is worse than a noisy one. Scope is never
configurable either — <PhaseChecks/> and `verify.sh` define scope and targets, so
config decides whether a check runs, never with what flags.

`scripts/lint/lint_config.sh` is both the reader and the editor: source it and
call `lint_config_enabled <op>` (plus `lint_config_skip_notice <op> <what>` for
the SKIPPED line), or run it as the `/lint_config` CLI.


The folder audit and build sweep also read these settings through `scripts/lib/conf.py`.
The `folder_*` keys control the folder audit. The `sweep_*` keys control the build sweep.

| Key | Meaning |
| --- | --- |
| `folder_min_age_seconds` | Minimum idle time before the audit names a loose folder. |
| `folder_remove_after_seconds` | Shared idle time for loose folders and ordinary temporary folders. |
| `folder_idle_depth` | Maximum folder depth for the idle scan. |
| `folder_idle_entry_limit` | Maximum entries in one idle scan. |
| `folder_rg_files_per_call` | Maximum transcript files in one search. |
| `folder_start_lines` | Maximum transcript lines for the session start time. |
| `folder_start_bytes` | Maximum bytes in one transcript start line. |
| `folder_state_dir` | State folder for the daily folder audit. |
| `sweep_doc_index_mib` | Maximum size of the rustdoc merge index in MiB. |
| `sweep_proc_locks_reads` | Number of process lock reads before a lock is absent. |
| `sweep_dep_info_head_bytes` | Maximum bytes read from a dependency file header. |
| `sweep_max_tree_depth` | Maximum depth for Cargo build tree discovery. |
| `sweep_free_floor_percent` | Free-space floor on other build filesystems, in percent (20). |
| `sweep_floor_roots` | Roots for Cargo target discovery. |
| `sweep_ci_targets` | CI targets measured outside the removable roots. |
| `sweep_growth_window_seconds` | Maximum interval for a disk growth comparison. |
| `sweep_snapshot_max_age_seconds` | Maximum age of a current disk snapshot. |
| `sweep_alert_interval_seconds` | Minimum interval between disk alerts. |
| `sweep_push_text_limit` | Maximum length of a phone alert. |
| `sweep_crossing_repeat_minutes` | Delivery key lifetime for a disk crossing, in minutes. |
| `sweep_unexplained_fall_bytes` | Unexplained disk loss that triggers an alert. |
| `sweep_large_removal_bytes` | Removed bytes that trigger an alert. |
| `sweep_floor_search_depth` | Maximum folder depth for target discovery. |
| `sweep_sender_timeout_seconds` | Maximum time passed to the session sender. |
| `sweep_holder_lookback_seconds` | Use window before a build hold starts. |
| `sweep_delete_stamp_grace_seconds` | Use stamp tolerance after a sweep deletion. |
| `sweep_history_timeout_seconds` | Maximum time to read build history. |
| `sweep_cold_crates` | Minimum compiled crates for a cold rebuild. |
| `sweep_message_path_widths` | Alert path widths. The first width is the default. |
| `sweep_message_limit` | Maximum length of a session alert. |
| `sweep_measurement_paths` | Maximum disk measurement paths in an alert. |
| `sweep_floor_skip` | Folder names excluded from target discovery. |
| `sweep_scan_workers` | Maximum concurrent target scans. |

Floor records and `floor.lock` use `tmp_sweep.state_dir()`.
Disk measurements and build history use `scripts/buildlog/store.py::root()`.

## hana_instances.conf

`scripts/hana_instances/hana_instances.py` reads these settings through `scripts/lib/conf.py` on each invocation.
`CONF_DIR` selects the configuration folder, including temporary test folders.
An exempt port still identifies a test Hana when the process has test labels or an agent environment.
Mac host and SSH settings remain in `mac_test.conf`.

| Key | Meaning |
| --- | --- |
| `exempt_ports` | User and demo Hana ports, separated by commas. |
| `test_max_hours` | Maximum age of a labelled test Hana. |
| `unlabelled_max_minutes` | Maximum age of a test Hana without labels. |
| `stop_grace_seconds` | Time between TERM and KILL. |
| `clone_max_hours` | Maximum idle age of a test clone. |


## scratch.conf

`scripts/lib/scratch.py` reads these settings through `scripts/lib/conf.py`.
`CONF_DIR` selects the configuration folder. Values retain the previous defaults.

| Key | Meaning |
| --- | --- |
| `holds_file` | File that records scratch holds. |
| `default_life_seconds` | Lifetime of a scratch folder without an explicit task. |
| `repo_depth` | Limits `repos()` scans, including searches for Cargo output and recovery state. Removal checks read every folder level. |
| `suffix_length` | Number of random characters in a scratch folder name. |
| `repo_skip` | Folder names excluded from repository scans and folder audit scans. |
| `record_lock_attempts` | Maximum attempts to lock a changing copy folder. |


## work_folder.conf

`scripts/lint/ended_work.py` reads this setting through `scripts/lib/conf.py` for each cleanup list.

| Key | Meaning |
| --- | --- |
| `keep_days` | Days that the cleanup keeps a work folder after its work ended. |


## hana_shot.conf

`scripts/hana_shot/hana_shot.py` reads these settings through `scripts/lib/conf.py`.
`CONF_DIR` selects the configuration folder. Values retain the previous defaults.

| Key | Meaning |
| --- | --- |
| `refused_port` | Port reserved for the user Hana. |
| `host` | Local address for BRP calls. |
| `call_timeout_seconds` | Maximum time for a BRP call. |
| `capture_timeout_seconds` | Maximum time for a screenshot capture. |
| `copy_timeout_seconds` | Maximum time to copy a screenshot. |
| `settle_seconds` | Maximum time for the camera to become stable. |
| `unchanged_frames` | Frames required when the camera does not move. |
| `window_frames` | Frames required after a window change. |
| `resend_seconds` | Maximum interval for a capture retry. |
| `setup_seconds` | Maximum time for a setup target to appear. |
| `ready_seconds` | Maximum time for the ready log line. |
| `warm_frame_ms` | Maximum frame time before a capture. |
| `warm_seconds` | Maximum time to wait for warm frames. |
| `black_maximum` | Maximum pixel value treated as a black capture. |
| `max_margin` | Maximum clear viewport fraction on each side. |
| `shot_directory_bytes` | Maximum retained screenshot bytes. |
| `max_age_seconds` | Maximum age of a retained screenshot. |
| `workers` | Maximum concurrent capture operations. |
| `remote_awake_seconds` | Maximum remote display wake time. |
| `local_awake_seconds` | Maximum local display wake time. |
| `minimum_frame_seconds` | Minimum delay between frame samples. |
| `default_frame_ms` | Frame time when diagnostics have no value. |
| `margin_probe` | Viewport margin change for a fit probe. |
| `selector_suggestions` | Maximum selector suggestions. |
| `git_timeout_seconds` | Maximum time for a Git identity query. |
| `git_status_seconds` | Maximum time to inspect uncommitted build paths. |
| `port_probe_seconds` | Maximum time for a port probe. |
| `poll_seconds` | Delay between process readiness checks. |
| `shutdown_call_seconds` | Maximum time for the shutdown BRP call. |
| `shutdown_seconds` | Maximum time to wait for a Hana exit. |
| `signal_grace_seconds` | Time after a shutdown signal. |
| `panic_context_lines` | Maximum lines per panic excerpt. |
| `panic_max_lines` | Maximum panic excerpt lines. |
| `dirty_path_limit` | Maximum dirty build paths in a label. |
| `fit_iterations` | Maximum iterations when measuring the current margin. |
| `default_margin` | Default clear viewport fraction on each side. |

## mac_test.conf

Controls Mac test offload and the `/build:mac` block command. It names the CI
repository, workflow, job and repository variable; bounds each `gh` call;
sets the default and maximum block lifetime; and sets the expiry-warning
window. Offload settings name the SSH host and connection and probe time
limits, the unreachable retry delay, the free-space and load limits, default
and repository size limits for each Mac mirror's build folder,
Linux-only packages, and Mac nextest exclusions. A repository needs a
`linux_only.<repo>` key, even when its value is empty, before tests can run on
the Mac. An empty `ci_repo` disables CI calls. `CONF_DIR` selects the fixture folder in tests.

`abandoned_session_minutes` sets the minimum age for removing abandoned compiler sessions before builds on the Mac.

`delete_build_output=off` in the settings file of a Mac target stops each deletion of build output that natedev starts there:
the trim after a run, the removal of abandoned compiler sessions, and the floor sweep. A file with no key keeps them on.
A floor sweep that a person starts on that Mac obeys the key too: it only lists.

The Mac floor sweep reads `sweep_floor_gib=150` from this file.
The value must meet `free_floor_gib`. A missing or lower floor refuses the pass.
`sweep_floor_roots` names `/tmp`, `~/rust`, and `~/.local/state/mac-test/mirror`.
Only marked build output and mirrors inside these roots are eligible.
The on-demand command and the future timer use `sweep.py --floor-only --host mac`.

## aws_target.conf

This file defines the AWS SSH builder target.
`enabled.mac=off` in `build_targets.conf` disables new Mac work.
`build_targets.conf` lists the active SSH targets.
Cloud gates use `enabled.claude-aws` in `build_targets.conf`.

`host=aws-build` names the Tailscale SSH host. `region` selects the AWS region.
The controller reads the instance ID from `deployment.json`.
`credentials_profile=build-scaler` names the user's AWS CLI profile. This file contains no credential.
An empty `ci_repo` disables GitHub calls.

`monthly_limit_usd` and `daily_limit_usd` are the user's spending limits. `aws_target.conf` holds each value on one line.
The AWS Budget must read `monthly_limit_usd`. Code must never raise either limit.
The maximum drain time comes from `drain_max_minutes`. No reserve sits below a limit: work runs until the count reaches the limit.
The fixed and hourly costs are estimates from the design's queue replay.

Cloud gates use `~/.claude/config/aws_target.conf` for the account money check, regardless of the checkout's `CONF_DIR`.
The route passes this path to the installed worker through `--settings`.
The worker uses this path for billing reads and ledger reservations.
The ledger guard also accepts this explicit path.
Tests set `HOME` to a private folder and place the account file at `.claude/config/aws_target.conf`.
Tests can also pass their own file through `--settings` or the `GateWorker` constructor.
Reports use the same account config path for money calculations.
The older builder's SSH eligibility guard retains its target settings.

The installed account file supplies these settings:

- Limits: `daily_limit_usd`, `monthly_limit_usd`, `limit_action`, and `accounting_zone`.
- Estimates: `fallback_usd_per_hour`, `fixed_usd_per_month`, `retained_storage_usd_per_month`, `root_storage_usd_per_month`, and `ipv4_usd_per_month`.
- Other estimates: `gp3_iops_usd_per_month`, `gp3_throughput_usd_per_month`, `instance_type`, `spot_max_usd_per_hour`, and `box_minimum_seconds`.
- Evidence keys include `price_refresh_seconds`, `price_max_age_seconds`, and `observation_max_age_seconds`.
- Cost Explorer keys include `cost_explorer_interval_seconds`, `cost_explorer_lookback_days`, `cost_explorer_watch_days`, `cost_explorer_read_usd`, `paid_calls.cost_explorer.daily_limit`, and `cost_explorer_request_retries`.
- Notice keys include `notification_recipient`, `notification_timeout_s`, `notification_retry_s`, and `notification_settings_read_attempts`.
- AWS access and tags: `credentials_profile`, `region`, `cost_explorer_tag_key`, and `cost_explorer_tag_value`.

The checkout retains its source, module selection, build settings, and settings from `cloud_gate.conf`.
These include `machines`, `test_machines`, `clone_url`, `lifetime_minutes`, and `module_time_limit_s`.
They also include `cap.trial` and `attempt_allowance_usd`.
Each machine entry gives its instance type, kind and vCPUs.
Add `off` as the fourth word to exclude the type from new launches.
The ledger still reads the kind and vCPUs of an off type.
The gate reads `needs.claude-aws.claude_commands` and `cap.claude-aws.claude_commands` from `build_targets.conf`.
Cargo-liner unit and merge tests use enabled.cargo-aws, lanes.cargo-aws.cargo-liner, needs.cargo-aws.cargo-liner and cap.cargo-aws.cargo-liner.
Hana routes read `needs.hana-gpu.*` and `cap.hana-gpu.*` from the same file.
If the live file lacks one of these keys, the reader uses the value from the tested checkout.
This also applies to `machines`, `test_machines`, and `cap.trial` in `cloud_gate.conf`.
If `CONF_DIR` selects a fixture file, any key without repository fallback must exist in that fixture.
An invalid live value also causes a refusal.
The gate increases its slow-history runtime estimate by `estimate_headroom_percent`.
If no plan fits in time, the gate checks again without headroom.
A capacity or API refusal in the first pass prevents the second pass.
The gate uses the checkout value when the installed file lacks this key.
It uses the cheapest live Spot offer within the cap.
List order breaks an exact price tie.
Test machine trials use `test_machines` and `cap.trial=1.00`.
They also include `log_push_s`, `result_poll_s`, `result_margin_s`, `launch_reply_tries`, `api_timeout_s`, `termination_timeout_s`, and `credential_file`.
The source pack upload uses the time left until the gate deadline, with `api_timeout_s` as the minimum.
`spot_quota_request_vcpus=136` requests capacity through `deploy.py quota-request`.
This covers four 32-vCPU gates and 8 more vCPUs.
The gate records its own bid and allowance in each reservation.
`attempt_allowance_usd` reserves non-compute costs before launch.
Admission includes every open reservation's allowance when bills exist.
Completed gates use bill rates for root storage and public IPv4 over their actual box hours.
They use the bill day's S3 costs divided by that day's gate launch count.
The ledger uses the gate day's bill, the newest earlier bill, or the oldest bill for earlier days.
Missing cost rows contribute zero.
The configured allowance supplies the cost when the bill has no needed rows.
Bill pricing corrects saved estimates that still include the older configured allowance.
The installed account limits decide whether that reservation fits.

The spending guard requires usable live spending settings through `ConfigRead.origin`.
A missing or malformed live limit refuses spending, even when committed history supplies a usable value.
The guard compares the counted cost with `daily_limit_usd` and `monthly_limit_usd` directly. The count includes the fixed costs of the day and the reserve of the run that starts.
Equality refuses deployment, starts and new admission. `limit_action=drain` rejects new work.
The AWS controller uses the AWS target switches in `build_targets.conf`.
Cloud gates still read account charges and enforce the spending caps.

`accounting_zone` selects day and month boundaries, including clock changes.
`price_refresh_seconds=3600` bounds reads from the injected price source.
`price_max_age_seconds=7200` expires recorded prices; expired or absent prices use `fallback_usd_per_hour`.
`observation_max_age_seconds=300` bounds instance state evidence for admission.
Gaps past this age incur running costs at the fallback price.
Stale latest evidence refuses admission.
`cost_explorer_interval_seconds=86400` schedules account billing reads.
`cost_explorer_watch_days=45` sets how many completed UTC days each scheduled billing read requests.
`cost_explorer_lookback_days=7` sets how long the guard requires equal counted reads for a completed UTC day.
The watch must cover at least the lookback.
`cost_explorer_read_usd=0.01` prices each API page.
The reader makes one scheduled query each day.
AWS charges USD 0.01 for each page of the answer.
The 45-day answer can take more than one page.
The ledger records the actual fee for each read.
`paid_calls.cost_explorer.daily_limit=24` caps the Cost Explorer reads in one UTC day, good or failed.
`cost_explorer_request_retries=1` limits retries for each Cost Explorer request.
Each page and retry counts separately.
The setup probe counts in the same cap.
The cap prevents more reads until 00:00 UTC on the next day.
Gate starts use the last good costs.
The read that reaches the cap sends one notice to the holder of the duty in `cost_explorer_change_recipient`.
A failed read starts a failure streak and sends one notice to the duty holder in `notification_recipient`.
If delivery fails, the next failed read retries the same notice.
A good read ends the failure streak.
`cost_explorer_change_recipient=aws-cost-changes` also routes notices about changes to settled amounts.

The hourly account refresh and the setup probe read Cost Explorer.
A gate start and a trial use the saved bills.
The reader requests daily `UnblendedCost` and `UsageQuantity` for the account, grouped by `USAGE_TYPE`.
It reads every page.
It excludes `Credit` and `Refund` records, so the amounts show usage before credits.
It uses no tag filter and needs no tag activation or deployment change.
`cost_explorer_tag_key=BuildTarget` and `cost_explorer_tag_value=aws-build` still supply the deployment tags.
The reader saves each day's account total, usage costs, usage quantities, units, provisional flag, and read time in `charges/<day>.json`.
The saved `excludes_credits` mark identifies usage bills.
A later scheduled read replaces the newest values, including zero amounts.
The file keeps earlier read times and amounts.
An old saved format without the account mark requires an immediate read.
An empty daily reply is an error for both callers.
The guard and gate cap adjust the total for full UTC days that qualify for the account amount.
The latest valid amount must be at least USD 0.01 before rounding.
Within the lookback, the last `cost_explorer_unchanged_reads` reads after the UTC day ends must report the same amount.
Reads less than `cost_explorer_interval_seconds` apart count once.
Outside the lookback, use the latest valid amount.
For an unbilled day, each box uses the newest positive billed Spot rate for its instance type.
The rate equals the type's daily Spot cost divided by its daily Spot hours.
The newest day for one type can differ from the newest day for another type.
A type without a positive billed Spot rate uses its saved `spot_max_usd_per_hour` bid.
The cap records each box's instance type, applied rate, and rate source.
`box_minimum_seconds` applies the minimum once per box, including boxes that cross UTC midnight.
The older builder's complete running intervals receive the same minimum before the code allocates their cost across days.
The cap reserves open boxes through their expiry and prices finished boxes through their recorded termination.
The cap replaces each attempt's flat allowance with the newest billed day's non-Spot cost, once per UTC day.
Bills remain UTC records.
The daily and monthly cap windows use `accounting_zone`.
The cap allocates timed compute costs and daily bill amounts to those windows.
Daily usage also sums spend intervals within the local day bounds, including query fees.
When no bill exists, the cap retains the configured attempt allowances and resource costs.
The cap reads the daily limit, monthly limit, and reserve from `aws_target.conf`.
The ledger adds each Cost Explorer page fee once.
Existing boxes use their saved start and end times and the instance types in `cloud-gate-launches.jsonl`.
A box without a saved instance type retains its bid rate.
No migration is required.
Reports use the saved AWS bill and label provisional days.
Bill rows and headlines use `provisional bill` for provisional readings and `bill` for final readings.
Reports show daily spending, limits, run counts, and compute, storage, and other costs.
The daily spend table shows bill days and estimate days after the newest bill day.
Historical reports omit estimate days after the report date.
The groups are gate compute at 32 CPU, compute at 16 CPU, storage, public IPv4, data transfer, and other.
Compute at 16 CPU includes gates and the older builder.
Unbilled days use the label `estimate`.
Spot compute includes the older Spot builder when it uses the same instance type.
The matrix splits each day's Spot cost by box seconds and divides the cost by finished runs on billed days.
Reports read local evidence without an AWS call or a coordination file.

`### AWS` shows a cost headline, daily spend, a cost matrix, a daily time trend, and notes.
`gate_type_window_days=14` sets the matrix and trend window; the trend ends with totals and median times for all shown days.
Each active peer report shows its last successful exchange and latest failure.
The report gives `buildlog sync` and `buildlog sync resume` actions when needed.
Target status separates confirmed results from claims retained for cleanup.

Positive numeric settings use the readable lower bound `# range: 0.001..`.
Zero-permitted settings retain `# range: 0..`. Whole-number settings retain their existing limits.

Deployment settings require the account inputs before preparation.
`deployment_profile` names the legacy administrator section for migration.
`credentials_profile` names the unattended scaler profile.
`admin_secret_file=~/.config/aws-build/admin.gpg` holds symmetric AES256 encrypted administrator credentials.
Run `deploy.py secrets` in a terminal to create or update it.
The command removes imported plain administrator credentials after encryption succeeds.
Deployment reads the passphrase once through `/dev/tty` and disables the GPG symmetric passphrase cache.
`stack_name`, `availability_zone`, `vpc_id`, and `subnet_id` select the deployment location.
`ami_id`, `ami_owner_id`, `nixos_release`, and `root_device_name` identify the official x86_64 NixOS image.
`notification_email_file` names a private file with one address for Budget notices.
The default path is `~/.config/aws-build/notification-email`.
Keep this file outside the public repository. Never put the address in a tracked file.
Only `prepare` and `apply` read the address file.
The `budget_notice_*_percent` keys set the notice thresholds.
`budget_stop_percent` sets the stop threshold. The live spending guard remains the primary limit.
`instance_type` and `spot_max_usd_per_hour` price the recorded builder hours in the cost history.
The saved `deployment.json` record identifies the stack, the Budget and the scaler user.
`prepare` and `apply --approve-resources` create or update the Budget foundation stack and the scaler key.
Run `scripts/lib/py scripts/aws_target/deploy.py up --approve-resources` to add the gate resources to the stack and deploy the gate stack in each gate region.
The builder is removed. Its compute resources are no longer in the template, and the `remove-builder` command is removed.
`down --approve-destroy` removes the whole stack, including the gate resources, then deletes the retained volume and Budget.
No removal command changes a tracked configuration value.
`preflight_max_age_s` limits preparation age. A completed foundation wait renews preparation for unchanged inputs.
The guard runs before each resource request. `deployment_timeout_s` bounds each deployment command.
`scaler_user_name` names the IAM user.
`scaler_key_check_attempts=12` bounds the identity checks after key creation.
`scaler_key_check_delay_s=5` allows IAM time to publish the key between checks.
The scaler stage keeps other credential profiles and writes the private file with mode `0600`.
It verifies the new key before deleting old keys. It deletes a new key that fails verification.
Cloud gates boot the official NixOS image that `ami_id` names, and fetch their tools at boot.
A saved gate image was measured and taken out of use: gates were no faster with it, and its snapshot cost 1.60 USD each month.
To inspect the saved image removal, run `scripts/lib/py scripts/aws_target/deploy.py remove-images`.
Without the flag, the command prints its plan and needs no credentials.
To remove the saved images, run `scripts/lib/py scripts/aws_target/deploy.py remove-images --approve-destroy`.
The command switches the live stack GateImage parameter to `ami_id` and keeps every other parameter and template definition.
The old image stays launchable until `gate-deployment.json` names the official image.
A second stack update then removes the old image permission.
Then the command deletes the saved gate image, its snapshot, and its cost row.
Last, it deletes the former builder image, its snapshot, and `image.json`.
A repeat after a partial removal continues from the live state. A repeat after a full removal changes nothing.
`aws_target.py serve` starts a tick at once.
`account_refresh_interval_seconds` sets the pause between ticks.
The service checks the AWS switches each second and ends the pause when AWS turns on.
`account_refresh_timeout_seconds` limits each tick process.
`remote.py serve` reads `interruption_poll_s` between remote checks.
The [runbook](../docs/plans/builds-aws-runbook.md) gives the deployment and activation steps.

`fixed_usd_per_month` includes retained storage, root storage, IPv4 and provisioned gp3 performance.
The corresponding component keys state each monthly estimate.
The guard uses the greater of the total and the component sum.
A priced resource inventory can increase that estimate before deployment.
Stopped instances continue to incur fixed costs.
After confirmed builder removal, an inventory with `builder_removed=true` stops applying the builder's configured fixed-cost floor.
The remaining inventory still prices gate resources.
A confirmed terminated builder does not accrue later estimated compute costs.

The target directory stores `cost-ledger.json` and `cost-ledger.lock`.
The ledger retains observations, prices, inventories, reconciliations, decisions and limit events.
New observations must confirm a lifecycle state.
An `unknown` observation raises `ObservationRejected` and changes no evidence.
Older `unknown` rows do not prevent accounting from later confirmed observations.
Each decision publishes current totals and current-day intervals.
Admission computes the current month and the complete periods needed by overlapping reconciliations.
Atomic publication preserves previous evidence when replacement fails.
A corrupt or unreadable ledger refuses spending and remains unchanged.
`notification_recipient` names the duty that receives spending limit notices.
`notification_timeout_s` bounds each delivery attempt.
`notification_settings_read_attempts=3` limits how many times the guard reads settings for a notice.
The guard reads again if the settings file changes before the send.
Each limit event stores a pending or delivered state.
The guard and a refused gate booking send pending events after releasing the ledger lock.
Each pending event stores its retry deadline and delivery owner.
`notification_retry_s=300` sets the minimum interval between delivery attempts.
A separate delivery lock prevents concurrent sends.
A later guard retries an unconfirmed delivery after its deadline with the same message key.
Confirmed delivery prevents further attempts.

`aws_target.py tick`, `start`, and `stop` serialize lifecycle actions under `controller.lock`.
`controller.json` retains instance evidence, action intent, capacity retry time, and the drain deadline.
`instance_type=m7a.4xlarge` selects the Spot price history.
`aws_timeout_s=30` bounds each AWS command. `snapshot_max_age_s=60` bounds queue evidence.
The controller reads only the saved admission snapshot and excludes rows that left for a local start.
`permission_ttl_s=90` bounds remote spending permission.
The controller transfers admission evidence through Tailscale SSH, separately from buildlog synchronization.
`remote_state_directory` stores the admission envelope, boot binding, idle evidence, and interruption record on the target.
The envelope identifies its version, target, purpose, instance generation, decision time, and expiry.
The runner requires a current allowed decision before shell evaluation and execution.
A new boot invalidates the previous permission until the controller publishes current evidence.
`interruption_poll_s=5` sets the IMDSv2 interruption interval. `imds_timeout_s=2` bounds each metadata request.
The remote agent records interruption before it signals active process groups.
The runner reports `aws_interrupted=<generation>` after interruption. The sender retains this evidence and the original queue time.
`idle_stop_minutes` controls the remote idle stop. `drain_max_minutes` bounds a controlled drain without resetting its deadline.
Confirmed stopping, stopped, or terminated evidence releases only unchanged claims captured for that target and generation.

Commands read the SSH, retry, storage, hold and claim settings from this file.
Block and claim settings use the same units as `mac_test.conf`.
`free_floor_gib` uses GiB.

Configured SSH targets use `~/.local/state/build-targets/<target>/` for claims, locks, blocks and retry records.
The Mac retains `~/.local/state/mac-test/` and its existing fixture overrides.
Checkout tests set a temporary `HOME` for other targets and put `build_targets.conf` under `CONF_DIR`.
`mac_test.py <command> --target <name>` selects a configured SSH target.
Explicit target status reads local records without probes or cleanup.

Repository claims use the normalized origin identity from memory admission.
Local clones and linked worktrees use the source repository identity.
The readable name remains the source directory name from `sweep.repo_name`.
The origin name does not change legacy Mac mirror or claim paths.
Origins with the same repository name take turns on the Mac.
Each SSH target permits one claim per repository.
Mac and mac-linux work share this limit.
Cleanup uses the saved mirror for each old numbered claim.
Takeover retries require cleanup until the owner releases the claim.
Another worktree of the same repository can take over a lost run.
The configured platform selects the mirror layout.

## build_targets.conf

`repositories` lists the repositories we build or test ourselves. Separate the repository names with spaces.

`enabled.<target>` controls new work on one target.
`lanes.<target>.<repository>` sets the concurrent run limit.
A missing lane or zero disables new work for that repository.
Each lane is 0 or a positive whole number.
The native Mac lanes, for each macOS target, and the Mac Linux lane accept zero or one.
The Mac Linux lane and native Mac lane use separate claims.
`lanes.natedev.hana.gpu_tests` limits the local Hana test steps.
`lanes.exempt_unit` holds the staff ID, the current session ID or the unique name of one unit that can exceed a positive local run limit.
A gate counts as a landing test only when a land of this unit started it.
A value that matches no staff row, a name that matches more than one row, or a staff file that exists and is unreadable gives no exempt unit and one configuration warning. The warning names the file, the key, the value, the cause and the command that shows the rows. Builds and gates continue. A machine with no staff file, such as an AWS gate host, has no exempt unit and no warning.
Active claims can report completion after a switch or a lane turns off.

`targets` lists active targets in routing order. The AWS target remains inactive before the user gate.
With two macOS targets, this order places only the runs that can use either Mac. A step that needs macOS uses `mac`, else the first macOS target.
Each SSH target names its platform and settings file.
Natedev reads the SSH host from each active target's settings file before each record exchange.

`gpu_test_filter` selects the Hana nextest groups `gpu` and names that start with `gpu-`.
The Hana gpu-gate wrapper uses the same rule.
`gpu_test_targets` lists the targets that Verify can use with `--gpu-tests only`.
Verify keeps the routing order from `targets`. Separate entries with spaces.

`enabled.<machine>` is the one switch for a machine. Off: the queue sends it no work, and no watch sends a message about it. On: a machine that does not answer is an error, and the machine watch reports it.
The allowed values are `on` and `off`.
The default is `on`.
`off` stops a new push only. A push that was already sent can repeat until its alert clears.
The machine watch ignores keys for machines outside its target list.

`unreachable_wait_seconds` is one value for every machine that the queue sends a run to.
A run on a machine that does not answer for this many seconds ends as failed with the reason `unreachable`.
The `mac-linux` route, the AWS route and the offload route read it. Every SSH build target on the offload route sets the SSH
keepalive count from it: a routed command ends as lost after this many seconds with no answer.
The allowed whole numbers are 1 through 86400.
On AWS the wait starts when the box launches, so it includes EC2 start and boot.
A value below the boot time ends every AWS box before its first log.
An AWS run assigned by the queue then fails. An AWS run with no assignment runs again on natedev.
A paired AWS trial pauses its log while it measures, so the AWS route does not apply the wait to it.

`sync.hosts.<target>` lists host directory names for synchronized records.
This mapping supplies all allowed host names, including recorder health aliases.
The Mac mapping includes its explicit legacy host aliases, including `macbook`.
The AWS mapping permits `aws-build` records without activating the AWS target.
`sync.connect_timeout_s`, `sync.reach_timeout_s`, and `sync.rsync_timeout_s` set sync time limits in seconds.
Each exchange reads these settings again.
Vault transfers use the same configured SSH connection timeout.

`vault.lock_retries` sets the extra tries after a busy vault index lock.
The default is 5; the allowed whole numbers are 0 through 10.
`vault.lock_retry_delay_s` sets the seconds between these tries.
The default is 3; the allowed range is 0 through 5.
Each vault transfer reads both settings again.
The default retry delays add at most 15 seconds.
The maximum retry delays add 50 seconds: ten retries at five seconds each.
An exhausted retry returns the `vault_locked` cause.
The outage state saves the error text in `vault_pull.json` as `outage.detail`.

Each peer retains its own status in `sync-peers/<encoded-peer>.json`.
`sync.json` retains the status of one Mac for existing readers: `mac`, else the first macOS target.
A failed peer does not prevent another peer's exchange.
The pause setting prevents exchanges with every peer.
Transfers exclude admission and pending state directories.
Each configured peer supplies only its own host folders.
The `BUILDLOG_PEER` override retains the legacy transfer of all other synchronized host folders.
Rsync replaces complete files and preserves this host's append files.

## memory_feed.conf

`scripts/build_queue/memory_feed.py` reads these settings through `scripts/lib/conf.py` when the service starts.
`CONF_DIR` selects another configuration folder.

| Key | Value | Use |
| --- | --- | --- |
| `output_folder` | `~/.local/share/review-links/h7uj5c` | Publish `memory_live.html` and `memory.json` in this folder. |
| `interval_seconds` | `3` | Set the interval between readings and the page refresh interval. |
| `history_days` | `7` | Show this many days of build history and top costs; at least `top_cost_recent_days`. |
| `swap_rows` | `6` | Show this many of the largest swap users; one line sums the rest. |
| `report_refresh_seconds` | `300` | Refresh the history charts, top costs, and Scheduled runs after this many seconds. Also bound each Scheduled runs systemctl and journalctl call. |
| `remote_memory_light` / `remote_memory_dark` | `#626a78` / `#a0a8b6` | Color memory bars that do not count against natedev. |
| `machine_natedev_light` / `machine_natedev_dark` | `#6243a6` / `#bba0ef` | Color the natedev name. |
| `machine_mac_light` / `machine_mac_dark` | `#526b13` / `#b5ca72` | Color the mac and mac-linux names. |
| `machine_aws_light` / `machine_aws_dark` | `#855126` / `#dbaa7d` | Color the aws and hana-gpu names. |

Configuration values use six hexadecimal digits without `#`.
The text colors exceed 4.5:1 contrast against both backgrounds in their theme.

The service publishes the repository page with an atomic write at each start.
The service retains the last successful reading when the admission service does not answer.

## screen_record.conf

`recording.max_bytes` sets the ffmpeg file cap and the size that marks a clip as capped.
`retention.max_directory_bytes` sets the size limit for stored clips before recording.
`scan.dark_level` sets the exclusive upper bound for a dark pixel.
`scan.min_drop` sets the minimum decrease in gray value from each adjacent frame.
`scan.min_lost_pixels` sets the minimum number of lost pixels in one row that marks a frame for replacement.

## shot_report.conf

`transcripts.parallel_scan_bytes` sets the total file size above which a transcript scan uses parallel workers.
The scan runs in series if the setting is unusable.

## style_ledger.conf

`write.lock_attempts` sets the maximum number of attempts when ledger rows change before the write lock.

## test_times.conf

`slow_test_s` sets the minimum gate test time retained in the build log.
`nextest_slow_test_s` sets the recording threshold for nextest rows.
Failed tests, errors, and unexpected successes remain in the log at every duration.
`slowest.claude_commands.runs` limits the runs used to rank each gate module.
`slowest.claude_commands.showrunner` holds the staff ID or the name of the showrunner whose checkout supplies the gate history.
`slowest.claude_commands.aws_checkout` selects the checkout for `top --host aws`.
`slowest.nextest.max_age_days` limits the age of runs in the rankings.
`module_cost.max_output_replay_bytes` limits the bytes replayed from each module cost output stream.
Callers read these settings through `scripts/lib/conf.py` at each use.
`CONF_DIR` selects a fixture folder for tests.

## direct.conf

The `/unit:direct` tuning file: the convergence limits — how many automatic
fix rounds one phase runs before the gate remarks on how it is going — plus
the progress-report interval. `min_repair_budget` is the floor every phase gets
regardless of finding count (3);
`repair_rounds_per_finding` scales the budget above that floor from the first
round's gating count (0.5, so 8 findings buy 4 rounds); `runaway_rounds` is the
hard ceiling (5). The rest bound the other patterns worth reporting:
`max_fix_attempts`, `max_reopens`, `stalled_rounds`,
`max_consecutive_same_kind_passes`, `max_review_cancellations`.
Set `stalled_rounds` to at least 2. The stall check uses the last two charged rounds.

**None of these stops a phase.** `findings.py gate` answers `converged` or
`dispatch` and nothing else; a limit that trips names itself in the verdict's
`advisory` string and the round dispatches anyway. They decide when the main
agent says something, not when it halts — the decision to stop is the user's,
made from what gets reported.

`unit_progress_interval_seconds` sets the Codex poll timeout, per
`<CodexDispatchWait/>` in `docs/direct/codex_dispatch_wait.md`; Codex requires a positive
integer. It is 3600, one hour (user, 2026-10-10). Unit reports come only when
someone asks (2026-10-19): no notifier instance or timer sends them.

`scripts/direct/findings.py` reads values at use, so an edit applies to the
next read with nothing to restart. No limit has a compiled default. A missing
or invalid value warns and uses the newest valid committed value; without a
usable revision, `findings.py` lists the problems and exits 2 before running
the command. `CONF_DIR` selects the fixture folder in tests.

The test environment policy has three keys:

- `verify_result_env_names` names exported values that change test results.
  The default names are `NO_COLOR`, `CLICOLOR`, `CLICOLOR_FORCE`, `FORCE_COLOR`, `CI`, `TZ`, and `LANG`.
  The locale names are `LC_ALL`, `LC_COLLATE`, `LC_CTYPE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`, and `LC_TIME`.
  The list also includes `LC_ADDRESS`, `LC_IDENTIFICATION`, `LC_MEASUREMENT`, `LC_NAME`, `LC_PAPER`, and `LC_TELEPHONE`.
- `verify_result_env_prefixes` selects exported values by prefix.
  The default prefixes are `HANA_`, `WGPU_`, `BEVY_`, `INSTA_`, and `TRACE_`.
  `LC_TERMINAL` and `LC_TERMINAL_VERSION` do not enter the key.
- `verify_test_fixed_env` sets terminal values for each test, including the test step of `final`.
  The defaults are `TERM=xterm-256color`, `COLORTERM=truecolor`, `TERM_PROGRAM=verify`, `COLUMNS=80`, and `LINES=24`.

`scripts/direct/result_environment.py` reads these keys through `conf.read` at use.
The existing feature reader supplies the policy to Bash without another Python start.
Test verdict keys include selected values and configured fixed values.
Unset values differ from empty values.
The new inputs do not change build keys or other command keys.
Mac and SSH nextest runs receive the same values, including copy runs.

## user_zone.conf

The zone every time shown to the user is written in: `zone=<IANA zone name>`,
such as `zone=America/New_York`. Reports, tables, alerts and the commands in
skills read it through `scripts/lib/user_zone.py`, so changing the zone is this
one line, and it applies to the next report with nothing to restart. The label
beside a time (EDT, EST) comes from the zone. With no file, or no `zone=` line,
the zone is America/New_York; a name that is not a zone is refused, with this
file named.

- Python imports `user_zone()`, `user_zone_name()` or `zone_label()` from the
  script.
- Shell and skill text run it for the name:
  `TZ="$(~/.claude/scripts/lib/py ~/.claude/scripts/lib/user_zone.py)" date '+%H:%M %Z'`.
- `USER_ZONE` in the environment wins over the file. Tests whose expected
  output is in one zone pin it this way.
- `/zone <place>` changes it on both machines and tells every session; a bare
  `/zone` shows it. The status line reads the file in `statusline.sh`.

The zone reader ignores a production document's old `User zone` line.
A time stored without an offset keeps its original zone.

## watcher_logs.conf

`events_log_max_mib` sets the maximum size of the `events.log` files of `hanadocs-prioritize` and `claude-to-codex-sync`.
`scripts/lib/trim_log.py` reads the key at the start of each locked run.
It keeps the newest whole lines of a larger file, at most half of the limit.

## statusline.conf

Colors for each role and account in the status line, plus usage-level colors
and thresholds for context tokens used and quota percentages left. Role keys are
`role.showrunner`, `role.unit-director`, `role.producer` and `role.worker`.
Unassigned sessions have no key and show as plain text.
`counts.adhoc_items` sets the color of the adhoc count and label in the Review row.
`scripts/statusline/statusline.sh` passes it to `statusline.jq` on each refresh;
an edit applies on the next refresh. A missing or bad entry leaves that piece
uncolored. Colors use a hex value (`#a379fd`), ANSI names (`cyan`, `bright-magenta`, and so on) or the
named 256-color entries `orange`, `purple`, `pink`, `teal`, `brown` and `mauve`.
`/new_account` adds the new Claude account's `account.` line.

## cargo-fmt-exclusions.json

List of crate names to exclude from `cargo fmt` checks. Used when running formatting on external/third-party crates where we don't want to modify their style.

## mcp.json

MCP server definitions for reference when setting up Claude Code on a new machine. Copy these entries into `~/.claude.json` under the `mcpServers` key.

## orphans.conf

`corpus.max_file_bytes` sets the largest file that `/orphans` reads for references.
The command reads this setting at the start of each scan.

## transcript_guard.conf

`enabled` turns the conversation file guard hook (List 922, `scripts/hooks/transcript_guard.py`) on or off. The default is `on`.
The hook reads it only when it refuses a call. A value other than `off` keeps the guard on.
The two `settings.json` deny rules for Write and Edit on conversation files are outside this switch.

## orphans_expected.json

Files that the `/orphans` command should ignore when checking for unreferenced scripts and configs. Lists scripts and config files that are intentionally not referenced by any command.

## dev_shell.conf

A test step outside a nix shell adds the flake development shell's program folders to the end of `PATH` (`scripts/lib/dev_shell.py`).
`selector` names the `devShells` output, `cache` gives the cache folder relative to the home folder, and `timeout_s` bounds one evaluation.

## production.conf

The production launch scripts read these settings through the shared reader at use.
Smoke launches read `host` and `refused_port` from `hana_shot.conf`.
Mac runs read `connect_timeout_s` from `mac_test.conf` and round it up for SSH.
`CONF_DIR` selects another configuration folder.

| Key | Default | Use |
| --- | --- | --- |
| `mac_run_hold_seconds` | `60` | Default time for the main Hana run. |
| `mac_run_host` | `natemccoy@mac` | SSH destination for the Mac run. |
| `mac_run_port` | `15710` | BRP port for the Mac run, from 1 through 65535. |
| `unit_port_first` | `15720` | First BRP port for Hana units, from 1 through 65535. It must be at most `unit_port_last`. |
| `unit_port_last` | `15789` | Last BRP port for Hana units, from 1 through 65535. |
| `mac_run_log` | `/tmp/mac_run_hana.log` | Remote log for the main Hana run. |
| `mac_run_launch` | `/tmp/mac_run_hana.command` | Remote Terminal command for the Mac run. |
| `mac_run_status` | `/tmp/mac_run_hana.status` | Remote exit record for the Mac run. |
| `mac_run_example_seconds` | `20` | Time for each demo example. |
| `mac_run_deployment_target` | `14.0` | Minimum macOS version for the test build. |
| `mac_run_status_grace_seconds` | `60` | Extra time to wait for the exit record. |
| `mac_run_poll_seconds` | `1` | Delay between exit record checks. |
| `mac_run_log_lines` | `20` | Maximum main log lines after an early exit. |
| `mac_run_example_log_lines` | `10` | Maximum example log lines after an early exit. |
| `mac_run_bundle` | `/tmp/mac_run.bundle` | Remote Git bundle for the Mac run. |
| `mac_run_example_log_prefix` | `/tmp/mac_run_` | Remote log prefix for each demo example. |
| `mac_run_source` | `~/rust/hana` | Remote repository for the scratch clone. |
| `mac_run_examples` | `hana_diegetic typography;hana_diegetic units;hana_diegetic widgets;hana_diegetic diegetic_text_stress;hana_conduit playground;hana_lagrange showcase fit_overlay;hana_liminal all_modes;hana_valence staggered_unfold;hana_mimesis_tools show_beam` | Demo examples separated by semicolons. Each entry names a crate, example, and optional feature. |
| `smoke_port` | `15790` | Default BRP port for a smoke launch, from 1 through 65535. |
| `smoke_ready_seconds` | `300` | Maximum time for BRP readiness. |
| `smoke_exit_seconds` | `30` | Maximum time for a graceful exit. |
| `smoke_connect_seconds` | `1` | Maximum time to connect to BRP. |
| `smoke_call_seconds` | `5` | Maximum time for a BRP request. |
| `smoke_signal_grace_seconds` | `2` | Delay after the termination signal. |
| `smoke_poll_seconds` | `1` | Delay between readiness and exit checks. |

### AWS box setup inputs

`deploy.py up` reads these inputs at use.

| Key | Default | Reason |
| --- | --- | --- |
| `admin_secret_file` | `~/.config/aws-build/admin.gpg` | Encrypt AWS administrator keys and Tailscale OAuth values together with mode `0600`. |
| `tailscale_key_expiry_s` | `300` | Expire an unused single-use join key after five minutes. |
| `nixos_configuration_directory` | `/etc/nixos` | Read the reviewed box configuration from a clean `main` checkout. |
| `box_setup_timeout_s` | `3600` | Bound each setup command and the idle shutdown hold. |
| `box_check_attempts` | `60` | Bound SSM and SSH recovery checks. |
| `box_check_delay_s` | `5` | Allow registration and Tailscale restarts between checks. |

The OAuth JSON contains `client_id` and `client_secret`.
`config/aws-build-tailscale.json` holds only the public box access rules and source device names.
The helper prints policy changes and preserves unrelated rules.

`idle_stop_margin_s=120` allows two extra minutes for the box to finish its idle stop.
The range is 0 through 600 seconds.
The routing proof writes its crate from `scripts/aws_target/routing_proof.py` into a Git repository in a scratch folder.
The folder uses task `gate:aws-routing-proof`.
The next `up` removes a folder left by a dead run.
Its `default` development shell uses the host tools.

Only the Cargo test box reads `cargo_test.debug_info` in `cloud_gate.conf`.
The default `off` sets `CARGO_PROFILE_DEV_DEBUG=0` for nextest.
Set `on` to keep the project profile.

Paired trials use the installed scaler service and the existing `cloud_gate.conf` settings.
Run `python3 -m scripts.aws_target.aws_trial --base <ref> --changed <ref> --modules <folder>/<file.py> --rounds 3`.
Both refs must exist in pushed public history for `~/.claude`.
Each module uses one box for all rounds.
All module boxes run concurrently.
Each box first runs base and changed once in separate processes without measurements.
These warm-up runs use the same process isolation as measured runs.
The result rows and medians exclude the warm-up runs.
The default remains three measured rounds.
The reserved box lifetime includes both warm-up runs and all measured rounds.
The guest divides the available time across warm-up runs and measured rounds.
Odd rounds run base first; even rounds run changed first.
The command reserves the full trial cost before it permits any launch.
A refused launch never uses a local runner.

Stdout contains JSON lines: each run, each module summary, and the final cost.
Progress goes to stderr.
The final line has `total_cost_usd`, `cost_basis: "estimate"`, and `cleanup_complete`.
The estimate uses each box's rate, minimum billed seconds, lifetime, allowance, and new bill-query fees.
Unconfirmed cleanup uses the reserved lifetime and returns a nonzero status.
The paired trial adds no settings.

The paired trial replaces the size/start trials.

The setup checks compare plain tool commands on both hosts.
These stages need no other source repository.
`deploy.py up` stores routing activation in `~/.local/state/build-targets/aws/routing.json`.
The controller and sender read this record for activation.
The command edits no tracked file.

### Cloud gate regions

`enabled.claude-aws` in `build_targets.conf` controls cloud gates.
With the scaler off, eligible gate jobs and targeted tests can use natedev.
`enabled.hana-gpu` controls the Hana GPU route for pinned runs and for runs with no pin.
`hana_gpu_repository` sets the repository that can use `hana-gpu`.
A pinned run can send any step kind there. A run with no pin can send its check steps (List 132).
The route accepts workspace tests and tests selected by package, target, or name.
`regions` and `spot_candidate_regions` in `cloud_gate.conf` list the same 11 US and EU regions.
The first region must match the home region in `aws_target.conf`.
The list must contain at least one region and must not repeat a region.
The list can include other regions that the account policy permits.
Each gate tries its types, regions and zones in order of expected USD per run.
`region_transfer_usd` sets the transfer USD per gate for a far region.
`unmeasured_region_extra_seconds` adds seconds to the borrowed box time of a region without its own runs.
Capacity refusals and unsupported types select the next variant.
After all regions refuse, a normal gate can use natedev.
All regions use the same daily and monthly spend caps.

`hana_gpu_runs_per_region` limits concurrent Hana GPU runs in each region. The default is one.
`lanes.hana-gpu.hana` in `build_targets.conf` limits all Hana work on that target.
The queue applies the regional limit to Hana GPU runs with `--region`.
The Hana lane needs a CPU machine and has a Spot cap of 0.25 USD per hour.
The Hana GPU test lane needs a GPU machine and has the same cap.
A GPU test counts in both lanes.
The cap and kind use the `cap` and `needs` keys beside each lane.
`hana_cpu_spot_max_usd_per_hour` and `hana_gpu_spot_max_usd_per_hour` set caps for individual types.
When a map is present, the lane uses only types in the map and applies the lower cap.
If no enabled type is in the map, the lane refuses the run. Without a map, the lane cap applies to all types.
The config retains `hana_gpu_instance_types` with the previous route settings. The lane reads `test_machines`.

`deploy.py up --workload gates --approve-resources` updates the home stack and the regional gate stack.
The home stack keeps the bucket and the global instance profile.
The regional stack uses the default VPC and contains only gate network, launch, policy, and expiry resources.
The deployment resolves the pinned image by its Name and owner in each region.
It copies the image when the region has no matching image.
No per-region image setting is required.
All boxes use signed links to the home bucket.
`gpu_size_trial.transfer_usd_per_gb` estimates GPU bundle download costs outside the `aws_target.conf` region.
The run record uses the uploaded closure and payload sizes to estimate one bundle download per run.
One GB equals 1,000,000,000 bytes.

`deploy.py prices` prints region, type, zone, and Spot price without resource identities.
The command includes configured types and the r7a.8xlarge, m8a.8xlarge, and c8a.8xlarge candidates.
`down` removes regional stacks and copied images.
`remove-images` changes the home image and keeps regional stacks and copied images.

The gate uses `gate` and `test-affected` as step names.
`gate.py --affected` requires the prepared handoff from `copies.py run`.
It runs the affected modules in that copy.
`build_steps.conf` defines `names.gate`, `names.test-affected`, and `prose.gate`.
`build_admission.conf` defines `program_first_peak_gib.gate` and `program_first_peak_gib.test-affected`.
It also defines `peak_hold_seconds.gate` and `peak_hold_seconds.test-affected`.

## AWS Python gates

`style_reader.cargo_style_commit` names the full cargo-liner commit for cargo-style and its ticket extension.
The style unit changes the key in the same commit as its Python part.
Commit a change of the key before you start a test run directly. `copies.py run` makes that commit itself.

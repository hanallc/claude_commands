# Model registry

Codex code reviews use the unit's persistent `review` and `review2` workers through `assign.sh --role review`.
Pool maintenance paths do not dispatch new reviews.

## What it is

Agent launchers resolve their family, model, effort, and service tier from `config/models.conf`.
Python uses `scripts/lib/models_registry.py`. Bash uses `scripts/agents/models_config.sh`.
Consumers include unit workers, production unit directors and CLI aliases.
The registry gives each task one source for its launch settings.
`/default_models` uses the role names in `config/models.conf` to change families, models, efforts, and tiers.

## How it works

### Registry schema

`config/models.conf` stores role profiles, role settings, and model catalogs.

Use `role` for a default, `role.name` for a named instance, and `worker.staff-id` for a staff worker.
Encode each name component. Use one literal slash between a namesake unit's parent and name.
Use one or two `family:model:effort` entries in each model row.
Separate entries with a comma and use each family once. The first entry is active.
An empty effort uses the native client default.
A family switch puts the saved entry for that family first.
A switch with a new model keeps the old entry for the other family.

Use the same keys in `[compact_windows]` for Claude and in `[service_tiers]` for Codex.
The resolver checks the named row, then the role default.
`[code_mode]` has one row for `unit` and one row for `showrunner`, with the value `true` or `false`.
Code Mode is the default: a missing row gives Code Mode, and only `false` turns it off.
`code_mode.role_setting()` reads it at each new start, restart, resume and account move of a unit or showrunner on Claude.
A cast, a promote and a demote keep the mode of their conversation.
For a worker, it checks the staff ID, the kind, then the worker default.
The worker kinds are implement, test, fix, and review.
With no tier row, Codex uses its native setting.

The Accounts Roles editor writes the role window through the shared registry writer.
The editor rejects malformed section headers and invalid window rows before it writes.
The new value takes effect at the next session start.
`scripts/lib/autocompact.py` validates a token count from 100k to 1M.
A valid count adds `--autocompact <tokens>` to the launch.
Shell reviews use the worker key from the launch configuration.
A Herdr resume by session ID uses the registered role unless the caller supplies `--autocompact`.
An explicit Herdr resume reads one launch configuration from the target environment after direnv.
It uses that configuration for the model and role window.
When a launch already has its model and the registry read fails, the launcher reports one anomaly.
The launch keeps the supplied model and omits the configured window option.
A unit session's record from `add_unit --autocompact` takes precedence over the unit key.
A readable unit record still applies when the registry is unreadable.
The value `auto` or an absent key leaves the window to Claude.
An invalid role key or an invalid value for the launched role prints one `anomaly:` line.
An invalid role value leaves the window to Claude.

```ini
[roles]
producer=claude:fable:medium, codex:astra:medium
showrunner=claude:opus:high, codex:sol:high
unit=claude:opus:medium
message_review.reviewer=claude:opus:medium
worker=codex:sol:high, claude:opus:high
designer=codex:astra:xhigh
design_reviewer=codex:astra:xhigh

[compact_windows]
producer=383000
showrunner=283800
unit=283800

[code_mode]
unit=true
showrunner=true

[service_tiers]
worker.test=flex
```

`message_review.reviewer` sets the model and effort for message review.
Without the row, the message reviewer uses Opus at medium effort.

In `cli.conf`, `<tool>.family` selects the active family for each tool with model rows.

The `claude_account` launch option selects the Claude account for a task.
Use `claude_account.<subtask>` for a task override.
The default is `workers`. A `caller` task uses the caller's account.

The resolver uses internal task IDs. Saved launcher commands keep their original arguments.
The command accepts the role names in the first column.
New pass records and agent files use these settings names.
The history report calls `recorded_role_name` to group old and current names for each role.
The report leaves old records and unknown names unchanged.

| Role or tool | Internal task ID |
| --- | --- |
| `producer` | `producer_defaults.model` |
| `showrunner` | `production.showrunner` |
| `unit` | `production.director` |
| `worker.implement` | `direct.impl` |
| `worker.test`, `worker.fix`, `worker.review` | `direct.test`, `direct.fix`, `direct.review` |
| `designer`, `design_reviewer` | `design_roles.designer`, `design_roles.reviewer` |
| `cli.merge_branch`, `cli.interactive`, `message_review.reviewer` | Same as the public name |

`[codex.agents]` and `[codex.families]` come from catalog synchronization.
Family aliases such as `sol` resolve to a concrete model from `[codex.families]`.
The Claude catalog and family aliases are hand-maintained. Each `[claude.families]` value is the family word itself (`fable=fable`).
A Claude launch turns that word into the newest model of the family; see [Claude family resolution](#claude-family-resolution).

### Registry publication

`store_registry(registry, before, after, description, *, additive_catalog=False)` owns every registry publication.
It first writes the changed rows live: it replays them against the latest text under an exclusive writer lock.
It preserves unrelated edits, file mode, comments, and spacing.
The live write never waits for the main push lock, so the new value is in effect at once.
Publication follows the write. While a merge holds a `showrunner-merge-*.lock`, the save returns `DEFERRED` and does not publish: the merge push adds the rows to main.
A failed publication keeps the rows live and fails with `the rows are live; main does not have them yet`.
The notes timer then publishes them through `publish_pending`.
It returns the live text after publication. The `store` command builds `configuration_shell` from that text without a second read.

Publication applies only to the real registry under the Git root of `~/.claude`.
`MODELS_CONFIG_PUBLISH=0` disables publication.
Other paths use local atomic replacement through `atomic_file.write_text_atomic`.
The shared writer fetches origin and checks fast-forward safety with a temporary index.
`models_registry._fetch(repo, branch)` fetches `+refs/heads/<branch>:refs/remotes/origin/<branch>` and reads that ref, never `FETCH_HEAD`.
Every fetch in the checkout writes `FETCH_HEAD`, so another fetch between the fetch and the read cannot change the target.
With `fetch.prune=true`, this one-ref refspec prunes no other `origin/*` ref.
Main publication takes the [shared main push lock](repair-rounds.md#shared-main-push-lock), after the live write, before the registry writer lock.
The hold covers fetch, row replay, commit, push retries, and local reconciliation.
Other target branches retain only the registry writer lock.
An isolated index and `commit-tree` make a commit containing only `config/models.conf`.
Its subject is `config(models): <description>`.
Temporary index folders use the `models-index-` and `models-ff-index-` prefixes.
The commit goes only onto origin/main. A checkout with local commits that origin does not have refuses publication, so a push never carries another commit.
The writer stages, commits, stashes, resets, or rebases no other path.

A rejected push fetches and replays the same row changes, for at most three attempts.
Repeating an interrupted edit publishes all pending local rows, even when the requested value already matches. Recovery recognizes an accepted push without another commit.
Pending rows replay onto the fetched registry, so a registry commit from another writer does not block them.

`MODELS_CONFIG_PUBLISH=later` writes the shared registry live and skips the publication.
It never waits for main, so a landing that holds main never delays the caller.
The quota alert's `edit_registry` uses this mode for its role routing.
`sync_codex_catalog.sh` uses it on Linux; the Mac runs no notes timer and publishes its catalog rows in place.
`publish_pending(registry, *, leave_to_merge=False)` commits and pushes the rows that HEAD does not have.
It returns `False` at once when another process holds the main push lock.
With `leave_to_merge`, it also returns `False` while a merge runs; the notes timer passes it.
Each quota part of the notes timer calls it through `live_settings.publish_waiting()`.
Exhaustion reports that the file is edited but not shared.
Local integration uses fast-forward only.
A successful push with failed local reconciliation reports both facts.
Catalog publication adds models and efforts and advances family targets.
It never deletes catalog rows or moves family targets backwards.

### Profile owners and conditional edits

`registry_rows.encode_component` encodes one name for a role key.
It keeps ASCII letters, digits, `-` and `_`. It writes each other UTF-8 byte as uppercase `%HH`.
`decode_component` refuses a malformed or noncanonical name. `parse_role_key` refuses an unknown role or setting.

A `ProfileOwner` names the target of a profile read or edit.

| Owner | Target |
| --- | --- |
| `RoleDefaultOwner` | The default row of a role |
| `AdHocProfileOwner` | A named designer or reviewer |
| `EnrolledProfileOwner` | A staff member, with its staff ID and parent |
| `ProspectiveUnitOwner` | A unit that has no staff row yet, with its parent and launch intent |

`resolve_profile_owner(role, selector, record)` finds the owner in the staff record.
`prospective_unit_owner` supplies the owner before a unit's first start.
`resolve_owned_profile(owner, snapshot)` reads the settings of that owner.
A live unit reads `unit.<parent>/<name>` first, then `unit.<name>` when the name is unique, then `unit`.

`prepare_profile_edit` saves the expected rows and owner with the change.
`apply_profile_edit` checks them again under the registry lock. A changed row or owner refuses the edit.
`prepare_group_profile_edit` and `apply_group_profile_edit` check the expected rows in the same way for role defaults.

### Pilot profile rows

A test unit can start with its own profile: `add_unit.py --production <test parent> <unit> --profile <family:model:effort> --account <number>`.
Only a prospective unit under a test parent can publish a pilot row. `models_registry.publish_pilot_profile` refuses a live parent.
The first start requires an absent override. A unique unit name uses the key `unit.<name>`.
A test unit that shares its name with a live unit gets a separate test key, so the live unit never reads the pilot row.
The start saves a launch intent with the rows it expects. Publication replays the row only when those rows still match, then commits only `config/models.conf` to main.
The start fills `profile_commit` in the launch intent from the publication receipt (`add_unit.read_pilot_approval`). While a merge holds main, publication is pending, and the same start command is run again.
`add_unit.py --pilot-assignment reserve|worker-result|acknowledge` ties one parent task to one worker dispatch. The parent accepts the result only when the parent assignment ID and the dispatch ID match. The receipts stay inside the test unit checkout.
Retire of the test unit removes its row from main (`config(models): remove retired test model rows`).

### Proof of the program switch

Pilot run 3 (Lists 2451 and 2452, December 22 and 23) moved test members between Claude and Codex on natedev.
Each of the four roles passed in both directions.

| Role | Claude to Codex | Codex to Claude |
| --- | --- | --- |
| Producer | Switch 1: 41 s | Switch 4: 22 s; switch 9, a second producer: 36 s |
| Showrunner | Switch 2: 27 s | Switch 5: 25 s |
| Unit director | Switch 8: 27 s | Switch 7: 29 s |
| Worker | Switch 6: 46 s | Switch 3: 17 s |

- The staff ID, the name, the task and the work file stay. The new program starts a new conversation.
- Each member did its next work step after each switch. No step ran two times.
- Switches 1, 3 and 7 failed one time and passed after a repair. Each failed switch returned the member to its old session.
- Switch 10, the change of the second producer to Codex, failed and did not run again. Switch 1 proves the same direction.
- All test members of the run are retired.

Rollout result: eligible. Each of the four roles has a proof in both directions, and the cleanup is complete.
In the later proofs of December 26, each completed switch took less than one minute. The longest took 50 s.
Only test members switched. No member with real work switched.
The proofs do not cover a switch on the Mac or a full day of work after a switch.

`agents resume <name>` finishes a switch that stopped after the end of the old session.
This is proved with a test worker (List 6269, December 26): the staff ID and the open task stay.

### Codex start of a unit or showrunner

A Codex conversation has no session ID until its first turn.
`add_unit.launch_codex_director` starts a showrunner and `add_unit.launch_codex_unit` starts a unit.
Both use the same steps for a new conversation:

1. `codex_director_arguments` adds a short first turn (`worker_first_turn_text` in `config/direct.conf`) and a launch marker to the start command.
2. `complete_codex_first_turn` waits for that process to report its conversation. The marker proves that the process belongs to this start.
3. `verify_codex_director` checks the pane, account home, folder and model settings.
4. The staff row gets the session ID.
5. The opening prompt goes to the verified pane, and the native transcript confirms it.

A resume has no first turn. The start refuses a pane that resumed another session.
`claude_to_codex.sync.command_for_family` gives the opening command in the form of the family.

The unit start saves its pane claim before Codex starts. A repeated start continues from that claim.
A test showrunner start saves its claim in `pending-codex/<document hash>.json` under `SHOWRUNNER_STATE_DIR`.
`add_showrunner.recover_pending_codex` continues that start when the caller, session, account home and profile match.
It deletes the claim when the pane is gone or shows only a shell. It refuses a pane whose terminal changed.

### Configuration lifetimes

`registry_rows.py` owns the path resolver and the registry parser. `models_registry.py` re-exports both.
An explicit `--registry` takes precedence over `registry_path()`.
The resolver checks `MODELS_CONFIG_FILE`, then `CONF_DIR/models.conf`, then `~/.claude/config/models.conf`.
Bash passes a set `MODELS_CONFIG_FILE` explicitly, even when the shell variable is not exported.
An explicit caller argument wins over that shell variable.

`LaunchModelConfiguration` lasts for one launch or assignment operation.
`RegistryEditBase` lasts for one editor operation.
Both extend `ConfigurationSources(path, text, rows, cli, frozen_catalog)`.
It contains the selected path, exact source text, and parsed `RegistryRow` values from one read.
`cli` holds the path and text of `cli.conf`, or `UncapturedCliConfiguration`. `revision` identifies both texts.
`preview_snapshot()` returns `ReadOnlyProfileSnapshot`, an edit base for previews. It uses the saved catalog and starts no synchronization.
The parser retains empty sections and row order. The exact text retains comments and editor formatting.
`configuration_shell` emits safely quoted section, key, and value arrays.
Bash readers compare parsed keys. They do not parse registry rows again.
Editor transformations use their base text and parsed values from the same generation.

Each configuration's `environment(mapping)` shares that snapshot with the operation's helper processes.
`MODELS_LAUNCH_CONFIGURATION` carries the launch snapshot.
`MODELS_REGISTRY_EDIT_BASE` carries the editor snapshot.
`operation_environment.decode_model_configuration` is the one Python decoder of the encoded snapshot.
It accepts a snapshot with or without the CLI text, and the two-part form `[path, text]`.
Another form fails with `invalid model configuration; start a new operation`.
Neither variable is a persistent cache.
Implementation, review, allocation, and thread creation share one configuration within an operation.
Reusing an existing worker needs no allocation snapshot read.
`unit_effort.py` uses one edit base for one command invocation.

The next launch reads a fresh configuration.
Each later Codex submission also reads a fresh configuration, including continuations, capacity retries, and resident wakes.
`FreshLaunchConfiguration` marks that transition in the launcher.
Model, effort, and service tier for one submission come from the same configuration.
Explicit dispatch overrides retain their precedence.
The [progress recorder](unit-progress-history.md#configuration-digest) uses the inherited exact text for telemetry.

### Python launch settings

`models_registry.launch_settings(section, key, family="assigned", *, configuration=None) -> LaunchSettings` gives Python callers the shell resolver's result.
A `claude` or `codex` family reads that family's row through `_agents_resolve_in_family`, whatever the assignment is.
Without `configuration`, it builds a `LaunchModelConfiguration` in Python from `_snapshot`, so an inherited `MODELS_LAUNCH_CONFIGURATION` decides the result. A writer passes its candidate text as `configuration`.
It starts one `bash`, which sources `models_config.sh` and reads `configuration_shell` output from stdin.
Bash loads that table with `_models_table_load` and runs the real `agents_resolve`. No Python registry process starts.
The child environment sets `MODELS_CONFIG_TIER_ONLY=1`, so this path never synchronizes the Codex catalog.
The result is four lines: family, model, effort, and service tier.
A resolver failure or bad output raises `ValueError`. A missing registry raises `OSError` before bash starts.

### Claude family resolution

`_agents_model_slug claude <word>` is the one Claude model resolver.
It reads the `*-cc.json` file with the largest `.fetchedAt` under `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/cache/model-catalog/`.
It prints `.catalog.config.provider_alias_targets.<word>.default` when the installed `claude --version` meets that model's `min_claude_code_version`.
In every other case it prints the `[claude.families]` value. A full model id passes unchanged.

`agents_resolve` and `launch_settings` keep the family word in `AGENT_MODEL`. `AGENT_WORD` keys `[claude.agents]` effort lookups.
Each account has its own catalog, so a launch resolves only after it chooses the account, with that account's environment.
`models_registry.claude_model(model, environment)` and `claude_arguments(arguments, environment)` run the resolver for Python launchers. A failed call returns the input model.
The launch paths are `herdr.launch_prepared_agent`, `stop_resume`, `accounts.exec_account`, `relaunch.child_launch`, `claude_worker`, `agent_exec.sh`, `cli_agent.sh`, the `send.py` relay and `review.py`.
`worker_panes._live_policy` compares an unchanged explicit Claude policy with its resolved model, so a live pane stays reusable.

Run records name the model that ran, not the family word:

- `review.sh` runs `claude_launch_environment workers` and resolves `AGENT_MODEL` before it writes the agent file, board `register` line, `--called-model` and heartbeat header. It passes `AGENT_EXEC_CLAUDE_MODEL`, so `agent_exec.sh` skips its own account choice and resolve.
- `claude_worker.prepare_launch(turn)` returns `PreparedClaudeLaunch(model, environment, loaded)`. `assign_claude.py` writes every record from that model and passes the same launch to `open_worker`.
- `_switch` in `assign_claude.py` returns `NewClaudeWorker`, `ClaudeDeliveryRetry` or `ClaudeFollowUp`. Only `NewClaudeWorker` prepares a launch. A delivery retry reuses the published session, so it and a follow-up take the model from the saved worker record.

Tests set a temporary `HOME` and `MODELS_CONFIG_PUBLISH=0`, and build a fixture catalog in a temporary `CLAUDE_CONFIG_DIR`. No test writes the live registry.

### Agent environment boundary

Operation snapshots reach helpers, but they never reach an agent or an app-server.
`models_registry.OPERATION_ENVIRONMENT` names both variables once for Python callers.
`models_registry.agent_environment` removes them and `STAFF_OPERATION_FD` from a supplied environment.
`staff.child_environment` applies this filter and removes staff lock proofs and copied staff identity.
Python agent and app-server starts use this filtered environment.

`models_agent_environment` removes both variables from the current shell.
`agent_exec.sh` and `cli_agent.sh` call it immediately before their agent starts.
`scripts/direct/claude_worker.py` filters the Claude start environment and settings JSON in the assign process.
`nix_env.py exec` applies `agent_environment` after it obtains its final environment, immediately before `os.execvpe`.
This prevents an environment restore from carrying an old snapshot into the agent.
`review.sh` retains the snapshot until `agent_exec.sh` resolves its settings.

### Resolution algorithm and precedence

`agents_resolve <task>` sets `AGENT_FAMILY`, `AGENT_MODEL`, `AGENT_EFFORT`, and `AGENT_SERVICE_TIER`.
A failure names the invalid value and allowed values on stderr.
An empty effort or tier omits its corresponding flag.

The resolver applies these rules:

1. Split the task into two nonempty segments.
2. Select the role's model entry. A worker checks its staff ID, pass, and default in that order.
3. For a CLI tool, read its family and model from `cli.conf`.
4. Resolve the model alias through the family catalog.
5. Validate the model and effort against `<family>.agents`.
6. Read the role tier or the CLI tool tier for Codex.

An empty effort uses the native client default.

Codex tiers are `fast`, `flex`, or `default`.
An absent tier inherits `service_tier` from the Codex config.
Claude rows have no service tier.

### Resolver API (`scripts/agents/models_config.sh`)

Sourcing the file defines functions without reading or synchronizing the registry.
`models_launch_configuration` obtains and exports the launch snapshot.
`models_registry_edit` gives an editor one scoped base.
`_models_registry_scope --launch|--edit` holds the parsed arrays for that scope.
`_models_table_load <assignments>` is the one table loader. It evaluates the assignments and marks the table as loaded for `MODELS_CONFIG_FILE`.
`_models_registry_parse`, `models_registry_store` and the Python launch-settings reader call it.
`models_registry_store` loads the configuration returned by the publication writer.

| Function | Result or change |
|---|---|
| `models_config_trim <value>` | Removes surrounding whitespace. |
| `agents_resolve <task>` | Sets the four resolved launch values. |
| `agents_resolve_print <task>` | Prints the role or tool name in `task=`, then family, agent, effort, and tier. |
| `agents_list_assignments [filter]` | Lists each active role or tool once and reports invalid rows. |
| `agents_list_function <function>` | Lists the entries for an internal function or task ID and marks active rows. |
| `agents_set_assignment <function> <family>` | Selects an existing family entry for each role in the function. For `cli`, saves eligible tool families in `cli.conf`. |
| `agents_set_all_assignments <family>` | Selects existing family entries across roles and leaves CLI choices in effect. |
| `agents_set_model <agent> [function]` | Changes role models and preserves valid efforts. |
| `agents_set_row <task> <agent>[:<effort>]` | Selects a role model or edits the CLI model for its family. |
| `agents_set_service_tier <tier> [function or task]` | Saves a role or CLI tier. `inherit` removes the selected override. |
| `agents_codex_args` | Emits model, optional effort, and optional service-tier flags. |
| `agents_claude_args` | Emits model and optional effort flags. |

The editor validates the complete requested change before publication.
Ambiguous model names and missing task sets produce errors.
`AGENT_KEPT_ROLE_NOTICES` reports roles that lack an entry for the selected family.
The CLI family command reports tools that it keeps on their current family.

The argument emitters produce one space-separated line for `read -r -a`.
Callers do not evaluate that line as shell code.
The Codex effort token includes literal quotes within one argument.
`_models_registry_get` compares keys literally and returns zero with empty output when a key is missing. Use `_models_registry_has_key` to test presence.
The remaining lookup helpers use the same parsed arrays.
Awk transformations can produce edited text; they do not provide a second registry reader.
Pass edited values to awk through `ENVIRON`. `awk -v` interprets backslash escapes.

### Shared launcher (`scripts/agents/agent_exec.sh`)

```
agent_exec.sh <task> <write|readonly> <working_dir> <prompt_file> <output_file> <log_file>
```

A wrong argument count or mode returns 2.
A missing prompt writes `Prompt not found: <path>` to the log and returns 1.
`agents_exec_main` resolves the task from the operation's configuration.
It sends prompt contents through stdin, avoiding the command-line argument size limit.

| Family | Launch behavior |
|---|---|
| Codex | Uses the selected workers account, `codex exec`, `--ephemeral`, the working directory, and output file. |
| Claude | Uses print mode with `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` and retains stream-json events in the log. |

Write mode uses unrestricted write permissions.
Readonly mode selects the read-only Codex sandbox, or Claude plan permissions with the editing tools disabled.
`claude_result.py` writes the final answer to the output file.
An `is_error` result or nonempty errors array produces `ERROR: <reason>` and exit 1.
Otherwise the launcher preserves the agent's exit status.

`AGENT_EXEC_EXTRA_ARGS` adds arguments without interpreting shell quotes.
`AGENT_EXEC_DRY_RUN=1` prints the quoted command and redirections without starting an agent.
The launcher removes the operation snapshot at the [agent boundary](#agent-environment-boundary).
An executable invocation runs `assign_gate.py` before dispatch.

### Addressable workers

`assign.sh` is the worker launch entry point.
`assign.py` submits assignments through native worker panes.
Live displays read staff membership and pane evidence.
Only test roles use the recorded owner for delivery to a fixed staff ID.
A live member uses it only while a [program change](shutdown-and-restart.md#program-change) fences its old session. A message then waits for the new session. The words of the user from a page do not wait for the fence. They use the ordinary route: the live session, or the staff mailbox when no session is live.
The fixed staff ID resolves to the current native address and owner generation.
At all other times, live roles use their native session routes.
The [worker design](long-lived-workers.md) describes admission, staff identity, family changes, retries, and messages.
The plain `codex exec` worker fallback is absent.

Each Claude or Codex session in a Herdr pane starts fresh document jobs through `assign.sh --role designer` or `assign.sh --role reviewer`.
The session needs no staff row.
`/designer` and `/reviewer` start the same jobs for one document.
The caller can recover the result with `assign.sh --role <role> --request-id <request ID>`.
A behavior review without a model or an effort is refused before a pane opens, and the refusal names the missing option.
`side_pane.py` supplies pane functions for behavior reviews whose caller has no staff row.
Its command interface retains `send` and `close`.
Such a review starts through `assign.sh --role review --operation astra-review --target consultation-pane`.

### Catalog sync (`scripts/agents/sync_codex_catalog.sh`)

The shell entry starts one Python process through `scripts/lib/py`.
The process reads the selected model from the top level of the Codex config.
It reads one complete cache snapshot for visible models, reasoning efforts and family targets.
It also includes the selected model with its available efforts when the visible list omits it.

The sync warns about slugs outside `^[[:alnum:]][[:alnum:]./_-]*$` and skips them.
A visible model without efforts keeps its previous efforts if available.
Otherwise the sync omits that model.
Each family uses the latest visible release with known efforts.
The sync compares numeric version components and resolves ties by slug order.

The sync warns about missing assigned models and gives a correction command for each assignment.
It preserves the previous row or reports an error if that row does not exist.
It checks Claude aliases in `claude --help` and warns about missing aliases without changing them.
Unavailable help produces no warning.

The writer takes `sync.lock` before it reads the registry and CLI settings.
A second writer skips the sync. The writer removes an empty lock after five minutes.
The sync uses the same registry snapshot for assignments and the catalog merge.
It compares catalog rows in memory and calls `store_registry` even for a current catalog to recover unpublished changes.
Additive replay preserves peer models, efforts, newer family targets and unrelated rows.
Only a complete successful sync updates `CODEX_CATALOG_SYNC_STATE_FILE`.
`--check` skips the lock and writes nothing. It returns 1 for stale catalog data.
`--registry PATH` selects the registry for a write.

The job `codex-catalog-sync` runs the synchronization on natedev and on the Mac when `config.toml` or `models_cache.json` changes, and each hour.
The NixOS repository defines it in `modules/common/codex-catalog-sync.nix`.
Fresh `launch_configuration` and `edit_base` reads also check catalog freshness before taking their snapshot.
This synchronization is a separate edit operation.
An inherited snapshot skips synchronization. `MODELS_CONFIG_TIER_ONLY=1` also skips it.

The gate requires an existing registry and an executable sync script.
It compares the Codex config and cache modification times with the sync state file.
It synchronizes when the state file is absent or an existing source is newer.
Process settings come from `os.environ`, even when a caller passes `{}` to request a fresh snapshot.
The settings are `MODELS_CONFIG_FILE`, `MODELS_CONFIG_TIER_ONLY`, `CODEX_CONFIG_FILE`, `CODEX_MODELS_CACHE_FILE`, and `CODEX_CATALOG_SYNC_STATE_FILE`.
Defaults are `~/.claude/config/models.conf`, `~/.codex/config.toml`, `~/.codex/models_cache.json`, and `~/.local/state/codex-agent-catalog-sync/last_success`.
The child receives the selected registry path as `MODELS_CONFIG_FILE`.
A sync failure prints `WARNING: Codex catalog sync failed; using the current model registry.` and continues.
No-mode `shell` reads and `store` bypass the gate, so synchronization cannot call itself.

### Administration (`scripts/agents/default_models.sh`, `commands/default_models.md`)

`default_models.sh` dispatches to the shared resolver and scoped editor.

| Arguments | Operation |
|---|---|
| None | Lists active assignments and usage. |
| `skills` | Lists role names, `worker`, `cli`, and `message_review`. |
| `<role>` | Lists the entries for that role and marks the active entry. |
| `worker` | Lists all four worker roles. |
| `<family>` | Selects the family for roles with a matching entry. |
| `<agent>` | Changes supported model rows and keeps their efforts. |
| `<role> <family>` | Selects a family for one role. |
| `<role> <agent>[:<effort>]` | Changes one role. An omitted effort selects the client default. |
| `worker <agent>` | Changes all four worker models and keeps each effort. |
| A tier alone or after a role or tool | Sets the Codex tier. Use `inherit` to clear it. |

Use `/default_models unit opus:high` for the unit director.
Use `/default_models worker.review sol:high` for the review worker.
Use `/default_models worker.test flex` for the test worker tier.
A change for all roles excludes the producer.
A family change reports each role that lacks an entry for the new family.
The command refuses internal task IDs and lists the public names.

`agents set-model ROLE MODEL [EFFORT]` saves a role default.
`agents set-model designer astra xhigh` writes `designer=codex:astra:xhigh` in `[roles]`.
The next designer or reviewer job uses the selected profile.
An active job keeps its launch profile.

`agents set-model ROLE MODEL [EFFORT] --member NAME [--account ACCOUNT]` moves one member at once.
A live producer, showrunner, unit director or worker can move between Claude and Codex through the [program change](shutdown-and-restart.md#program-change).
A worker keeps its open task. A worker with no open task changes at its next task.
Only a role or a test member can schedule a move.
Without `--account`, the member uses the account of its role. For Codex, this is the workers account.
`--member NAME --remove-override` gives the member the role default. If the default has the other program, the member moves to it.

`--dry-run` prints a preview without changes.
With `--remove-override`, it also says when a new conversation starts.
Without `--member`, `--account ACCOUNT` saves the role default, selects the account for the role and restarts each live session that uses the default.
Add `--dry-run` to see the sessions that restart. For workers, the account changes for all worker roles.
`--request-id` identifies the request.
Use the same request ID with `--preview-id` to submit or retry a model change.
Use `agents move` to change only the account.

The command checks the role's live sessions on both hosts when it applies a live update.
It sends model and effort commands during a turn or while idle.
The command never clears composer text.
It reports each session with unsent text by name so Nate can repair it.
This narrows spec 6a item 3.
Herdr cannot read and clear the composer in one step.
A clear can erase a user keystroke.

The command checks the visible composer before it verifies the conversation and terminal.
It reads the composer again before submission and refuses a draft.
A keystroke between the final read and submission can join the input.
The command reads the footer from the active terminal screen for both harnesses.
For Codex, the command checks new transcript entries for mixed input.
It reads complete rollout records after the offset it saved before submission.
The latest settings event for the selected thread must match the requested model and effort.
After a match, the command waits one polling interval.
It reads the footer and checks the conversation and terminal again.
It then reads the rollout again from the saved offset.
The footer must show the requested model and effort.
For Codex, enable Model with Reasoning in the status line.
The final rollout read must show a match and no new user prompt.
It reports an unconfirmed change if the evidence conflicts or is missing at the deadline.
Codex records no command text with a settings change.
A keystroke in the short window that Codex does not record as a user prompt is not detected.
An example is an appended valid option such as `--speed=standard`.
A full check needs a change inside Codex. The showrunner accepted this limit.
For Claude, the command reads the live footer after submission.
It waits for the requested model after `/model`.
It waits for the requested model and effort after `/effort`.
Both checks use the same pane deadline.
The command reports an unconfirmed change if the footer does not match by the deadline.
A failed update fails only its own session. The command then checks that session again.
A session that is proved stopped is not a failure. It uses the new default at its next start.
A live or unknown session keeps its failure.
The command prints `100 percent` only after the default save and all required pane updates succeed.

### Consumers

| Consumer | Configuration use |
|---|---|
| `assign.py`, `assign_claude.py`, `review.sh` | Share one launch configuration across allocation and delivery. |
| `workers.py` | Reads a configuration only when it opens a worker. |
| `agent_exec.sh`, `cli_agent.sh` | Resolve task values before removing the operation snapshot. |
| `unit_effort.py` | Shares one editor base through its command. |
| `progress_history.py` | Reads the [configuration digest](unit-progress-history.md#configuration-digest) without publication. |
| `add_unit.py` | Resolves the own profile of the unit, then the role default. The role selects the program only for a new unit. An enrolled unit and a pending start keep their program. If the role has no model for that program, an enrolled unit keeps the settings of its pending start or its saved launch. |
| `add_showrunner.py` | Resolves the own profile of the showrunner, then the role default. The role selects the program for a new conversation. A resumed conversation and a pending Codex start keep their program. If the role has no model for that program, the saved launch supplies the settings of a resumed conversation. |
| `worker_panes.launch_policy` | Calls `launch_settings`. It catches `OSError` and `ValueError` and refuses the invalid role configuration. |

[Long-lived workers](long-lived-workers.md) owns worker launch, handoff, and recovery behavior.
[Unit progress history](unit-progress-history.md) owns recorder events and progress reports.

## Invariants

- `config/models.conf` owns model choices. Consumers use the shared resolver and flag emitters.
- A task has exactly two non-empty segments. Model aliases resolve through the selected family's catalog.
- An empty effort omits the effort flag. A trailing colon with no effort is invalid.
- Catalog entries with no effort values admit only a bare model name.
- A family switch validates every target row before publication. A single-family function stays pinned.
- A row edit makes the selected model's family active and keeps the other family entry.
- A service-tier edit changes no family or model. An absent tier inherits the Codex config.
- Editor validation and transformation use one exact base. Locked replay preserves concurrent unrelated edits.
- Shell output uses safe quoting. Dotted keys use literal comparisons.
- Catalog synchronization adds models and efforts. It never deletes them or edits assignments.
- Launch snapshots end at the agent boundary. Each later launch reads current settings.
- Registry writers publish no settings, aliases, credentials, or Codex config files.

## Gotchas

- An unexported `MODELS_CONFIG_FILE` still selects the Bash reader's registry.
- `launch_settings` passes the table on stdin, never as an argument. The table holds the registry text about twice, and Linux limits one argument to 128 KiB.
- `read -r -d ""` returns 1 at end of input, so it is not chained with `&&`. Bash 3.2 on macOS cannot use `source /dev/stdin`.
- Table text is plain assignments, never `declare`. So `_models_table_load` sets the caller's locals in `_models_registry_scope` through dynamic scope.
- An inherited launch or edit snapshot suppresses catalog synchronization for that operation.
- A telemetry read never synchronizes or publishes the registry.
- A failed synchronization warns and uses the current registry. It does not stop the launch.
- Catalogs differ across machines. Assigned missing models remain in the shared registry and produce a warning.
- `agent_exec` owns its redirections. Wrappers retain absolute prompt, output, and log paths.
- Retired-name tests also match a name that sentence punctuation follows.
- [Worker lifecycle](long-lived-workers.md) owns worker dispatch and recovery.
- [Merge-gate infrastructure](merge-gate-and-test-speed.md) owns test isolation and verification behavior.

---
description: Set agent, family, and effort choices.
---

# default_models

`$ARGUMENTS` — optional: `skills`, `<function>`, `<family>`, `<agent>`, `<tier>`, `<function> <family>`, `<function> <agent>`, `<function> <tier>`, `<function>.<subtask> <agent>[:<effort>]`, or `<function>.<subtask> <tier>`.

Run:

```bash
bash ~/.claude/scripts/agents/default_models.sh $ARGUMENTS
```

**Always run `default_models.sh` with `dangerouslyDisableSandbox: true`.** Edits atomically update shared `config/models.conf`, then commit only that file as `config(models): …` and push to origin. While a merge runs, the edit stays live and the merge push adds it to main. CLI rows (`cli.conf`) wait for the next merge push or the notes timer. The writer fetches and fast-forwards before editing; a rejected push replays the row change, up to three tries. Unrelated work stays in place. Status can also publish catalog additions. There is no local override file.

Relay the script's stdout and stderr exactly, except status output — see below. If it exits non-zero, stop; do not invent a correction.

## Status

With no arguments, the command lists the resolved rows for all functions.
`/default_models <function>` lists the rows for one function, including dormant rows.
Each row for that function has `active=yes` or `active=no` before `tier`.
A role-only function shows `active=yes` on its role rows.
Function status ends with `# current family: X` before the usage block.
Both forms print a blank line before the usage block.

Render the rows as a Markdown table.
Use `task | family | word | agent | effort | tier` for the no-argument form.
Add `active` before `tier` for function status.
Render `# current family: X` as plain text immediately after the table.

`word` is the configured model-family word.
`agent` is its current model slug.
Use the slug in both columns when a row omits `word`.
Codex words resolve to the highest visible version in `~/.codex/models_cache.json` with a known `[codex.agents]` effort row.
Equal numeric versions use slug order.
An unresolved word appears as `<word> (unresolved: <reason>)`.
Status continues to list the remaining rows.
Claude resolves its aliases to the latest models.
An empty effort field means the agent CLI default.
`tier` shows the Codex speed tier.
`inherit(<x>)` shows the tier from `~/.codex/config.toml` when the registry gives no tier.
`-` marks a Claude row.
`active=no` marks a dormant row.
Render the usage block as code after the table.
Relay warnings and errors exactly as printed.

`/default_models skills` lists functions configured in `[assignments]` or `[roles]`.
Relay the list exactly as printed.

Family resolution and catalog sync read the cache through `scripts/lib/codex_models_cache.py`. Missing, empty or malformed files retry for two seconds, then report `the models cache could not be read` with the path. `no Codex model` means a complete cache lacks the requested model.

## Pinned functions

A function with one legacy family set is pinned to that family.
Sweeps keep its legacy assignments and report them as kept.
A pinned legacy task refuses a pair from another family.
When a `[roles]` row decides the task, a pair from another family switches the task to that family.
In the installed format, `production` is pinned to Claude.
Use `/default_models production.director sonnet:xhigh` to change unit director launches to that pair.

Style units use `production.director` for their directors.
Each assigned ticket gets its own Codex worker through `assign.sh`, using the `direct.impl` row.
The production document's `Style units` table sets family ownership and ticket capacity.
These model settings do not set the number of style units or tickets.

## Switch a function's family

```text
/default_models <function> <codex|claude>
```

In the installed format, the command changes the function's `[assignments]` row.
After migration, it writes the role profiles in `[roles]`.
It uses each role's configured pair for the target family.
The command keeps a role and reports it if the role lacks a target pair.
Use a pair edit to specify the model and effort for that role.
The command refuses the switch if a target pair is invalid.

## Switch every function at once

```text
/default_models <codex|claude>
```

In the installed format, a bare family name moves every switchable `[assignments]` entry and its task overrides.
Functions with one configured family stay pinned.
The command refuses the switch if a switchable function lacks the target set or a row is invalid.
After migration, a bare family name also switches role profiles with a configured target pair.
The sweep keeps each role that lacks a target pair and reports the role it kept.

On success, the command prints `# switched every function to <family>` before the status rows.
It prints any `# kept …` lines after the switch line.
For example, the Codex sweep can print this line after migration.

```text
# kept [roles] unit on claude: no codex pair for production.director
```

Render the switch and kept lines as plain text before the table.

## Put functions on one agent

```text
/default_models <agent>
/default_models <function> <agent>
```

An agent name selects that agent for every switchable function or one named function.
Each row keeps its effort.
Every assignment in scope switches to the agent's family, including exact-task overrides.
Every-function changes preserve functions with only one family set.
The script validates every row before writing.
An unsupported effort rejects the change and leaves the registry unchanged.
Name the agent without an effort suffix.

Success prints `# switched every function to <agent> (<family>), efforts kept` or `# switched <function> to <agent> (<family>), efforts kept`.
Render this line before the status table and usage.

## Edit a row

```text
/default_models <function>.<subtask> <agent>[:<effort>]
```

The agent's catalog determines its family and valid efforts.
In the installed format, a pair edit updates that family's row and keeps the active family.
The receipt shows `# updated [<function>.<family>] <task>` and marks the row live or dormant.
When a `[roles]` row decides the task, a pair edit sets its active family, agent and effort.
The receipt shows `# updated roles.<key>`.

Render the receipt as plain text, then render the function's rows and usage as described under Status.

## Set the codex speed tier

```text
/default_models <fast|flex|default|pace|inherit>
/default_models <function> <fast|flex|default|pace|inherit>
/default_models <function>.<subtask> <fast|flex|default|pace|inherit>
```

`pace` lets `~/.claude/scripts/whoami/codex_pacer.py` choose fast or default at each launch, so the Codex quota reaches every weekly reset with 5% left; it shows as `pace(<current choice>)`. Any other tier takes it back. `~/.claude/scripts/lib/py ~/.claude/scripts/whoami/codex_pacer.py status` explains the plan — relay it as-is when asked how pacing stands.

In the installed format, the command writes `codex_service_tier` or `codex_service_tier.<subtask>` in `[<function>.options]`.
A subtask tier takes precedence over the function tier.
The command writes to `[role_service_tiers]` for tasks with a role profile or a role tier.
`direct fast` sets `worker=fast` and clears the pass overrides.
`direct.test fast` sets `worker.test=fast` when the pass has a role profile or inherits the worker tier.
`direct.test inherit` removes `worker.test` so the pass follows the worker tier.
`inherit` removes the tier at the requested scope.
Codex uses `~/.codex/config.toml` when no registry tier applies.
Claude leaves a saved Codex tier dormant.

The command prints a receipt before the status rows.
The receipt reports saved role tiers that differ from the request.
Render the receipt as plain text before the table.

## Examples

```text
/default_models                                    show all assignments and rows
/default_models direct                             show the direct rows
/default_models claude                             switch functions with a Claude pair
/default_models sol                                every function on the newest sol, efforts kept
/default_models direct sol                         /unit:direct on the newest sol, efforts kept
/default_models direct claude                      /unit:direct switches to the claude family
/default_models direct.review sol:max              set agent and effort for one subtask
/default_models cli.merge_branch sonnet            set cli.merge_branch.claude.model
/default_models direct fast                        every codex worker row on the fast tier
/default_models direct.test flex                   set the test pass tier to flex
/default_models direct.test inherit                restore the test pass to the worker tier
/default_models direct.review inherit              review follows direct's tier again
```

`/default_models cli.merge_branch sonnet` sets `merge_branch.claude.model` in `config/cli.conf` and uses Claude's default effort. To use that row, run `/default_models cli claude`.

## Role rows

A family switch within the active family keeps the role's agent and effort.
An agent change within the active family keeps the role's effort.
An agent change across families uses the target pair's effort when available and the role's effort otherwise.
Use `/set_model` to preview a group or change a named profile.

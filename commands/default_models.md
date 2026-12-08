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

No arguments prints every function's active family and resolved rows (one `task=… family=… agent=… effort=… tier=…` line per row); `/default_models <function>` prints that function's rows for **both** families — each carrying an extra `active=yes|no` field before `tier` — followed by a `# current family: X` comment line, with examples tuned to it. Both forms are followed by a blank line and the usage/examples block. **Always render the row lines as a markdown table** — never relay them raw. Use columns `task | family | word | agent | effort | tier` for the no-argument form, and `task | family | word | agent | effort | active | tier` for the `/default_models <function>` form. Render the `# current family: X` line as plain text immediately after the table. `word` is the configured model-family word; `agent` is its current resolved slug. Rows naming a full slug omit `word`; use the slug in both columns. Codex words resolve to the highest visible version in `~/.codex/models_cache.json` with a known `[codex.agents]` effort row. Equal numeric versions use slug order. An unresolved word appears as `<word> (unresolved: <reason>)`; status keeps printing the remaining rows. Claude words remain CLI aliases that Claude resolves to the latest model. An empty effort field means the agent CLI default; `tier` is the codex speed tier — `inherit(<x>)` means no registry tier, so `~/.codex/config.toml` gives `<x>`, and `-` marks a claude row, which never takes one; `active=no` means the row is stored but dormant — switching the function's family is what makes it live. Relay the usage/examples block after the table in a code block, and any warnings or errors exactly as printed.

`/default_models skills` prints the unique list of configured skills (one per line, no usage block) — relay it as-is.
After migration, the list also includes functions configured only in `[roles]`, and function status shows `active=yes` on a role-only function's role rows.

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

The switch is rejected if any row in the target family set is invalid.

After migration, the command writes the role profiles in `[roles]`.
It uses each role's configured pair for the target family.
It keeps a role and reports it if the role lacks a target pair.

## Switch every function at once

```text
/default_models <codex|claude>
```

A bare family name — no function — moves every switchable `[assignments]` entry to that family, exact-task overrides included. One-family functions stay pinned. It is validated wholesale first: one switchable function missing a set for that family, or one invalid row in any of them, rejects the whole switch and leaves the registry untouched.

After migration, a bare family name also switches role profiles with a configured target pair.
The sweep keeps each role that lacks a target pair and prints a `# kept …` line after the switch line, for example:

```text
# kept [roles] unit on claude: no codex pair for production.director
```

On success it prints `# switched every function to <family>` followed by the no-argument status output (rows in `task | family | word | agent | effort | tier` form) and the usage block. Render the `# switched …` line as plain text first, then the rows per the Status rules above.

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

Writes `codex_service_tier` (or `codex_service_tier.<subtask>`, which beats it) in `[<function>.options]`, for every function with a codex set, one function, or one row. `inherit` deletes the key: a row then follows its function, a function `~/.codex/config.toml`. A wider level clears the row keys beneath it. Claude rows never take a tier — Claude fast mode bills extra usage — so a tier on a function running claude is stored dormant.

After migration, the command writes `[role_service_tiers]` for tasks that the role tables resolve.
Then `direct.test fast` sets `worker.test=fast`, and `direct.test inherit` removes `worker.test` so the pass follows the worker tier.

It prints a `# set …` or `# cleared …` line, then `/default_models <function>` output for a function or row, or no-argument status output for every function. Render the `#` line as plain text first, then the rows per the Status rules above.

## Examples

```text
/default_models                                    show all assignments and rows
/default_models direct                             show the direct rows
/default_models claude                             every function switches to the claude family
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
A change to another family uses its configured pair or names the role row to edit.
An agent change within the active family keeps the role's effort.
An agent change across families uses the target pair's effort when available and the role's effort otherwise.
Tier edits for tasks with role profiles write `[role_service_tiers]`.
Use `/set_model` to preview a group or change a named profile.

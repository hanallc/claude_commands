---
description: Add and start a production unit.
argument-hint: "<name> [--unit-type direct|merge|style] [--profile FAMILY:MODEL:EFFORT] [--account ACCOUNT]"
---

**Usage:** `/showrunner:add_unit <name> [--unit-type direct|merge|style] [--profile FAMILY:MODEL:EFFORT] [--account ACCOUNT]`

Run this command from the parent showrunner:

```sh
"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/add_unit.py" --production <parent> <name>
```

Pass the current production name with `--production`.
Pass a supplied `--unit-type` to the launcher.
Select `style` for units in the production document's `Style units` table.
New units default to `direct`; existing units retain their staff type when the option is absent.
The launcher refuses an explicit type that conflicts with staff.
The plan default comes from the unit worktree's `.unit.toml`.
A missing default reports that path.
Optional `--plan`, `--brief`, `--standby`, or `--permanent` selects the launch mode.
Pass brief text without rewriting it.
A permanent unit remains after wrap.
Hana units receive the lowest free BRP port in the configured unit range when no port is recorded.
Optional `--port` overrides the default for a new configuration.
Repeat `--responsibility <name>` for short duty names.
The launcher preserves an existing configuration and refuses conflicting values.
Every unit uses a tab in the shared `agents` session.
Admission writes the worktree to the staff row.
Staff stores `unit_type` and selects `/unit:direct`, `/unit:merge`, or `/unit:style`.
It writes the plan, port, and responsibilities to untracked `.unit.toml`.
The director profile comes from `/default_models production.director`.
Forward `--profile FAMILY:MODEL:EFFORT` for a new test unit under a test showrunner.
Use `--account ACCOUNT` for the selected numbered workers account when the profile uses Codex.
Retry the same command if profile publication is pending.
Use `--resume` with `--cwd` to restore a stopped conversation.
For a trust refusal, show its `Run:` command.
The user runs that command on the launch account before a retry.
Show the script's output and any refusal.

### Test pilot results

Use `add_unit.py pilot-assignment` for a test parent, unit, and worker.
Supply `--parent`, `--unit`, `--worker`, and `--receipt` with each operation.
Supply `--parent-assignment-id` and `--worker-dispatch-id` with each operation.
Keep the receipt and result files inside the test unit checkout.

1. From the unit, run `reserve` before dispatch.
2. Pass both IDs in the task you dispatch with `assign.sh`.
3. After worker acceptance, run `worker-result` from the unit with `--result-file`.
4. From the parent, run `acknowledge` with `--result-file`.
5. After an interruption, repeat `acknowledge` with the same IDs and result.

The result file contains a JSON object with `parent_assignment_id`, `worker_dispatch_id`, and `result`.

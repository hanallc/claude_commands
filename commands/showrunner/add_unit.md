---
description: Add and start a production unit.
argument-hint: "<name> [remit] [--unit-type direct|merge|style] [--profile FAMILY:MODEL:EFFORT] [--account ACCOUNT]"
---

**Usage:** `/showrunner:add_unit <name> [remit] [--unit-type direct|merge|style] [--profile FAMILY:MODEL:EFFORT] [--account ACCOUNT]`

Run this command from the parent showrunner:

```sh
"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/add_unit.py" --production <parent> <name> [remit]
```

Pass the current production name with `--production`.
Pass a supplied `--unit-type` to the launcher.
Select `style` for units in the production document's `Style units` table.
New units default to `direct`; existing units retain their staff type when the option is absent.
The launcher refuses an explicit type that conflicts with staff.
Take the remit from the conversation. Do not ask the user for a mode.
- A plan file for the unit: pass its path as the remit.
- A task in words: pass the words as the remit, without rewriting them.
- No task yet: pass no remit.
A remit with no space that contains a slash or ends in `.md` is a plan path. Other words are a brief.
With no remit, the unit uses the plan in its worktree's `.unit.toml`. With no `.unit.toml`, it waits on standby.
A unit whose `.unit.toml` plan is `permanent` remains after wrap.
Hana units receive the lowest free BRP port in the configured unit range when no port is recorded.
Optional `--port` overrides the default for a new configuration.
Repeat `--responsibility <name>` for short duty names.
The launcher preserves an existing configuration and refuses conflicting values.
Every unit uses a tab in the shared `agents` session.
Admission writes the worktree to the staff row.
Staff stores `unit_type` and selects `/unit:direct`, `/unit:merge`, or `/unit:style`.
It writes the plan, port, and responsibilities to untracked `.unit.toml`.
The director profile comes from `/default_models unit`.
Forward `--profile FAMILY:MODEL:EFFORT` for a new test unit under a test showrunner.
Use `--account ACCOUNT` for the selected numbered workers account when the profile uses Codex.
Retry the same command if profile publication is pending.
A stopped unit keeps its conversation, on Claude and on Codex. Use `agents resume <name>`. A new start refuses.
Use `--resume` with `--cwd` to restore a stopped conversation.
For a trust refusal, show its `Run:` command.
The user runs that command on the launch account before a retry.
Show the script's output and any refusal.

### Test pilot results

Use `add_unit.py --pilot-assignment` for a test parent, unit, and worker.
Supply `--parent`, `--unit`, `--worker`, and `--receipt` with each operation.
Supply `--parent-assignment-id` with each operation.
Keep the receipt and forwarded result inside the test unit checkout.

1. From the unit, run `reserve` before dispatch.
2. Include the parent assignment ID in the task you dispatch with `assign.sh`.
3. Request a JSON reply with `parent_assignment_id` and `result` before the worker's final `DONE` line.
4. After worker acceptance, run `worker-result` with `--run` and the recorded reply as `--result-file`.
5. Forward the JSON output, which includes the ordinary worker dispatch ID, to the parent.
6. From the parent, run `acknowledge` with the forwarded JSON as `--result-file`.
7. After an interruption, repeat `acknowledge` with the same result file.

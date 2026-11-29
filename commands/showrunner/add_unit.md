---
description: Add and start a production unit.
argument-hint: "<name> [remit] [--unit-type direct|merge|style]"
---

**Usage:** `/showrunner:add_unit <name> [remit] [--unit-type direct|merge|style]`

Run this command from the parent showrunner:

```sh
"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/add_unit.py" --production <parent> <name> [remit]
```

Pass the current production name with `--production`.
Pass a supplied `--unit-type` to the launcher.
Select `style` for units in the production document's `Style units` table.
New units default to `direct`; existing units retain their staff type when the option is absent.
The launcher refuses an explicit type that conflicts with staff.
The optional remit selects the launch mode:
1. A remit with no spaces that contains `/` or ends in `.md` is a plan file. A missing file is refused.
2. Other remit text is a brief. Put it in quotes, and pass it without rewriting it.
3. With no remit, the unit uses its recorded plan: its `.unit.toml`, else its parked configuration, else the Plan cell of its row in the production document's Units table.
4. With no recorded plan, the unit waits on standby for instructions.

A remit that differs from the recorded plan is refused. The one change allowed is from a brief to a plan file.
`--resume` and `--attach` take a plan file or the recorded plan, not a brief.

To launch a new unit, or a unit with no `.unit.toml`, as standby or permanent:
1. Write `standby` or `permanent` in the Plan cell of the unit's row in the Units table.
2. Commit the production document.
3. Run the launcher with no remit.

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
Use `--resume` with `--cwd` to restore a stopped conversation.
For a trust refusal, show its `Run:` command.
The user runs that command on the launch account before a retry.
Show the script's output and any refusal.

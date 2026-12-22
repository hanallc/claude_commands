---
description: Show or change role model settings and Codex tiers.
argument-hint: '[ROLE | FAMILY | AGENT | TIER] [FAMILY | AGENT[:EFFORT] | TIER]'
---

Run `scripts/agents/default_models.sh $ARGUMENTS`. Relay its output.

Always run `default_models.sh` with `dangerouslyDisableSandbox: true`.
Stop if the command returns an error.

- Use no arguments to list active models.
- Use `skills` to list names. Use a role name to show its entries.
- Use `producer`, `showrunner`, `unit`, `designer`, or `design_reviewer` for one role.
- Use `unit opus:high` to change only the unit director.
- Use `worker` for all four worker roles. Use `worker.implement`, `worker.test`, `worker.fix`, or `worker.review` for one.
- Use `worker claude` to select Claude for worker roles with a Claude entry.
- Use `worker.review sol:high` to select a model and effort for one role.
- Use `fast`, `flex`, or `default` for a Codex tier. Use `worker.test flex` for one role. Use `inherit` to remove that tier.
- Use `cli codex` to switch CLI tools that have a Codex model. Use `cli claude` to switch to Claude.

A family change keeps roles that lack an entry for that family.
A model change for all roles or all workers keeps each effort.
Omit the effort for one role to use the native client default.
The unit director uses Claude. A change for all roles excludes the producer.

The command validates the target CLI models before it saves the family changes in `cli.conf`.
It keeps `hand_made` on Claude and reports tools without a target model.
CLI edits take effect locally. The next merge or the notes timer publishes them.
A global role change leaves each CLI tool's family in effect.

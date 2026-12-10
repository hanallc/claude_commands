---
description: Show or change role model settings and Codex tiers.
argument-hint: '[FUNCTION | FAMILY | AGENT | TIER] [FAMILY | AGENT[:EFFORT] | TIER]'
---

Run `scripts/agents/default_models.sh $ARGUMENTS`. Relay its output.

- Use no arguments to list active models.
- Use `skills` to list functions. Use a function name to show its available entries.
- Use `direct claude` to select Claude for worker roles with a Claude entry.
- Use `direct.review sol:high` to select a model and effort for one role.
- Use `direct.test flex` to set the Codex tier for one role. Use `inherit` to remove that tier.

A family change keeps roles that lack an entry for that family.
An agent change without an effort keeps efforts when it applies to a whole function.
Omit the effort in a task edit to use the native client default.
The unit director uses Claude.

Use `interactive.family` or `merge_branch.family` in `cli.conf` to choose a CLI tool's family.
A global role change leaves each CLI tool's family in effect.

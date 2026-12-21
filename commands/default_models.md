---
description: Show or change role model settings and Codex tiers.
argument-hint: '[FUNCTION | FAMILY | AGENT | TIER] [FAMILY | AGENT[:EFFORT] | TIER]'
---

Run `scripts/agents/default_models.sh $ARGUMENTS`. Relay its output.

Always run `default_models.sh` with `dangerouslyDisableSandbox: true`.
If it exits non-zero, stop; do not invent a correction.

- Use no arguments to list active models.
- Use `skills` to list functions. Use a function name to show its available entries.
- Use `direct claude` to select Claude for worker roles with a Claude entry.
- Use `direct.review sol:high` to select a model and effort for one role.
- Use `fast`, `flex`, or `default` for a Codex tier. Use `direct.test flex` for one role. Use `inherit` to remove that tier.
- Use `cli codex` to switch CLI tools that have a Codex model. Use `cli claude` to switch to Claude.

A family change keeps roles that lack an entry for that family.
An agent change without an effort keeps efforts when it applies to a whole function.
Omit the effort in a task edit to use the native client default.
The unit director uses Claude.

The command validates the target CLI models before it saves the family changes in `cli.conf`.
It keeps `hand_made` on Claude and reports tools without a target model.
CLI edits take effect locally. The next merge or the notes timer publishes them.
A global role change leaves each CLI tool's family in effect.

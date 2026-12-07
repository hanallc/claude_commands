---
description: Set or preview a role's default model profile.
argument-hint: 'ROLE MODEL [EFFORT] [--account ACCOUNT] [--request-id ID] [--preview-id ID] [--dry-run]'
---

Run `agents set-model $ARGUMENTS`. Relay its output.

`/set_model producers fable high` saves the producer default and updates its live sessions.
Use a model name from `models.conf`.
`/set_model astra-designer astra xhigh` saves the default for the next design job.
`astra-reviewer` saves the default for the next review job.

Add `--dry-run` to preview a change without saving it.
`--account` checks the selected numbered account in a group preview.
`--request-id` identifies the request.
Use the same request ID with `--preview-id` to submit or retry a model change.
Use `agents move` for an account change.

```sh
agents set-model units sol high --account codex2 --request-id R --dry-run
```

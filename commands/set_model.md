---
description: Set or preview a model profile for a role or member.
argument-hint: 'ROLE MODEL [EFFORT] [--member MEMBER] [--account ACCOUNT] [--request-id ID] [--preview-id ID] [--dry-run] | ROLE --member MEMBER --remove-override'
---

Run `agents set-model $ARGUMENTS`. Relay its output.

`/set_model producers fable high` saves the producer default and updates its live sessions.
Use a model name from `models.conf`. Add `--dry-run` to preview the change.

Select a continuing member by unique name, qualified path, or staff ID.
Select a `designer` or `reviewer` profile by its exact name.
Each named job uses the saved profile at its next start.

```sh
agents set-model units sol high --member STAFF_ID --account codex2 --request-id R --dry-run
agents set-model units --member STAFF_ID --remove-override
```

The combined preview reports the numbered account, selected profile, request ID, and preview ID.
Combined submission is unavailable in Phase 1. It uses the same request ID and adds `--preview-id P`.
The removal command reports the profile that the member inherits.
To retry a removal, use the same `--request-id` and `--preview-id`.

---
description: Set or preview a role's model profile.
argument-hint: 'ROLE [MODEL [EFFORT]] [--member MEMBER] [--remove-override] [--account ACCOUNT] [--request-id ID] [--preview-id ID] [--dry-run]'
---

Run `agents set-model $ARGUMENTS`. Relay its output.

`/set_model producers fable high` saves the producer default and updates each live producer that inherits it.
Use a model name from `models.conf`.
The command saves `family:model:effort` under `role` or `role.name` in `[roles]`.
A staff worker uses `worker.staff-id`. The command puts the requested family first and keeps the other family entry.
`/set_model designer astra xhigh` saves the design default.
`/set_model reviewer astra xhigh` saves the review default.
The next designer or reviewer job uses the selected profile. An active job keeps its launch profile.
The command reports each session that it cannot update.

Use `--member NAME` to select one member, or a named test profile for design or review.
Select a namesake unit by staff ID or `SHOWRUNNER/UNIT`.
A producer, showrunner, unit director or running worker can change between Claude and Codex.
Until the Codex pilot ends, a live unit or showrunner cannot move to Codex.
A worker keeps its staff ID and its open task. A worker with no open task gets the new program at its next task.
Add `--account ACCOUNT` to move the member to that account. Without it, the account of its role applies.
On `pending`, run the same command again.
Use `agents set-model units --member STAFF_ID --remove-override` to remove an override. The member then takes the role default and its program.

Add `--dry-run` to preview a change without saving it.
Without `--member`, `--account ACCOUNT` saves the role default, selects the account for the role and restarts each live session that uses the default.
Until the Codex pilot ends, this form refuses a Codex model for units and showrunners.
Add `--dry-run` to see the sessions that restart. For workers, the account changes for all worker roles.
`--request-id` identifies the request.
Use the same request ID with `--preview-id` to submit or retry a model change.
Use `agents move` to change only the account.

```sh
agents set-model producers sol high --account codex2 --dry-run
```

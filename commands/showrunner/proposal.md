---
description: File and manage a production proposal.
---

# Proposal

On `source`, the production document names the proposal folder. Each proposal has the `proposal` tag.
On `moved`, the List item holds the proposal. The original file stays read-only.
Use the List path or the original file path for `<issue>`.
Use `/showrunner:proposals` to list open proposals.

Use this command for each field change:

```sh
"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/proposal_issue.py" <verb> <issue> …
```

The command locks the proposal. On `moved`, it saves edits under the List lock.
The List item supplies the state. An approval records the unit and approver without changing the state or queue.
Use `close --as-built <path>` or `close --reason <words>` to close the item.
Report failures. Show the List number and title when available.

## File

File style decisions through `style_proposals.py file`.
File other proposals through `/issue` with the tags `[issue, proposal]`.
Store the writer's fixed staff id in `proposed_by`.
Remove `showrunner` and `plan` from proposal frontmatter.
Keep plan details in the unit configuration.
On `source`, use `number <issue>…` for existing files.
On `moved`, use `number --draft-file <draft> <issue>` for a new proposal.
The command gives the List number. It creates no issue file.

Leave ranking fields empty until the user confirms the ranking.
Put the proposed ranking on one `Proposed ranking:` line in the body.
Put alternatives on a separate `Alternatives:` line.
Send the showrunner the issue path and proposed ranking.
Do not present new proposals to the user unless requested.
Use `urgency <issue> --level blocks|soon|normal|later` to set review priority.
Use `--due <ISO>` with `soon`.
Use `mark-important <issue>` when the user calls the proposal important.

## Approve

```sh
… proposal_issue.py approve <issue> --by user --unit <staff id>
```

Use `--by showrunner` for an approval without the user's answer.
The command stores the unit's fixed staff id in `unit`.
The command stores the calling showrunner's fixed staff id in `approved_in`.
A user approval replaces a showrunner approval.
A showrunner approval preserves a user approval.
Readers show current staff names.

On `source`, Review sends the approval command and the user’s words to the showrunner.
Decline records the answer and requests closure.
On `moved`, an old Review form saves the button name and the user’s words on the List item.
An owner change gives no approval.

Use `unapprove <issue> [--dry-run]` from the approving showrunner to remove a showrunner approval.
Only the user's decline removes a user approval.
Use `decline-answer <issue> --words '<user words>'` for a style decision's declined answer.
Use `style_proposals.py complete` after each merge to close completed style decisions.
Use `reopen <issue>` to reopen a closed decision with its recorded answer.

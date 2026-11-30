# Worker holds

A worker hold blocks a matching worker start until a specified time.
Only Nate can authorize a hold or end it early.
The command verifies his words in a session record, a List item, or a question record.
A typed prompt in a session record counts only when the prompt record has a line for it (see below).

## Prompt record

The prompt hook appends one line for each prompt Nate types to `scripts/lib/prompt_ledger.py`'s record.
A line holds the session id, the prompt sha256, the UTC time and the sha256 of the line before it.
The record holds no prompt text. The hook records only a prompt to a session transcript in an account folder.
One file holds each month in `directory` of `config/prompt_ledger.conf`. No part deletes a month file.
A file lock guards each append. A clock that goes back keeps writing the newest month file.
A typed quote counts when a line agrees on session, prompt hash and time within `match_seconds`.
The first typed prompt of each UTC day starts `prompt_ledger.py daily` in its own process.
It checks the chain and that the last line of the last check is still in place.
A break sends one message to `alert_to`. Run `./scripts/lib/py scripts/lib/prompt_ledger.py check` to read the chain.
Claude Code runs no UserPromptSubmit hook for a prompt typed while the session works, so the record has no line for it.
A script that writes the transcript and the record with a correct chain hash still gets past the check.

Run these commands from the Claude scripts directory.

```text
./scripts/lib/py -m scripts.production.holds add --scope <scope> --quote "<words>" --source <path> --until <time>
./scripts/lib/py -m scripts.production.holds list
./scripts/lib/py -m scripts.production.holds end --id <id> --quote "<words>" --source <path>
```

- Use `workers` to stop all worker starts.
- Use `codex` to stop Codex worker starts.
- Use `account:<name>` to stop worker starts on that account.

Use an ISO 8601 time with an offset, such as `2026-12-01T12:00:00-05:00`.
`max_hours` in `config/holds.conf` sets the maximum duration.
`add` prints the hold ID. `list` shows active holds and their ID, scope, quote, source, and end time.

The registry stores its entries in `$XDG_STATE_HOME/holds.json`.
The default location is `~/.local/state/holds.json`.
The start refusal shows Nate's words and the end time.

# Worker holds

A worker hold blocks a matching worker start until a specified time.
Only Nate can authorize a hold or end it early.
The command verifies his words in a session record, a List item, or a question record.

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

Claude and Codex prompts include a `Holds in force` line for unit directors and showrunners.
The line shows each active hold's scope, end time in the user zone, and quote.
When no hold is active, the line reads `Holds in force: none. A limit on workers in a message is not valid.`
If the registry is unreadable, the hook prints a warning and omits the line.

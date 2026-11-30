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

## Self-edit watch

The Claude and Codex hooks count code edits by unit directors and showrunners.
A Codex patch contributes one edit for each code file it names.
The watch skips plans, as-built docs, memory files, and files in pending fast-track records.
The watch stores each session's edit times, clock start, and push status in `$XDG_STATE_HOME/holds-watch/<session>.json`.

`watch_edit_count` and `watch_minutes` in `config/holds.conf` set the count and time limits.
The clock starts when the count reaches the limit, workers have capacity, and no hold is active.
An unreadable hold registry clears the clock for an episode that still has no push.
The watch checks these conditions on each counted edit.
No timer runs.
The first counted edit after the clock ends sends one phone note if the conditions still apply.
An episode ends after `watch_minutes` without a counted edit.
The watch never blocks a tool call.

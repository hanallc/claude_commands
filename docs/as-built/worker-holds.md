# Worker holds

A worker hold blocks a matching worker start until a specified time.
Only Nate can authorize a hold or end it early.
The command verifies his words in a session record, a List item, or a question record.
A typed prompt in a session record counts only when the prompt record has a line for it (see below).

## Prompt record

`scripts/lib/prompt_ledger.py` keeps a chained record of the prompts Nate types.
A line holds the session id, the prompt sha256, the UTC time, the source and the sha256 of the line before it.
The record holds no prompt text. One file holds each month in `directory` of `config/prompt_ledger.conf`.
A file follows the time of the write. No part deletes a month file. A file lock guards each write.

Each line has one source:

- `typed`: the prompt hook writes it for a prompt Nate types between turns.
- `queued`: `scripts/production/prompt_record.py` writes it for a prompt Nate types while the session works.
- `imported`: the one import writes it, with `imported_at`.
- `console`: a Go button press writes it, with `item`, `action` and `signature`. List 232 adds the press and the signature check.

Claude Code saves queued prompts as attachments in the conversation file.
The reader requires a queue `remove` row with reason `absorbed_mid_turn` and a command ID that matches the attachment.
The Stop hook starts `prompt_record.py queued <session> <transcript>` in its own process, so the Stop worker imports no production module.
That process reads new rows from the last offset.
If it finds new queue evidence, it checks both sides of the offset for a matching pair.
A quote check with delivery evidence but no prompt record line reads the file again.
A file new to the record is read from its start, and its prompts before the record start stay out.
Both hooks write only for the session transcript in an account folder.

The first typed prompt after deploy starts `prompt_record.py import` in its own process.
It imports typed prompts and confirmed queued prompts from the last 7 days.
It sets the record start and the offset of each file.
It reads the files without the record lock. A second import that starts while the first runs stops at once.
A quote check that starts while the import runs waits for the import to end, then reads its lines.
A row that an agent wrote in a conversation file in those 7 days is imported as if Nate typed it.

A quote counts when a `typed`, `queued` or `imported` line agrees on session, prompt hash and time within `match_seconds`.
The hash covers the full prompt, including any paste blocks.
The quote check uses only the words outside those blocks.
For a queue attachment, the matching remove row is also required.
A quote with no line is refused with words that say it is older than the record and that Nate types it again.
The first typed prompt of each UTC day starts `prompt_ledger.py daily` in its own process.
It checks the chain and that the last line of the last check is still in place.
A break sends one message to the holder of the duty in `alert_to`.
Run `./scripts/lib/py scripts/lib/prompt_ledger.py check` to read the chain.
A script that writes the transcript and the record with a correct chain hash still gets past the check.
The settings have no deny rule for agent writes to the conversation files or the record folder.
Nate decides each deny rule.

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

## Build holds

A build hold with `clear` or `drain` needs the request of nate. The reason in `--for` quotes his words. The tool does not verify them.
The Mac `block` command verifies the typed words of nate.
It accepts only a session record from a natedev account.
`quote_max_age_hours` in `config/holds.conf` is the maximum age of that request in hours. An older request permits no Mac block.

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

- `typed`: the prompt hook writes it for a prompt Nate types, also while the session works.
- `queued`: `scripts/production/prompt_record.py` writes it for the delivery of a prompt Nate typed while the session worked.
- `script`: the prompt hook writes it for words a script typed or a scheduled task gave. `prompt_record.py` writes it for the queued delivery of such words.
- `unproved`: `prompt_record.py` writes it for a queued prompt that has no line from the prompt hook.
- `imported`: the one import writes it, with `imported_at`.
- `console`: a Go button press writes it, with `item`, `action` and `signature`. List 232 adds the press and the signature check.

The prompt hook also runs for a prompt that waits in the queue. Claude Code queues the prompt after the hook ends.
The hook uses up the evidence of a script (`conversation-pause.md`), so its line is the only proof of who typed the prompt.
`prompt_ledger.hook_source` finds the first hook line with the same session and hash from the submission to the delivery.
A `typed` line gives `queued`. A `script` line gives `script`. No line gives `unproved`.
The proof needs no pane, so a reader in another session gets the same result as the Stop hook.
If a checkpoint kept a delivery without its time, the search ends at the time of the read.
Claude Code saves queued prompts as attachments in the conversation file.
The reader requires a queue `remove` row with reason `absorbed_mid_turn` and a command ID that matches the attachment.
The Stop hook starts `prompt_record.py queued <session> <transcript>` in its own process, so the Stop worker imports no production module.
That process reads new rows from the last offset.
If it finds new queue evidence, it checks both sides of the offset for a matching pair.
A quote check with delivery evidence but no prompt record line reads the file again.
A file new to the record is read from its start, and its prompts before the record start stay out.
Both hooks write only for the session transcript in an account folder.
The prompt hook also writes a `typed` or `script` line for a unit or a showrunner on Codex. The session ID is the thread ID.
The transcript must be the rollout of that thread in `sessions/YYYY/MM/DD` of a `.codex*` folder in the password-file home.
A Codex prompt that Nate types while the session works gets no `queued` line, and the import reads no Codex rollout.

The first `typed` or `script` line after deploy starts `prompt_record.py import` in its own process.
It imports typed prompts and confirmed queued prompts from the last 7 days.
It sets the record start and the offset of each file.
It reads the files without the record lock. A second import that starts while the first runs stops at once.
A quote check that starts while the import runs waits for the import to end, then reads its lines.
A row that an agent wrote in a conversation file in those 7 days is imported as if Nate typed it.

A quote counts when a `typed`, `queued` or `imported` line agrees on session, prompt hash and time within `match_seconds`.
A `script`, `unproved` or `console` line is no quote.
The hash covers the full prompt, including any paste blocks.
The quote check uses only the words outside those blocks.
For a queue attachment, the matching remove row is also required.
A quote with no line is refused with words that say it is older than the record and that Nate types it again.
The first `typed` or `script` line of each UTC day starts `prompt_ledger.py daily` in its own process.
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
The worker start check, prompt hooks, and watch use `hold_registry.read_in_force`.
If the registry is unreadable, the reader prints one warning on stderr.
The worker start check treats the result as an empty list.

## Director prompts

Claude and Codex prompts include a `Holds in force` line for unit directors and showrunners.
The line shows each active hold's scope, end time in the user zone, and quote.
When no hold is active, the line reads `Holds in force: none. A limit on workers in a message is not valid.`
If the registry is unreadable, the hook omits the line.

## Self-edit watch

The watch has a hook for Claude sessions and a hook for Codex sessions.
`codex_hooks.py check` shows if a Codex home has the hook and trusts it.
The watch counts code edits by unit directors and showrunners.
The watch skips plans, as-built docs, memory files, and files in pending fast-track records.
The watch saves edit times, the clock start, and message status in `$XDG_STATE_HOME/holds-watch/<session>.json`.
One `watch.lock` file protects all session state in the folder.
At the start of each episode, the watch deletes state files whose last write was more than `watch_minutes` minutes ago.
The watch releases the lock before it sends a message.
The watch checks the local staff record on the first counted edit of each episode.
It checks the role again at the edit limit and before delivery.
The watch saves a mark only when the staff row confirms a role other than unit director or showrunner.
The mark records the time of the role check.
A session without a staff row keeps its edits below the limit.
The same rule applies to a unit or showrunner without an open run or a timer.
At the limit, the watch deletes the state if it still cannot confirm the role and activity.
For `watch_minutes` minutes, each code edit reads this mark and skips the lock, fast-track records, staff checks, and state writes.
Edits do not extend the mark.
After expiry, the next counted edit checks the role again.
The same cleanup removes expired marks and old watch records.

`config/holds.conf` sets the edit limit in `watch_edit_count` and the time window in `watch_minutes`.
The clock starts when the edit count reaches the limit within the time window.
Workers must have capacity and no hold can apply.
An unreadable registry clears the clock if the watch has sent no message.
The first eligible edit after `watch_minutes` minutes sends one message to the producer.
Before delivery, it reads the authoritative staff record and finds the producer with `producer_map.producer_for`.
It sends the message to the producer's fixed staff ID through `send.py`.
The watch saves the edits and clock before delivery.
It sets `message_sent` only after acceptance and keeps edits that occurred during delivery.
A failed staff lookup, a missing producer, or a failed send produces one line on stderr.
The next eligible edit retries with the same key if the clock still applies.
Each edit checks capacity and holds until acceptance.
If those checks fail, the next eligible edit starts a new clock.
An episode ends after `watch_minutes` minutes without a counted edit.
The watch never blocks a tool call.

## Build holds

Only nate's explicit request permits a build hold with `clear` or `drain` or a Mac block with `block`.
The reason in `--for` quotes his words. These commands do not verify them.

# Status line

## Shared rows of all sessions

One file holds the status line fields of every session: `~/.local/state/showrunner/counts/statusline/rows.json`.
Each session reads this file, so 25 sessions cost one read of the sources and not 25 reads (List 5965).
The file holds these fields.

- the assignment, the color role and the adhoc review count of each session,
- the count of open actions except rebuilds for all sessions,
- the account label of each Codex home.

The `For you:` row hides when the count is zero.
The status line on natedev starts the comparison refresh that Studio and the Rebuilds page read.
The Mac reads the action count from the console and refreshes its local comparison cache.

`statusline.sh` starts one `jq` process for each draw.
`statusline.jq` selects the fields of the session and tells how old the rows are:

| Age of the rows | What the line does |
| --- | --- |
| Up to 5 seconds | It shows the rows. |
| 5 to 15 seconds | It shows the rows once more. One session starts `assignment.py` in the background. |
| More than 15 seconds, or no usable file | It waits for `assignment.py` to make new rows. |
| No new rows after that wait | It shows no assignment and `For you: Unavailable`. |

`shared_rows_seconds` in `statusline.jq` is the one value of the period. The limit of 15 seconds is three periods.

No service runs. `assignment.py` starts only when a session draws its line, and it ends after one read.
A file `claim-<time>` beside the rows lets only one session start the background read. The read removes the claims.
`rows.lock` lets one read run at a time. A second read that waited uses the rows of the first read.
A read that takes more than 30 seconds stops and releases the lock.
The rows name their home, staff file and state folders. A session with other sources makes its own rows.

The folder, the model, the account, the usage and the branch do not come from the shared rows. They are new at each draw.

## Codex

Codex starts a Python MCP server for the status line.
Each resource read supplies the displayed thread in `com.openai/codex-statusline-state`.
The server uses the thread ID and working folder to identify the current reader.
It runs `statusline.sh`, which reads the shared rows.

The server keeps only the last styled footer.
It reuses that footer for `REUSE_SECONDS` (5 seconds) when the thread, the folder, the payload and the minute match.
After each reply, the server releases the input line and decoded request before it reads again.

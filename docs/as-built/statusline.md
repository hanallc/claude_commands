# Status line

## The own session: new at each draw

`statusline.sh` starts one `jq` process for each draw. These fields are as old as the draw, 0 seconds:

- the assignment and its color role, which `statusline.jq` takes from the staff row of the session in `staff.json`,
- the open review count, which the shell reads from `~/.local/state/adhoc_review/<staff id>`, or `<session id>` with no staff row,
- the folder, the branch, the model, the usage and the account of a Claude session.

A Fable session shows the percent left of the Fable week after the model and the effort, for example `Fable 5.2 high 87.0%` (List 1250).
`statusline.jq` takes it from `weekly_fable` in `by-label.json`, the last saved reading of the account. It has the color of the weekly percent left at that value.
The number stays until the Fable week resets. With no reading, the line shows only the model and the effort.
Between two readings, the Accounts page shows an estimate, so its number can be a little lower.

Nothing draws an idle tab again. Its line stays as the last draw made it, until the next event of that session.
A change by the session itself comes before the draw at the end of its turn, so the line is then correct.
A session with no row in `staff.json` shows `unassigned`.

A new staff session has its row before it starts. After `/clear`, the session gets a new id.
The SessionStart hook then moves the staff row to that id, and the first draw can come before the move.
For this case, `statusline.sh` keeps the last session id of each Herdr pane in `panes/<Herdr session>-<pane>`, beside the shared rows.
A Claude session waits only when it has no row and the last session of its pane still has one.
It draws again each second, for `staff_wait_seconds` (5 seconds) at most. The shell writes the new id before the wait, so a session waits one time only.
A plain session that nate starts in the pane of a staff member also waits one time.
Each other session with no row draws at once: a plain session in another pane, a damaged `staff.json`, or a pane file that the shell cannot read or write.
The read of the shared rows removes a pane file that is more than one day old. The next draw in a live pane writes the file again.

The status line shows no For you row.

## Shared rows of all sessions

One file holds the account label of each Codex home: `~/.local/state/showrunner/counts/statusline/rows.json`.
A Codex footer reads its label there. A session with `CONF_DIR` uses its own file, in a folder of that name below `statusline`.
Only the owner can read the file.

The read that makes the file also starts the comparison refresh. Studio and the Rebuilds page read that comparison on natedev.
On the Mac, the local review server reads it. For this reason a Claude line starts the read too.

| Age of the rows | A Claude line | A Codex footer |
| --- | --- | --- |
| Up to 5 seconds | It starts no read. | It shows the label. |
| 5 to 15 seconds | It starts a read in the background when the comparison is due. | It shows the label and starts a read in the background. |
| More than 15 seconds | It starts a read in the background when the comparison is due. | It waits for the read. |
| No usable file | It starts a read in the background. | It waits for the read. |
| New rows with no label for its Codex home | | It waits for the read. |
| No new rows after that wait | | The draw fails, and the footer server keeps its last good footer. |

`shared_rows_seconds` in `statusline.jq` is the one value of the period. The limit of 15 seconds is three periods.
The rows hold `comparison_due`, the time of the next comparison refresh. It is 0 when a refresh runs or failed.
A Codex footer never shows the label of the Claude config home.
A Codex home with an unreadable `auth.json` keeps its last label.
A home outside `~/.codex*` gets its label from the read of its own footer. Later reads keep that home while its folder exists.
A home whose label cannot be read has an empty label in the rows. Its footer shows no label and uses the periods of the table.

No service runs. `assignment.py` starts only when a session draws its line, and it ends after one read.
A file `claim-<period>` beside the rows lets only one session start the background read. A period has 30 seconds.
A read that succeeds removes the claims that were there when it started. A claim that appears during the read stays for the next read.
A read that fails leaves its claim, so the next try comes in the next period.
`rows.lock` lets one read run at a time. A second read that waited uses the rows of the first read.
A read that takes more than 30 seconds stops and releases the lock.

## Codex

Codex starts a Python MCP server for the status line.
Each resource read supplies the displayed thread in `com.openai/codex-statusline-state`.
The server uses the thread ID and working folder to identify the current reader.
It runs `statusline.sh`. The staff row and the review count are new at each run. The account label comes from the shared rows.

The server keeps only the last styled footer.
It reuses that footer for `REUSE_SECONDS` (5 seconds) when the thread, the folder, the payload and the minute match.
With this reuse, the assignment and the review count in a footer are up to 5 seconds old.
The account label is up to 20 seconds old: 15 seconds in the shared rows and 5 seconds of reuse.
When draws fail, the server keeps the last good footer and adds its age to the first row (List 5670).
After each reply, the server releases the input line and decoded request before it reads again.

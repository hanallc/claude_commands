# Codex status line

Codex selects the `statusline` tool from the `local-statusline` MCP server.
The server provides the resource `ui://local-statusline/footer`.

## Launch and refresh

The local Codex configs start `scripts.statusline.codex_footer` with Python and `runpy`.
The module replaces that process with `scripts/statusline/codex_footer.sh`.
The shell keeps the selected Python path and the working directory.

The shell reads one JSON request per line.
It starts Python with `-I -B -S` and imports the renderer from the same checkout.
The renderer answers one request and exits. Notifications need no reply.

For a resource read, the renderer passes the thread and quota data to `statusline.sh`.
That script checks the session key, file stamps and deadline on Linux.
It uses the saved rows when they match. Otherwise, `assignment.py` builds the rows.
The renderer converts the styled output to the Codex footer.
The existing `codex.render_timeout` value in `config/statusline.conf` limits the shell render.

## Memory and time

Only the shell remains idle. Python can exceed 10 MB during a refresh.
Each request pays the Python startup cost. The server keeps no session history in memory.

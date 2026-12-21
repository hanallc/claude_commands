# Codex status line

Codex starts a Python MCP server for the status line.
Each resource read supplies the displayed thread in `com.openai/codex-statusline-state`.
The server uses the thread ID and working folder to identify the current reader.

The server keeps the row key, parsed rows and styled footer for the current reader.
When the thread or folder changes, the server clears all three caches.
Other threads can remain open in Codex. Their saved rows stay on disk.
When a thread returns, `statusline.sh` checks its saved rows and supplies its key again.

The server checks the watched files and deadline before it reuses parsed rows.
It reuses a footer only when the payload, row key, fields and minute match.
After each reply, the server releases the input line and decoded request before it reads again.

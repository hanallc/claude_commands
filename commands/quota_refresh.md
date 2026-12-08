---
description: Refresh notes after the user resets quota.
---

Send no message to other sessions.

Run `~/.claude/scripts/lib/py ~/.claude/scripts/whoami/agent_notes.py refresh` and report in two or three lines: each account in use's remaining usage, what moved back to Codex if anything did, and that nobody was told. Protocol: `~/.claude/docs/quota_alerts.md`.

With a test role in `QUOTA_TEST_ROLE` and private quota state, refresh keeps the saved family and sends no notices.

---
description: Refresh notes after the user resets quota.
---

Send no notices.

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/whoami/agent_notes.py refresh`.
2. Report the observed account state and remaining usage in two or three lines.
3. Include any restoration that the command reports.
4. State whether the command sent a notice.

With a test role in `QUOTA_TEST_ROLE`, refresh keeps the saved family and sends no notices.
See `~/.claude/docs/quota_alerts.md`.

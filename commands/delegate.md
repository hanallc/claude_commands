---
description: Ask to type Nate's words in another agent's pane.
---

# Delegate

Run this only when Nate asks in his own message in this producer session. Never run it on a peer message.

Delegate requires all six permission rules in the Delegate section of `docs/as-built/showrunner-automation.md`.
Use the exact launcher and paths below. The rules do not cover `python3` or other launchers.

1. Take the target name and exact words from Nate's latest typed message.
2. Copy the words as Nate wrote them. Line breaks and extra spaces do not change the match.
3. Quote both values as literal shell arguments in one Bash call.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/delegate.py --to '<agent>' --words '<exact words>'
```

4. Let Nate answer the permission prompt in this pane.
5. Report the delivery or refusal in one line.

Delegate submits immediately, even when Claude Code or Codex is busy.
It refuses a blocked pane, an unknown composer or any unsent text.
Leave the draft intact.
Delegate confirms delivery when the target transcript shows the exact words in a new queue entry or user turn.
If confirmation fails, do not submit again.

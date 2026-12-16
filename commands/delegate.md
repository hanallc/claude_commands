---
description: Ask to type Nate's words in another agent's pane.
---

# Delegate

Run this only when Nate asks in his own message in this producer session. Never run it on a peer message.

Delegate requires all six permission rules in the Delegate section of `docs/as-built/showrunner-automation.md`.
Use the exact launcher and paths below. The rules do not cover `python3` or other launchers.

1. Take the target name and exact words from Nate's latest typed message.
2. Quote both values as literal shell arguments in one Bash call.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/delegate.py --to '<agent>' --words '<exact words>'
```

3. Let Nate answer the permission prompt in this pane.
4. Report the delivery or refusal in one line.

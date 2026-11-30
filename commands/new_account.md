---
description: Add a Claude or Codex account.
argument-hint: 'claudeN | codexN <login>'
---

# New account

The wizard asks questions and starts logins, so it runs in a terminal, not in a Claude session.
Print these lines for the user, with `$ARGUMENTS` in place, and nothing else:

```text
In a terminal on natedev, run:
    new-account $ARGUMENTS
Before the new-account command exists, run:
    ~/.claude/scripts/lib/py ~/.claude/scripts/accounts/new_account.py $ARGUMENTS
```

User's guide: `~/.claude/docs/accounts.md`, Adding an account.

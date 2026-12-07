---
description: Send a message to all agents.
argument-hint: "<message>"
---

## Message text

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

## Delivery

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --all "From the user (via <your session name>): <message>"`

The command selects all roster groups on both machines, including producers. It arrives at once, also through a pause, a batch hold and a review hold.
It skips workers without an open session and omits them from the report.
The `Sessions not reached` line lists each missed session and its reason.
The footer names the recipient groups and asks them to keep the message within those groups.

Put a role flag after `--all` to give a group its own version. Omit only the part that does not concern that group.
Use `--showrunners "<text>"`, `--units "<text>"`, or `--agents "<text>"`.

One session: `send.py --to <name>`, with `--machine <other machine>` on the other machine (/message). The user: /alert_user.

`/producer:announce` reaches producers. `/showrunner:announce` reaches showrunners. `/unit:announce` reaches unit directors.

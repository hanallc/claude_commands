---
description: Send a message to all agents.
argument-hint: "<message>"
---

## Message text

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

## Delivery

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --all "From the user (via <your session name>): <message>"`

The command selects running sessions with roster delivery addresses on both machines, including producers.
The announcement passes through pause, batch and review holds.
The report counts workers without a delivery address and held design roles on one gray line.
Each machine reads its roster again after the first send pass.
The report marks delivery to a new worker as `sent (started during the send)`.
The `Sessions not reached` line gives the reason for each failed delivery or unreachable machine.
The command exits 0 when all selected running sessions receive the announcement.
The footer names the recipient groups and asks them to keep the message within those groups.

Put a role flag after `--all` to give a group its own version. Omit only the part that does not concern that group.
Use `--showrunners "<text>"`, `--units "<text>"`, or `--agents "<text>"`.

One session: `send.py --to <name>`, with `--machine <other machine>` on the other machine (/message). The user: /alert_user.

`/producer:announce` reaches producers. `/showrunner:announce` reaches showrunners. `/unit:announce` reaches unit directors.

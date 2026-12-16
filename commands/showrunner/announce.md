---
description: Send a message to all showrunners.
argument-hint: "<message>"
---

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --showrunners "From the user (via <your session name>): <message>"`

It reaches every showrunner on both machines. It arrives at once, also through a pause, a batch hold and a review hold. Use `broadcast.py --production <your name> --units` for your production's unit directors.
The `Sessions not reached` line lists each missed session and its reason.
`/producer:announce` reaches producers. `/unit:announce` reaches unit directors. `/announce` reaches all roster groups, including producers.

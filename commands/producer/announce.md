---
description: Send a message to all producers.
argument-hint: "<message>"
---

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --producers "From the user (via <your session name>): <message>"`

It reaches every live producer on both machines and excludes the sender. It arrives at once, also through a pause, a batch hold and a review hold.
The `Sessions not reached` line lists each missed session and its reason.
`/showrunner:announce` reaches showrunners. `/unit:announce` reaches unit directors. `/announce` reaches all roster groups, including producers.

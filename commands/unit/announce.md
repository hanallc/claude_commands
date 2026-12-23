---
description: Send a message to all unit directors.
argument-hint: "<message>"
---

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --units "From the user (via <your session name>): <message>"`

It reaches every unit director on both machines. It arrives at once, also through a pause, a batch hold and a review hold. For one production, put `--production <showrunner>` before `--units`.
When the user's message lifts a pause of all work, add `--unpause` after `--announcement` (see `/announce`). Do not add `--production` then.
The `Sessions not reached` line lists each missed session and its reason.
`/producer:announce` reaches producers. `/showrunner:announce` reaches showrunners. `/announce` reaches all roster groups, including producers.

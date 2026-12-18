---
description: Send a message to all agents.
argument-hint: "<message>"
---

## Message text

Treat `$ARGUMENTS` as the user's message. Send it without changes. Show the command output without changes.

## Unpause

When the user's message lifts a pause of all work, add `--unpause` after `--announcement`.
Do not add it when the message unpauses only some work.
Before the send, the command restarts each producer, showrunner and unit director with a pause or exit record, on both machines.
It uses the `agents resume` path and restarts each parent before its members.
The command refuses `--unpause` with `--production` or `--of`. The report has one line for each restarted director and each failure.
A failed restart makes the command exit 1. The send continues.

## Delivery

`~/.claude/scripts/lib/py ~/.claude/scripts/production/broadcast.py --announcement --from <your session name> --all "From the user (via <your session name>): <message>"`

The command selects running sessions on both machines, including producers.
The announcement passes through pause, batch and review holds.
Each machine reads its roster again after the first send pass for groups that include workers.
The second pass sends to workers that start during the first pass.
It retries a worker only if the first send failed before submission.
The report groups local sessions by role and gives one sent count for the other machine.
It marks a worker reached on the second pass as `sent (started during the send)`.
One gray line counts omitted sessions, including workers the roster proves closed.
It also counts workers the second read proves stopped after a failure before submission.
The `Sessions not reached` line gives the reasons for missed sessions and unreachable machines.
It includes workers with unknown or incomplete evidence when the roster has no verified route.
If staff cannot be read, delivery continues to sessions with verified routes.
The report names the staff read failure and the command exits 1.
The last line gives the total number of sessions reached.
The command exits 0 when it reaches all selected running sessions and reports no staff read failures.
The message footer names the recipient groups and asks them to keep the message within those groups.

Put a role flag after `--all` to give a group its own version. Omit only the part that does not concern that group.
Use `--showrunners "<text>"`, `--units "<text>"`, or `--agents "<text>"`.

One session: `send.py --to <name>`, with `--machine <other machine>` on the other machine (/message). The user: /alert_user.

`/producer:announce` reaches producers. `/showrunner:announce` reaches showrunners. `/unit:announce` reaches unit directors.

---
description: Change a waiting unit's build priority.
---

Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/build_queue.py $ARGUMENTS --words "/build:bump $ARGUMENTS"`.
Show its output in a `text` block.
Use `/build:page` for the Builds page.

`--words` carries the user's command as the reason for the bump.
When the merge unit uses nate's standing permission, pass `--words "the merge unit can bump at will"`.
A session must supply `--words` for a bump or clear.
A plain shell without `--words` records "typed by nate in a plain shell".

`<position|session|folder>` selects a waiting step or a kept place and records a bump for its unit.
A step with no unit, such as a showrunner's run, moves alone to place 1, as a drag on the Builds page does.
`clear` records a request to empty the priority list.
`clear <unit>` records a request to remove one unit.
The command prints `recorded` and the record id.
The queue applies the record on its next pass.
A unit already in the list keeps its place.
The Builds page shows the actor and the words for each active priority.
It also shows records that wait or could not apply.
An unmatched selector or unknown unit exits 3 with a refusal.
A bare `/build:bump` prints the usage and the Builds page link.
These controls work from any session or a plain shell.

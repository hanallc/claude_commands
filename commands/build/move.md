---
description: Move a waiting run to a named place.
argument-hint: "<position|session|folder> [--place <n>] --words \"<nate's words>\" | --grant <id> | grant … | revoke …"
---

Run `~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/build_move.py $ARGUMENTS`.
Show its output in a `text` block.
Use `/build:page` for the Builds page.

A move puts one exact waiting run, or one kept place, at the place that `--place <n>` names, as a drag on the Builds page does.
The place number is the one the Builds page shows. Without `--place` the run goes to place 1.
A place past the end puts the run last.
Other runs of the same unit keep their places.
The move ends when the run starts, is cancelled or exits.

Each move needs nate's approval in one of two forms:

1. `--words "<nate's words>"`: nate's own words for this move. Copy them exactly. Never write words for nate.
2. `--grant <grant id>`: a grant that nate gave to your staff id. The grant must name the run's unit, be in its period, and have moves left.

`grant <staff id> --units <unit,...> [--start <time>] [--end <time>] [--count <n>] --words "<nate's words>"` records a grant.
A grant needs `--end`, `--count` or both. A time with no zone is in the user's zone.
`revoke <grant id> --words "<nate's words>"` ends a grant.

A merge test run stays in the merge test group, and other runs stay behind that group.
The command prints `recorded` and the record id.
The queue applies the record on its next pass.
The Builds page shows the move on its row, with who asked and nate's words.
The page shows a refusal only while the run or kept place waits.
A later record that the queue applies for the same actor also clears the refusal.
A new move of the same run replaces its earlier move.
An unmatched selector exits 3 with a refusal.
A bare `/build:move` prints the usage and the Builds page link.

nate's drag on the Builds page is a separate control. It stays nate's own.

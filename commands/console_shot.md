---
description: Compare one part of the Builds page on origin/main and a branch.
---

Run in the background on natedev outside the build queue.

`~/.claude/scripts/lib/py ~/.claude/scripts/review_links/console_shot.py --branch <branch-or-commit> --page builds --part '<CSS selector>' --out <folder> $ARGUMENTS`

Each picture uses the page code of its own commit. Commit the change before you run the command.

Options include repeated `--click`, `--hover`, `--width`, `--height` and `--data <folder>`.
Use one reading for both pictures. For feed changes, supply `before/memory.json` and `after/memory.json` with equal read times.
Put `report.json` at the top or in both folders.
Put the program memory charts in a `program_memory` folder at the top, or in each of the two folders.
For scheduled logs, put `scheduled-logs.json` in the data folder. Map each timer name to its list of example runs.
Read the last JSON line for the paths or failure reasons.

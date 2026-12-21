---
description: Set the unit's queued work outside its plan.
argument-hint: "add <text> [--after <work>] | done | clear | show"
---

# Queue

Use this in the unit director session. The script finds your unit from your staff row.
The list holds work that comes after the current work outside the plan.
The showrunner sees its first item and the count of later items in `/showrunner:units`.
The queue only stores this list and wakes nobody; for a timed action, use a scheduled wakeup.
Queued also shows unfinished plan phases, excluding done and open phases.
After the move of your work to the List, the same commands act on List items.

## Steps

1. Run the script for the requested action:
   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py add --text "<item>" [--after <work>]
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py done
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py clear
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py show
   ```
   `add` appends an item. `done` removes the first item. `clear` removes all items.
   `--after` names the work the item waits on: a commit, a branch, or `<unit>/<phase>`.
   The showrunner then sees the state of that work, or `ready:` when it is on main.
   `show` reads the list. Each action prints the remaining list in order.
   After the move to the List, each line also names its item.
   - `add` makes a Queued item. Text that starts with an item, for example `List 12`, uses that item.
   - `add --after` also takes an item, for example `L12`.
   - `done` starts the first item. Run it when you open the work.
   - `clear` closes only waiting items that `add` made.
   - If an `add` gives no reply, run `show` before you add again.
2. Print the result. Report a non-zero exit as one error line.

The script stores the list at `~/.local/state/unit-queue/<staff id>.json`.
After the move, `<staff id>.list.json` in the same folder names the item of each entry.
`UNIT_QUEUE_STATE_DIR` sets a different folder.

---
description: Set the unit's queued work outside its plan.
argument-hint: "add <text> [--after <work>] | done | clear | show"
---

# Queue

Use this in the unit director session. The script finds your unit from your staff row.
The list holds work that comes after the current work outside the plan.
The showrunner sees its first item and the count of later items in `/showrunner:units`.
The queue wakes nobody. Use a scheduled wakeup for a timed action.
Queued also shows unfinished plan phases, excluding done and open phases.

## Steps

1. Run the script for the requested action:
   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py add --text "<item>" [--after <work>]
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py done
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py clear
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/unit_queue.py show
   ```
   Before the move to the List, `add` appends an item. `done` removes the first item. `clear` removes all items.
   `--after` names the work the item waits on: a commit, a branch, or `<unit>/<phase>`.
   The showrunner then sees the state of that work, or `ready:` when it is on main.
   `show` reads the list. Each action prints the remaining list in order.
   After your unit moves to the List, each line includes the List item number.
   - `add` creates a Queued item. Start the text with an existing item number, such as `List 12`, to use that item.
   - `add --after` also accepts a List item number, such as `L12`.
   - Run `done` when you open the first entry. It starts your unit's Queued item.
   - `clear` closes only New or Queued items that the queue created and your unit still owns.
   - If `add` gives no reply, run `show` before you repeat the command.
2. Print the result. Report a non-zero exit as one error line.

Before the move, the script stores the list at `~/.local/state/unit-queue/<staff id>.json`.
After the move, `<staff id>.list.json` in the same folder maps each entry to its List item.
`UNIT_QUEUE_STATE_DIR` sets a different folder.

---
description: Show, set, or clear your top priority item.
argument-hint: "[item number] [--clear]"
---

Show the item with `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py top-priority`.
Set the item with `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py top-priority --id <item number> --user-words "<nate's exact words>"`.
Clear the item with `~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py top-priority --id <item number> --clear --user-words "<nate's exact words>"`.
Put `--id` first after `top-priority` for each change.
Run a change only when nate asks for it and can answer the permission prompt.
Show the script output unchanged.

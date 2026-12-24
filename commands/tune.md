---
description: Publish an approved config value.
---

**Usage:** `/tune <file> <key> <value>` (file is the config stem)

**Arguments:** $ARGUMENTS

Only the user approves a value change. A session that wants a change asks the
user in one line, then runs this command only on the user's go. Moving a value
from code to config with the same value needs no go and does not use `/tune`.

Run `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/tune.py" <file> <key> <value> --why "<one line>" --user-words "<the user's own approval words>"`.
Pass arguments as separate, quoted shell arguments. On the Mac the script
forwards them to natedev. It checks the key and limits, then writes the value
live on natedev and on the Mac at once. It starts each reader that
`config/live_settings.conf` names for the file. Then it puts the row on the
waiting list for main and stops: it does not commit or push. The next merge
push adds the row to main and pulls the Mac. When no merge runs, the notes
timer does it. Main never moves under a running merge because of a Save. The
Mac write has a time limit. An asleep Mac keeps a queued write. A watcher on
natedev sends it as soon as the Mac answers. Run no test or gate. Add no
approval step after the user's go.

If `<key>.<host>` also exists, the script refuses `<key>` and names both lines.
Name the exact key, such as `sweep_free_floor_gib.mac`, to change that line.

In a file with sections, such as `models`, name the row `<section>.<key>`:
`tune.py models code_mode.unit true` changes `unit` in `[code_mode]`.
A section and a key can each contain a dot, as in `codex.agents.gpt-6.2-sol` and `roles.worker.review`.
The key alone works only when one section has it. When two or more sections
have it, the script refuses the key, names each full name, and writes nothing.
The output, the waiting row and the commit use the full name.

The commit records who ran the change in a `Changed-By:` line: the agent's
staff name and session, or `nate at a terminal` when no agent session runs it.
Do not pass `--changed-by`: the console and the Mac forward set it.

Report the script's result. Exit 0 means the value is live and its row waits
for main (`main: waiting; the next merge or the notes timer adds this row`).
Exit 2 means a refusal. Exit 1 means the Mac forwarding failed.
`already <key>=<value>` means the value needs no edit, and nothing else runs.

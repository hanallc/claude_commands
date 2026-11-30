verify · review · item 542 one-time /dev/shm removal command

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type that the change adds or changes.
Named single tests only; I queue the module set. This review runs no tests.

Folder: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/cmd (`remove_listed.py`, `test_remove_listed.py`). Make no edits.
The work order: fix5_prompt_1.md and fix5_prompt_3.md in /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/. fix5's reply: fix5_reply_3.txt in the same folder.
The command will remove 516 entries under /dev/shm. A wrong removal is lost work. Read every line.

Check:
1. The command can remove nothing that is not a literal line of the list file, directly under `/dev/shm`, and of a known form. No pattern, glob or expansion.
2. Each check runs at the moment of the removal of that entry, and any doubt keeps the entry: real path, owner, lock by device and inode, cwd, open files, maps, TMPDIR/TMP/TEMP, command line, and 60 minutes for an entry without a lock.
3. Races: the time between the last check and the removal. Name what a new user of the entry could lose.
4. The record line is written before the removal, in the form of `docs/as-built/removal-by-hand.md` (in /home/natepiano/.claude). fix5 says a record line can stay when a final check keeps the entry. Is that correct, and is it marked?
5. `--go` needs `--yes`; dry run is the default; `--limit` works; the removal follows no link inside the entry; side files go only after their folder.
6. The tests prove each check.

Report P1, P2 and P3 findings with file:line. End with `DONE <uuid>`.

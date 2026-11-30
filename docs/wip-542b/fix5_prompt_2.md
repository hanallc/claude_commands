verify · fix · item 542 removal command: three changes from bob (11:33 PST)

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type you add or change.
Named single tests only; I queue the module set.

Add these to the work of /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix5_prompt_1.md, in the same folder:
1. Remove the Chrome fetcher files from the known forms. They stay on disk.
2. The process check also reads `/proc/<pid>/maps`. A mapped file in the entry keeps it. This is what the existing borrower scan does; read `scripts/lib/build_copies.py` in /home/natepiano/.claude for its form.
3. Entries of unknown form stay. The command keeps and prints them, as before.
Add one named test for a process with a mapped file in the entry.
The reviewed list is /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/list_516.txt (516 literal paths). Do not run the command on it.
Use the same reply file. End with `DONE <uuid>`.

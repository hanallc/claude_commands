verify · fix · item 542 removal command, bob's three points (11:50 PST)

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type you add or change.
Named single tests only; I queue the module set.

Add to your round 2 in the same folder:
1. The private name is directly in `/dev/shm`, so the rename is one step on the same file system. Name its form in the record line.
2. If a check fails after the rename, rename the entry back to its first name, write the result line `kept: <reason>`, and go on with the next entry. An entry never stays under the private name without a result line. If the rename back fails, write `partial: <reason>` with both names and stop the run.
3. Keep the command small. Its only inputs: the list path, the default dry run, and `--go "<who, when>"`, which carries the yes for record field 8. Remove `--limit` and `--yes`. The first run of 3 entries uses a list file of 3 lines.
Update the tests to match. Run each named test one at a time, and basedpyright on both files.
Reply file: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix2_reply_5.txt, with the full report in the final message itself. Add no signal handler: an interruption after the rename stays a known limit; print the private name form so a person can find it. End with `DONE <uuid>`.

verify · fix · item 542 removal command round 2

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type you add or change.
Named single tests only; I queue the module set.

Review: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/review_reply_2.txt. Same folder (`t542b/cmd`), same two files. Make no commit. Do not run the command on /dev/shm.

Fix at the cause, in this order for each entry:
1. P1.1 lock: for an entry with a `.lock` file, take its exclusive lock without waiting (`flock LOCK_EX|LOCK_NB`) and hold it until the folder is gone. A busy lock keeps the entry. Do not create a missing lock file. Unlink the lock file last, while you still hold it.
2. P1.2 identity: rename the entry, inside `/dev/shm`, to one private name (for example `.removing-<name>-<pid>`), with no replace of an existing name. Then check that the renamed directory has the device and inode of the reviewed entry. A new user of the old path then cannot reach it.
3. After the rename, run the full checks again on the renamed directory: the process scan (cwd, open files, maps, TMPDIR/TMP/TEMP, command line, under the old and the new path), and the 60-minute check of every file for an entry without a lock. On any doubt, rename it back and keep it.
4. Remove the renamed directory with a removal that follows no link and refuses a mount inside it.
5. P1.3: resolve process paths with `os.path.realpath`, not by collapsing `..` first.
6. P2.4: the audit record. Keep the eight-field line before the removal. After the outcome, write one more line for the same path with the result: `removed`, `kept: <reason>`, or `partial: <reason>`.
7. P2.5: add named tests for a different owner, an open file descriptor, each of TMPDIR/TMP/TEMP, a link inside the entry (its target stays), a change after the audit write (the entry stays), a busy lock, the rename identity check, and the result line.
8. P3.6: `t542b/shm_scan.py` is the record of how the list was made. Leave it; the command does not use it.

Run each named test one at a time, and basedpyright on both files: 0 errors and 0 warnings.
Reply: each item with file:line and its test results, in the final message itself. Reply file: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix2_reply_4.txt. End with `DONE <uuid>`.

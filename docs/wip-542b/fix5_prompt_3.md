verify · fix · item 542 removal command, after your stop

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type you add or change.
Named single tests only; I queue the module set.

Your stop was right. Decisions:
1. `remove_listed.py` holds the only copy of the checks. Delete `shm_scan.py`; its `--dry-run` output replaces the scan. Fix the gaps you found in it: compare device and inode for the lock, read process paths fully, and keep an entry on any unreadable file or process path of the current user.
2. Record field 5 (ended run): `lock free; process scan clean` or `no lock; unchanged 60 min; process scan clean`.
3. Record field 6 (nothing only in the folder): `temporary test data: <form>`.
4. Add bob's three changes (11:33 PST):
   - The Chrome fetcher files are not a known form. They stay.
   - The process check also reads `/proc/<pid>/maps`. A mapped file in the entry keeps it. See `scripts/lib/build_copies.py` in /home/natepiano/.claude for the borrower scan form.
   - Entries of unknown form stay, and the command prints them.
   Add one named test for a mapped file in the entry.
5. The reviewed list is /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/list_516.txt. Do not run the command on it.

All other parts of fix5_prompt_1.md in the same folder stand. Reply in /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix5_reply_3.txt. Put the full report in the final message itself, not only in a file. End with `DONE <uuid>`.

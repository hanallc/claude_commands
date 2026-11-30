verify · review · List 542 tip B: read-only list of the old /dev/shm folders

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type that the change adds or changes.
Named single tests only; I queue the module set. This task runs no tests.

Read only. Make no edit. Remove, move, lock or open for write no /dev/shm entry. Do not touch a running process.
Source: /home/natepiano/.claude (main bd16f99602).

builds, 11:24 PST: the `shm-moved` folder is removed. The 44 source folders in /dev/shm stay for item 542. bob reads the list before any removal.
bob's rule: a folder is removable only when its lock is free and an item 452 end record names it. A free lock and the end record together prove that its run ended.

Make one table, one row for each /dev/shm entry:
1. Name, owner, size (`du -sh`), and modification time in PST.
2. Kind: gate suite (`g-*`, `t-*`), `gate-recovery-*`, `mg-*`, other test folder, or not a test folder.
3. Lock state: free, held (with the holder pid and its command if visible), or no lock. Use a non-blocking test that does not create or change a lock file. If no safe read-only test exists, say so, and do not test.
4. Item 452 record: start only, start and end, or none. Use `./scripts/lib/py -m scripts.test_times.gate_record /dev/shm` or the code that it reads, with file:line.
5. Verdict: removable, keep (with reason), or not ours.

Then give:
- The totals: removable count and size, keep count and size.
- The exact removal command for the removable rows, from existing code if one exists (file:line). Do not run it.
- Any row that nate's move run (pids 319546, 324769, 324770) holds or reads.

Reply in /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix2_reply_1.txt. End with `DONE <uuid>`.

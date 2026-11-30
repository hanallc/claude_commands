verify · fix · item 542: one-time removal command for the reviewed /dev/shm list

We believe in three gods: Simple, Fast, Beautiful. Correctness is the floor beneath them. When two conflict, they rank in that order.
Type design: follow ~/.claude/docs/type_design.md for each type you add or change.
Named single tests only; I queue the module set.

Folder: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/cmd. It is outside the repository. Write only `remove_listed.py` and `test_remove_listed.py` there. Make no commit. Do not touch /dev/shm or any process. Do not run the command on /dev/shm.

Why: nate, Nov 27: "i want the memory reclaimed. i don't want this complexity or this manual process." bob decided form (b) with these conditions. Do not change them.

Read `shm_scan.py` in the same folder. It is the read-only scan that made the list. Use its checks. Do not copy them twice: the removal command imports them or holds the only copy.

`remove_listed.py`, Python 3 standard library only, no sudo:
1. Input: one list file, one literal absolute path per line. No pattern, no glob, no variable expansion. `--dry-run` is the default. `--go` removes.
2. Before each removal, check each condition at that moment. On any doubt, keep the entry and print it with the reason:
   - the path is directly under `/dev/shm` (one component), and `os.path.realpath` gives the same path, with no link;
   - the form is a known form: `t-`, `g-` (8 characters), `fc-`, `targeted-test-`, `mg-`, `merge-gate-`, `phase-*-gate-`, the Chrome fetcher files `com.google.Chrome.chrome_chrome_url_fetcher_*`;
   - the owner is the current user;
   - for a form with a `<name>.lock` file: the lock is free. Read `/proc/locks` and compare device and inode. Do not take or create a lock;
   - no live process has the entry as its cwd, an open file in it, a `TMPDIR`/`TMP`/`TEMP` under it, or its path in its command line;
   - for an entry with no lock file: no file in it changed (mtime or ctime) in the last 60 minutes.
3. For each entry, write one record line to `~/.local/state/removal-lists/by-hand.log` before its removal, in the tab form of `docs/as-built/removal-by-hand.md` (read it in /home/natepiano/.claude). Field 3 is `reviewed list <list file>`. Field 8 comes from `--yes "<who, when>"`, which `--go` requires.
4. Remove the folder, then its `<name>.lock` and `<name>.lease.json` files. Remove nothing else.
5. `--limit N` removes at most N entries. The first run uses `--limit 3`.
6. Print at the end: counts and bytes by form for removed, kept (with reasons) and refused entries, and `df` of /dev/shm before and after.
7. No background job, no signal handler, no retry.

`test_remove_listed.py`: the checks take a root folder argument only from the test. Cover with named tests: a link, a nested path, an unknown form, a held lock, a process with its cwd in the entry, a recent file in an entry without a lock, a good entry with its side files, the record line before the removal, and `--limit`.

Run each named test one at a time. Run basedpyright on both files: 0 errors and 0 warnings.

Reply: what each part does with file:line, the named test results, and any point you stopped on, in /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/tamain/t542b/fix5_reply_1.txt. End with `DONE <uuid>`.

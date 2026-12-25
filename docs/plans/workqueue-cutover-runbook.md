# Switch the List model

The sneezy director runs these commands from one shell on natedev.
simone reads the reports, decides whether to release or restore, and sends the messages to nate.

Three full runs on fresh sealed copies gave these times: two on 2026-12-23, and one on 2026-12-25 (commit a3e19c5b22).
The sealed copy has one server. The live run also restarts the server on the Mac.
Expect the times of Dec 25. The load on natedev is higher now than on Dec 23.

| Part | Row | Dec 23, two runs | Dec 25, one run |
| --- | --- | --- | --- |
| Drain | 2 | 1.0 to 1.2 s | 18.3 s |
| Backup | 3 | 1.9 to 2.2 s | 1.8 s |
| Change | 4 | 13.7 to 13.9 s | 34.7 s |
| Check | 5 | 3.7 to 4.1 s | 7.2 s |
| Switch and restart | 6 | 2.7 to 2.8 s | 7.8 s |
| Read checks | 6 | 14.3 to 15.1 s | 35.4 s |
| Total stop, rows 2 through 6 | | 38.1 to 38.7 s | 105.4 s |
| Restore, with the server restart | 2 | 2.7 to 15.4 s | 5.7 to 43.6 s |

The longest stop is 887 s for a run that passes, and 1491 s for a run that restores.
These times are the sums of the time limits and of the times at a load of 130 to 145 on natedev.
They do not include the restart command on natedev, which has no time limit.

The stop continues until simone decides and the director runs row 7.

Do the rows in this order on Dec 26. All times are +07.

| Time | Row | Main |
| --- | --- | --- |
| 10:30 to about 12:00 | 1A, validate the release | can change |
| 12:30 | 0, read the facts of the two Macs, at the same time as row 1B | must not change |
| 12:30 to about 13:45 | 1B, prove the release | must not change |
| 14:00 to about 14:10, or later if row 1B is not complete | 2 through 7, the stop | must not change |
| after row 7 | 8 and 9 | can change |
| after row 9, when nate is here and workqueue says so | 10, move the owners sleepy and cables | can change |

## 1A. Validate the release

Do this on Dec 26 from 10:30 +07. The five runs and the compare end at about 12:00 +07.
Main is not held. A commit on main in this time does not stop these runs.
This row finds faults early. Row 1B does the same runs again on the last commit.
R1 is the commit of main at the start of this row.

1. This row can run before nate approves the report of `APPROVED`. Row 2 cannot start before his approval.
2. Wait for workqueue to confirm the change from dopey on main.
   During a stop, the page must read queue order files from the backup.
3. Confirm that main includes `list_copy.py validate --part` and the compare rules of commit a23db51f5b8627bf3098f375efc899154f3cff01.
   `git -C ~/.claude merge-base --is-ancestor a23db51f5b8627bf3098f375efc899154f3cff01 HEAD` must end with exit 0.
4. Confirm that main includes `workflow_scan_job.py start` from step 28.
5. Confirm that main includes each commit in this list.
   `git -C ~/.claude merge-base --is-ancestor <commit> HEAD` must end with exit 0 for each commit.
   - ce49e7e01d1fa7111f8a06884bb533262aea9ac5: List 6410. The Description shows the words that filed the item.
   - 6b5069b6422b80f94bf8e44866257b908138f8cd: the copy tool approves only the Plan document that the operation wrote.
   - 12b82c009bb4461acc7be44a6f65e7dee3789e03: the picture step waits for a slow Studio page.
   - f5c316e95cea9bd54a4071938646fdcc9a63fff5: the copy tool reads an item only after Studio shows its current details.
6. Check each marked command against today's main before the stop. Run the scan start only in row 8.
7. `APPROVED` is the first final run of happy, on commit 5c9b03a4e5413b2da65cb47e3646daeb63981be3. It has one folder for each part.
   Its parts started at different times, so each part has its own start number and its own copy time.
   The start numbers are: base 6425, work 6425, plans 6430, flow 6434 (`start_numbers.json` beside the folders).
   Only `work` and `flow` use the copy time.
8. Use a unit worktree whose HEAD is R1, and use its path as `W`.
   The `list_copy.py` commands stop with exit 1 in `~/.claude`. They run only from a worktree.
9. Use your run folder as `RUN`.
10. Keep the report folder outside the List stores. The `mktemp` command creates it there.

Set the values. Stop if the two commits are different:

```sh
R1=$(git -C ~/.claude rev-parse HEAD)
W='<path of the worktree>'
APPROVED='/session/happy/task-report/full3-parts'
APPROVED_TIME_WORK='2026-12-25T19:52:13+07:00'
APPROVED_TIME_FLOW='2026-12-25T20:36:41+07:00'
RUN='<path of your run folder>'
git -C "$W" rev-parse HEAD
REPORT=$(mktemp -d "$HOME/list-cutover.XXXXXXXX")
printf '%s\n' "$R1" "$REPORT"
cd "$W"
```

The row has five runs: the proof of the cutover and the four parts of the validation. Each is its own detached run.
Do not put the parts in one run. One run with all parts reached its memory limit of 8 GiB on Dec 25.

Rules for the five runs, in this row and in row 1B:

1. Never have more than two of the five runs at the same time.
2. Start `flow` and the proof first. When a run ends, start the next one: `plans`, then `work`, then `base`.
3. Before each start, read `free -g`. Start only if the `Mem` line shows 12 or more `available` and the `Swap` line shows 6 or more `free`.
   If not, wait and tell workqueue.
4. Read `free -g` every 5 minutes during the runs. If less than 8 GiB is `available`, stop the run that started last:
   `scripts/lib/py scripts/agents/detached_runs.py stop --reason "Less than 8 GiB of memory is available" <run id>`.
   Start it again when rule 3 permits it. Before a second start of a part, move its old report folder away, as in step 3.
5. Look for a waiting notice two times for each part: directly before its start and about 3 minutes after it.

Set the two values of this row:

```sh
STAGE=1A
OUT="$REPORT/validation"
```

Start the proof one time. Read `free -g` first:

```sh
# Director, check this command on today's main before the stop.
free -g
scripts/lib/py scripts/agents/detached_runs.py start --session-dir "$RUN" --label "cutover proof" -- scripts/lib/py scripts/list_copy/list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/cutover_proof.py
```

Do steps 1 to 4 for each part, in the order of rule 2.

Step 1. Set `PART` to the next part. Read the memory, and look for an assignment notice that still waits in the live List. The commands only read:

```sh
PART=flow
free -g
scripts/lib/py /session/worktree-43/workqueue-bashful-phase-7/waiting_notices.py
echo "notices rc=$?"
```

Expect `notices rc=0`. With `rc=1`, wait one minute and look again. With `rc=2`, the command found no List: stop and tell workqueue.

Step 2. Start the part:

```sh
# Director, check this command on today's main before the stop.
mkdir -p "$RUN/tmp/$STAGE/$PART"
scripts/lib/py scripts/agents/detached_runs.py start --session-dir "$RUN" --label "validation $PART" -- scripts/lib/py scripts/list_copy/list_copy.py validate --parent "$RUN/tmp/$STAGE/$PART" --report "$OUT/$PART" --part "$PART"
```

Step 3. About 3 minutes after the start, look in the copy of the part. A notice can come between the first look and the copy:

```sh
scripts/lib/py /session/worktree-43/workqueue-bashful-phase-7/waiting_notices.py "$RUN/tmp/$STAGE/$PART"
echo "$PART notices rc=$?"
grep -H . "$RUN/tmp/$STAGE/$PART"/list-copy-*/root"$HOME"/.local/state/showrunner/*/list/.next-number
for F in "$RUN/tmp/$STAGE/$PART"/list-copy-*; do
  echo "$PART $(date -Iseconds -d "$(stat -c %w "$F")")"
done
```

Expect `rc=0`. With `rc=2`, the copy is not there yet: look again after one minute.
With `rc=1`, the copy took a waiting notice, and the compare of this part would show a false difference.
Stop only that part and give the reason. Then move its report folder away, and do steps 1 to 4 for it again:

```sh
scripts/lib/py scripts/agents/detached_runs.py stop --reason "The copy took a waiting assignment notice" <run id of the part>
mv "$OUT/$PART" "$OUT/$PART-stopped-$(date +%H%M%S)"
```

Use the `mv` command before each second start of a part, for any reason. `validate` accepts a folder that exists, and the files of two runs would mix.
The time at the end keeps each old folder separate. If `mv` prints "No such file or directory", the stopped run wrote no report: continue.

Step 4. Write two values of this part in the report now. Each part has its own values, and the copies can be gone after the run.

- The next List number. The `grep` prints the number of the two copies. One copy stays unused during the run, so its number does not change.
  The unused copy has the lower number. If the two numbers are the same, use that number.
- The copy time. It is the lower time that the last loop prints.

After a second start of a part, use only the folders of the new start.

Each part must end with exit 0. The times and the memory of Dec 25, with a high load on natedev:

| Part | Time | Most memory |
| --- | --- | --- |
| base | 17 min | 4.8 GiB |
| work | 27 min | 2.5 GiB |
| plans | 22 min | 2.8 GiB |
| flow | 33 min | 2.6 GiB |

These times are one measurement with the four parts together, without the proof. The proof took 22 minutes.
With two runs at the same time, plan 65 minutes for the five runs. This order has no measurement before this row.
Send the times to workqueue, because row 1B does the same runs.

When the four parts are complete, compare each part with the approved report:

```sh
# Director, check this command on today's main before the stop.
for PART in base work plans flow; do
  scripts/lib/py scripts/list_copy/list_copy.py compare "$APPROVED/$PART" "$REPORT/validation/$PART"
  echo "$PART rc=$?"
done
```

Expect `rc=0` four times. Then read the other lines of each part:

1. "Item numbers of part …: distance N." N must be the number that you wrote for this part minus the start number of the same part in step 7. Two or more distances are wrong.
   `base` and `work` can print "no number compared." That is correct for them.
2. "Late notice only in approved: …" or "Late notice only in new: …" names a real producer whose late notice is in only one report.
   Without such a producer, the compare prints "Late notices: no such producer." A real producer can correctly get or lose its last late item in one day.

These lines do not change `rc`.

Then find the cause of each late notice that is in only one report. Only `work` and `flow` have late notices. The commands only read.
Set the two copy times that you saved:

```sh
TIME_WORK='<copy time of work>'
TIME_FLOW='<copy time of flow>'
scripts/lib/py -B /session/worktree-43/workqueue-bashful-phase-7/late_notices.py "$APPROVED/work" "$APPROVED_TIME_WORK" "$REPORT/validation/work" "$TIME_WORK"
echo "work late rc=$?"
scripts/lib/py -B /session/worktree-43/workqueue-bashful-phase-7/late_notices.py "$APPROVED/flow" "$APPROVED_TIME_FLOW" "$REPORT/validation/flow" "$TIME_FLOW"
echo "flow late rc=$?"
```

- `rc=0`: each notice has a cause. This counts only if the compare also gives `rc=0`.
- `rc=1` with FAULT: stop, and tell workqueue and bashful at once.
- `rc=1` with "ImportError: compare_reports": `W` does not have the compare rules. No notice is lost.
- `rc=2`: bad input. Correct the paths and the times, and run it again.
- An entry with "very near the time of a copy" is not a fault. Read it yourself.

If the copies are gone and you have no copy time, give the command only the part folder. It prints the start time. Subtract 15 seconds.
sneezy sends the lines of the compare and the result of this command to workqueue.
A wrong distance, or a producer line without a reason, stops the start.

The proof must also end with exit 0. It took 22 minutes on Dec 25. Each proof check must print PASS and its time.
Expect no missing operations and no differences in records, outbox, work rows or page results.

If a waiting notice caused a difference, run that part one more time and write this in the report.
On another difference, give simone the new report for a new Go from nate.
On a machine fault, repair it and repeat row 1A. The List still runs the old model.

## 0. Read the facts of the two Macs

Do this 90 minutes before the start: on Dec 26 at 12:30 +07, for the start at 14:00 +07.
The commands only read. They do not stop the List and change no data.
The cutover package is on main since 923d4aa73c. The facts command reads each server one time.
A trial of this row passed for natedev, the Mac and `max` on Dec 25 at 15:52 +07.

First look for a saved answer that did not finish. Use the command and the rule at the start of row 2.

Then compare the checkout on the Mac with natedev:

```sh
cd ~/.claude
git rev-parse HEAD
ssh mac 'git -C ~/.claude rev-parse HEAD; echo "rev-parse rc=$?"'
```

If the Mac shows an older commit, wait 15 minutes for one run of `claude-sync` on the Mac. Then compare again.
With an old checkout on the Mac, the facts command ends with "Mac command failed".
When the two commits are equal, read the facts:

```sh
scripts/lib/py -c 'import time; from scripts.production.cutover import LivePrograms; print(*LivePrograms().facts(time.monotonic()), sep="\n")'
```

The second line of the facts is the Mac. Send these three values to workqueue:

1. `checkout`: the commit of the checkout on the Mac.
2. `loaded`: the revision that the Mac server runs.
3. `started`: the start time of the Mac server.

Expect no error. `checkout` and `loaded` must both be the commit that `git rev-parse HEAD` prints.

Then read the second Mac, `max`. The facts command does not read it. These commands only read:

```sh
ssh max 'git -C ~/.claude rev-parse HEAD; echo "rev-parse rc=$?"; git -C ~/.claude status --porcelain --untracked-files=no; echo "status rc=$?"'
ssh max 'curl -s -m 10 http://100.101.47.74:8765/console/loaded-revision; echo "curl rc=$?"'
```

If `ssh` cannot connect to `max`, write "max does not answer" in the report and continue. A Mac that is off or asleep cannot write.
If `max` answers, expect `rc=0` three times and no changed file.
The commit of the checkout and the `revision` value must both be the commit that `git rev-parse HEAD` prints on natedev.
If a value is different, wait 15 minutes for one run of `claude-sync` on `max`. Then read both values again.
Send the two values to workqueue. `ssh` can exit 0 after a failed command, so read the `rc` lines.

Row 0 fails for the first Mac if its command gives an error, if it does not answer, or if one of its values is different.
Row 0 fails for `max` only if it answers and one of these is true: a command gives an error, a file is changed, or a value is still different after the wait.
Then the cutover does not start and no data changes. The director tells workqueue, and workqueue tells simone at once.
After a repair of a Mac, repeat row 0 from its first command.

Row 0 does not replace the facts command of row 1B. Main can change between the two rows.
Keep the Mac on until row 7 is complete. The run restarts the server on the Mac.
If the Mac does not answer during the run, the run restores the old data and exits with status 1.

## 1B. Prove the release

Do this on Dec 26 at 12:30 +07, at the same time as row 0. Row 0 only reads. R is the commit of main at this time.
The compare ends at about 13:45 +07.
The List stops at 14:00 +07 and opens between 14:05 and 14:10 +07.
Main must not change from 12:30 +07 until row 7 is complete, at about 14:10 +07.
Wait for workqueue to confirm that simone has the word of nate for a still main.
If nate permits a still main only from 13:00 +07, start this row at 13:00 +07 and do these steps:

1. Put `W` on R, as below. Then find the files that changed after R1 with the `changed_files.py` block below, before you start a run.
2. Send the list to workqueue. workqueue decides which runs start on R:
   - Only the proof, about 25 minutes. Row 2 starts at 14:00 +07. The parts and the compare of row 1A count, and there is no compare in this row.
   - All five runs with the compare, about 75 minutes. Row 2 starts at about 14:20 +07.

If nate says no, use the steps "Without that word" at the end of this row.
The start of row 2 waits until each run of this row ends with exit 0. If the runs end after 14:00 +07, the start moves.
Nobody makes a run shorter.

Before the checkout, each run of row 1A must be complete, because the checkout changes the code of `W`.
If a run of row 1A is still active at the start of this row, make no checkout and tell workqueue.

Put the worktree `W` on R:

```sh
R=$(git -C ~/.claude rev-parse HEAD)
git ls-remote origin refs/heads/main
git -C "$W" checkout --detach "$R"
cd "$W"
git rev-parse HEAD
printf '%s\n' "$R"
```

Stop if the three commits are not the same. Set the two values of this row:

```sh
STAGE=1B
OUT="$REPORT/validation-R"
```

Do the five runs again on R, with the rules, the commands and the order of row 1A.
Start the proof one time. Do steps 1 to 4 for each part, and write its number and its copy time in the report.

While they run, find the files that changed after row 1A. The command only reads, and it takes about 3 minutes:

```sh
cat > "$REPORT/changed_files.py" <<'PY'
import subprocess, sys
from pathlib import Path
from scripts.production.affected_modules import dependency_graph

imports, _ = dependency_graph(Path.cwd())
production = "scripts/production/"
todo = [production + name for name in ("cutover.py", "cutover_proof.py", "the_list.py", "change_review.py",
                                       "owner_report.py", "workflow_scan_job.py")]
todo += ["scripts/list_stop/list_stop.py", "scripts/list_copy/list_copy.py",
         "scripts/review_links/serve.py", "scripts/message/send.py"]
assert all(path in imports for path in todo)
loaded = set(todo)
while todo:
    new = imports[todo.pop()] - loaded
    loaded |= new
    todo += new
changed = subprocess.run(["git", "diff", "--name-only", "--no-renames", *sys.argv[1:3]],
                         capture_output=True, text=True, check=True).stdout.splitlines()
for path in changed:
    data = path.startswith(("scripts/", "config/")) and not path.endswith((".py", ".md"))
    print("LOADED" if path in loaded else "READ  " if data else "other ", path)
print(len(loaded), "loaded files,", len(changed), "changed files")
PY
scripts/lib/py "$REPORT/changed_files.py" "$R1" "$R"
echo "changed files rc=$?"
```

Expect `changed files rc=0` as the last line. Each changed file has one of these words:

- `LOADED`: the List programs, the page server or the cutover import this file.
- `READ`: this file is not Python, but a program can read it. Read its change.
- `other`: a document, a test, or a Python file that these programs do not import.

The command does not follow a Python program that starts as a separate process.
Write the list in the report. simone and workqueue read it. With a still main from 12:30 +07, it gives information only: all five runs on R are necessary.

When all five runs are complete with exit 0, compare the four parts with the approved report:

```sh
for PART in base work plans flow; do
  scripts/lib/py scripts/list_copy/list_copy.py compare "$APPROVED/$PART" "$REPORT/validation-R/$PART"
  echo "$PART rc=$?"
done
```

Expect `rc=0` four times. Read the distance and the producer lines as in row 1A.

Then find the cause of each late notice that is in only one report. Only `work` and `flow` have late notices. The commands only read.
Set the two copy times that you saved:

```sh
TIME_WORK='<copy time of work>'
TIME_FLOW='<copy time of flow>'
scripts/lib/py -B /session/worktree-43/workqueue-bashful-phase-7/late_notices.py "$APPROVED/work" "$APPROVED_TIME_WORK" "$REPORT/validation-R/work" "$TIME_WORK"
echo "work late rc=$?"
scripts/lib/py -B /session/worktree-43/workqueue-bashful-phase-7/late_notices.py "$APPROVED/flow" "$APPROVED_TIME_FLOW" "$REPORT/validation-R/flow" "$TIME_FLOW"
echo "flow late rc=$?"
```

Read the result as in row 1A. Send the lines of the compare and this result to workqueue.
A wrong distance, or a producer line without a reason, stops the start.
If a waiting notice caused a difference, run that part one more time and write this in the report.
On another difference, do not start row 2. Tell simone and workqueue.

Then read the facts and the owners:

```sh
cd ~/.claude
scripts/lib/py -c 'import time; from scripts.production.cutover import LivePrograms; print(*LivePrograms().facts(time.monotonic()), sep="\n")'
scripts/lib/py scripts/production/owner_report.py
```

Both checkouts and both servers must show R.
Check the start times. Review open files on natedev. They do not stop the change.

Give simone the owner counts and the items for each producer.
simone gives each producer its items.
Each producer corrects the owner when a named unit does the work.
Keep the owner if the producer does not answer. Correct it after release.

If main changes while nate's word for a still main is in force, do not start row 2. Tell workqueue at once.

Without that word, do this immediately before row 2:

1. Run `git ls-remote origin refs/heads/main`. If it prints R, start row 2.
2. If it prints another commit, wait until `git -C ~/.claude rev-parse HEAD` prints that commit. Set `NEW` to it.
3. Run `git -C "$W" checkout --detach "$NEW"`. In `W`, run `scripts/lib/py "$REPORT/changed_files.py" "$R" "$NEW"`.
4. If a file shows `LOADED` or `READ`, do not start row 2. Send the changed files to workqueue at once. workqueue decides which runs start again:
   - Only the proof, about 25 minutes.
   - All five runs with the compare, about 75 minutes. This applies when a change touches what a List write saves or what an item page shows.

   Set `R="$NEW"`. In `W`, start these runs with the rules and the commands of row 1A. Before each part, move its old report folder away with the `mv` command there.
   Wait for exit 0. After all five runs, do the compare and the late notice check of this row again.
   Read the facts again. Both checkouts and both servers must show the new R. Then do these steps again from step 1.
5. If each file shows `other`, set `R="$NEW"` and read the facts again. Both checkouts and both servers must show the new R. Then start row 2.

## 2. Stop the List

Do not start this row before workqueue confirms that nate approved the report of `APPROVED`.

Before each List stop, look for a saved answer that did not finish. This command only reads:

```sh
find ~/.local/state/showrunner -maxdepth 3 -name '.found-work-*'; echo "find rc=$?"
```

Expect only the line `find rc=0`.
If the command prints a file or a different `rc`, do not stop the List. Tell workqueue at once and wait for the answer.
Nobody removes the file by hand. It holds an answer that the List did not complete.
With such a file, a save of the List can wait for its own lock (List 6380).

Write the start time of this row in the report. Row 7 has a limit of 15 minutes from this time.
simone tells nate. The director starts one command for rows 2 through 6.
Run it once. Use the commands in rows 3 through 6 to inspect the result.

```sh
scripts/lib/py scripts/message/send.py --to user --text-id nate.adhoc --value sender=simone --value title="List cutover" --value description="The List change starts now. New actions will wait."
scripts/lib/py scripts/production/cutover.py run --revision "$R" --report "$REPORT"
RUN_STATUS=$?
printf 'Run status %s\n' "$RUN_STATUS"
```

Expect the operations in progress to end within the drain limit.
New actions wait. A drain failure leaves the data unchanged.

If the tool dies or the report is incomplete, use `restore` for this stop.
A refusal or drain failure only prints the fault. It keeps the previous report.
Use the status command to identify the stop before recovery.

```sh
scripts/lib/py scripts/list_stop/list_stop.py status
scripts/lib/py scripts/production/cutover.py restore
```

Expect `released`. After a change, `restore` returns the files from the backup before release.
The `restore` command always restarts both servers and prints their facts.
Repeat `restore` if a restart fails. After release, it leaves the data unchanged.
On a fault, `run` recovers its own stop and exits with status 1.
It restarts both servers only after the switch.
Check the state before another attempt.

## 3. Check the backup

The director checks the backup time.

```sh
grep 'Backup |' "$REPORT/report.md"
```

Expect a time in seconds. The stop saves the checksums before it records `backed up`.
A backup failure releases the stop without a data change.

## 4. Check the plan

The director reads the plan that the command writes before it enters `changing`.

```sh
cat "$REPORT/plan.json"
```

Expect each item number, title, reasons and the old and new field values.
The save keeps queue places. A new queue entry without a place follows the ordered entries.
A change failure restores the backup.

## 5. Check the records

simone checks the result of the disk read against the stopped records.

```sh
cat "$REPORT/report.md"
```

Expect a count for each reason and no faults.
Check the total stop time and the time for each part.
A record fault restores the backup. Use row 2 for an interrupted run.

## 6. Check both servers and the work reads

The director checks the state. simone checks the program facts and the read results in row 5.

```sh
scripts/lib/py scripts/list_stop/list_stop.py status
```

Expect `switched`. Both servers must show R and new start times.
Do not restart or read `max` in this row. It has no List folder and no model setting. Its List pages, saves and List commands go to natedev, and natedev uses the new model at once.
The List and org chart must load. Each owner read must succeed.
If the report shows a List page notice, simone checks the missing sources before the decision.
A notice alone does not indicate a record fault.
Working items stay Working. The queue keeps its items and gains only the planned entries.
A fault after the switch restores the files and restarts both servers.
If either revision changed, repeat row 1B.
On simone's “restore”, use row 2. simone tells nate the result.

```sh
scripts/lib/py scripts/message/send.py --to user --text-id nate.adhoc --value sender=simone --value title="List cutover" --value description="The List runs the old model again."
```

## 7. Release the stop

The state `switched` alone does not permit release.
The run compares the commit one time, after the switch and the restart. It does not find a later commit on main.
The page servers load a later commit by themselves, and nothing restores the data. So compare by hand before the release:

```sh
git ls-remote origin refs/heads/main
scripts/lib/py -c 'import time; from scripts.production.cutover import LivePrograms; print(*LivePrograms().facts(time.monotonic()), sep="\n")'
```

The commit of main and the `loaded` revision of both servers must be R.
If one is different, do not release. Tell simone and workqueue at once. simone decides.
Without nate's word for a still main, first use steps 2 and 3 at the end of row 1B to see the changed files.

If the List is not open 15 minutes after row 2 started, tell workqueue at once.

Release only if all five conditions hold.

1. The current `run` ended with status 0.
2. The current `report.md` is complete.
3. Its Faults section shows no fault.
4. Main and both servers show R.
5. simone says “release”.

If the tool died or the report is incomplete, use `restore` in row 2.

```sh
scripts/lib/py scripts/production/cutover.py release
scripts/lib/py scripts/list_stop/list_stop.py status
```

Expect `released` and the final stop time in the report.
Then read the Studio page one time, before anybody tells nate that the List is open. The first full read is slow, and nate must not wait for it:

```sh
curl -sS -f -m 300 --retry 5 -o /dev/null -w '%{http_code} %{time_total} s\n' -H 'Sec-Fetch-Mode: navigate' -H 'Sec-Fetch-Dest: document' -H 'Accept: text/html' http://100.103.14.30:8765/console/studio.html
```

Expect exit 0 and one line such as `200 23.3 s`. The command only reads, and it can take 300 s.
With another exit code or status, stop and tell workqueue.
Then read the detail of one closed item with one change, List 326:

```sh
curl -sS -f -m 300 --retry 5 -o /dev/null -w '%{http_code} %{time_total} s\n' 'http://100.103.14.30:8765/console/studio.html?item=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a/L326&detail=1'
```

Expect exit 0 and one line such as `200 1.9 s`. The command changes no List record and marks no answer as read.
With another exit code or status, run it one more time. If it fails again, stop, do not tell nate that the List is open, and tell workqueue. Do not restore after a release.
Row 7 is complete only after both reads.
Each held action applies once. Repair any later fault on the new model.

## 8. Start the daily scan

The copy tool deletes each sealed copy when its command ends.
Keep the reports. The director starts the scan. simone tells nate.

```sh
# Director, check this command on today's main before the stop.
scripts/lib/py scripts/production/workflow_scan_job.py start
scripts/lib/py scripts/message/send.py --to user --text-id nate.adhoc --value sender=simone --value title="List cutover" --value description="The List runs the new model. The daily scan is on."
```

Expect one daily Scheduled item and a send result of `SENT`.
If the start fails, repair it and repeat the start. A second start keeps one item.
Send the result only after the scan starts. Repair later faults on the new model.

## 9. Show the changes that nate can check now

Do this after row 8 is complete. nate can see four changes of the Plan and of the step only after the cutover.
Run each command alone. Stop on an error.

First give the old row C4993 the words and the image of its change. It now says that nate has nothing to check.
Do this before `live`. `live` counts C4993 as one of the four changes, also after a withdrawal.
Do not withdraw C4993: then nate would get three changes, not four.

```sh
scripts/lib/py scripts/production/change_review.py edit --production workqueue --row linus/C4993 --change "The List shows the current step of an item in work" --check "On natedev, open the console List page and look at an item with the Working pill" --see "The step shows beside the pill" --image 9de971d2ed7e
```

The command prints a new image ID. The edit copies `after.png` of picture 9de971d2ed7e to the store of the changes, and the copy gets a random ID.
On a sealed copy on Dec 25, the two files were equal (sha256 160a809845bb…). To check the live copy, use the printed ID:

```sh
sha256sum ~/.local/share/review-links/images/9de971d2ed7e/after.png ~/.local/share/review-links/change-images/<printed ID>/image.png
```

Then add the other three changes:

```sh
scripts/lib/py scripts/production/change_review.py live --merged 9ab86b80bc --step cutover --repo ~/.claude --production workqueue > "$REPORT/live.txt"
echo "live rc=$?"
cat "$REPORT/live.txt"
```

Expect `rc=0` and three lines. The first cell of each line is the key of the change.
With no line, read the error text: `live` also exits 0 when `git fetch` fails. Then run it again.
With another number of lines, send the output to dopey before the next command.

Find the line “A Plan row says why an item did not start” and copy its key as `ROW`. Read the change:

```sh
ROW='<key>'
scripts/lib/py scripts/production/change_review.py show --production workqueue --row "$ROW"
```

Without `--row`, `show` prints only the next change that waits for nate.
Attach the correct image at once:

```sh
scripts/lib/py scripts/production/change_review.py edit --production workqueue --row "$ROW" --image d8f5d799569a
```

This command also prints a new image ID, for a copy of `after.png` of picture d8f5d799569a.

## 10. Move the owners sleepy and cables to the List

This is step 32. Do it on Dec 26 after rows 8 and 9. Main can change in this row.
A List stop starts only when nate is here and workqueue says so.
Before the first command, workqueue confirms the answer to point 6 of simone.
If a program acts wrongly on the saved state of a Plan, its repair must be on main first.

The commands are the commands of the proof of Dec 25, in the same order. The proof ran on a sealed copy at 392eb0f493.
The session that a heading names runs the commands. Run each command alone.
If a command does not end with exit 0, do not run the next command. Tell workqueue.

Before each `owner_transfer.py run`, look for a saved answer that did not finish. Use the command and the rule at the start of row 2.
After each `owner_transfer.py run`, the List is stopped. Read the report of the move before the `release` command.
If the report shows a fault, do not release. Run `scripts/lib/py scripts/production/owner_transfer.py restore <owner ID>` and tell workqueue.
If the tool dies, run `scripts/lib/py scripts/list_stop/list_stop.py recover` and tell workqueue.
After a release, do not restore. Repair a later fault on the moved owner.
Immediately after each `release` (commands 4 and 8), run both reads of row 7: first the Studio page, then the detail of List 326. The session that ran the release does this.
Expect exit 0 and status 200 for each. Run a failed detail read one more time. If a read fails, do not run the next command, and tell workqueue.
Step 33 does the same after the release of each owner.

### sleepy runs commands 1 to 4

```sh
cd ~/.claude
scripts/lib/py scripts/production/owner_mapping.py read 9e8f17ca-5b53-41f3-b9b2-79d1a806d641
```

Expect a mark on each old entry. The key of the plan entry must be `plan-624d3f7d`. With a different key, stop and tell workqueue.

```sh
scripts/lib/py scripts/production/owner_mapping.py mark 9e8f17ca-5b53-41f3-b9b2-79d1a806d641 plan-624d3f7d keep --item 1103 --approved "Yes. I approve." --approved-at 2026-12-25T11:54:00+07:00
scripts/lib/py scripts/production/owner_transfer.py run 9e8f17ca-5b53-41f3-b9b2-79d1a806d641
scripts/lib/py scripts/production/owner_transfer.py release 9e8f17ca-5b53-41f3-b9b2-79d1a806d641
```

### cables runs commands 5 to 8

First check that line 3 and line 4 of cables are not on main. If one of them is on main, stop this part and tell workqueue.

```sh
cd ~/.claude
scripts/lib/py scripts/production/owner_mapping.py read 450ac99b-caed-49ba-8c6f-29016df421ab
```

Expect a mark on each old entry. The key of the plan entry must be `plan-4b508888`. With a different key, stop and tell workqueue.

```sh
scripts/lib/py scripts/production/owner_mapping.py mark 450ac99b-caed-49ba-8c6f-29016df421ab plan-4b508888 keep --item 65 --approved "Yes" --approved-at 2026-12-25T15:27:39+07:00
scripts/lib/py scripts/production/owner_transfer.py run 450ac99b-caed-49ba-8c6f-29016df421ab
scripts/lib/py scripts/production/owner_transfer.py release 450ac99b-caed-49ba-8c6f-29016df421ab
```

### The producer of item 3012 runs command 9

Run it immediately after command 8 and its two reads. `<number>` is the item number that the move of cables prints for the line “A cable never shows a sharp or pinched corner”.
The number was 6414 in the proof. The live number can be different.

```sh
cd ~/.claude
scripts/lib/py scripts/production/the_list.py update --id L3012 --blocked-by <number>:Delivered
```

Then tell dwight and simone.

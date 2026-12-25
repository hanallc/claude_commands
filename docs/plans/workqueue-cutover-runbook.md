# Switch the List model

The sneezy director runs these commands from one shell on natedev.
simone reads the reports, decides whether to release or restore, and sends the messages to nate.

Two full runs on fresh sealed copies gave these times on 2026-12-23.
The sealed copy has one server. The live run also restarts the server on the Mac.

| Part | Row | Time |
| --- | --- | --- |
| Drain | 2 | 1.0 to 1.2 s |
| Backup | 3 | 1.9 to 2.2 s |
| Change | 4 | 13.7 to 13.9 s |
| Check | 5 | 3.7 to 4.1 s |
| Switch and restart | 6 | 2.7 to 2.8 s |
| Read checks | 6 | 14.3 to 15.1 s |
| Total stop, rows 2 through 6 | | 38.1 to 38.7 s |
| Restore, with the server restart | 2 | 2.7 to 15.4 s |

The longest stop is 887 s for a run that passes, and 1491 s for a run that restores.
These times are the sums of the time limits and of the times at a load of 130 to 145 on natedev.
They do not include the restart command on natedev, which has no time limit.

The stop continues until simone decides and the director runs row 7.

## 0. Read the facts of the two Macs

Do this 90 minutes before the start: on Dec 26 at 12:30 +07, for the start at 14:00 +07.
The commands only read. They do not stop the List and change no data.
The facts command needs the cutover package of sneezy on main. It reads each server one time.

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

Row 0 does not replace the facts command of row 1. Main can change between the two rows.
Keep the Mac on until row 7 is complete. The run restarts the server on the Mac.
If the Mac does not answer during the run, the run restores the old data and exits with status 1.

## 1. Prepare the release

1. Wait for workqueue to confirm that main is held from row 1 to row 7.
   A commit on main in this time changes the revision, and the run then restores.
2. Wait for workqueue to confirm nate's Go on the step 30 report.
3. Wait for workqueue to confirm the change from dopey on main.
   During a stop, the page must read queue order files from the backup.
4. Confirm that main includes `list_copy.py validate` from step 30.
5. Confirm that main includes `list_copy.py compare` from step 30.
6. Confirm that main includes `workflow_scan_job.py start` from step 28.
7. Check each marked command against today's main before the stop. Run the scan start only in row 8.
8. Use the approved report folder as `APPROVED`.
9. Keep the report folder outside the List stores. The `mktemp` command creates it there.
10. Run the following commands one at a time. Stop on an error.

```sh
cd ~/.claude
R=$(git rev-parse HEAD)
REPORT=$(mktemp -d "$HOME/list-cutover.XXXXXXXX")
printf '%s\n' "$R" "$REPORT"
# Director, check this command on today's main before the stop.
scripts/lib/py scripts/list_copy/list_copy.py validate --report "$REPORT/validation"
# Director, check this command on today's main before the stop.
scripts/lib/py scripts/list_copy/list_copy.py compare "$APPROVED" "$REPORT/validation"
scripts/lib/py scripts/list_copy/list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/cutover_proof.py
scripts/lib/py -c 'import time; from scripts.production.cutover import LivePrograms; print(*LivePrograms().facts(time.monotonic()), sep="\n")'
scripts/lib/py scripts/production/owner_report.py
```

Expect no missing operations and no differences in records, outbox, work rows or page results.
Each proof check must print PASS and its time.
Both checkouts and both servers must show R.
Check the start times. Review open files on natedev. They do not stop the change.

Give simone the owner counts and the items for each producer.
simone gives each producer its items.
Each producer corrects the owner when a named unit does the work.
Keep the owner if the producer does not answer. Correct it after release.

On a difference, give simone the new report for a new Go from nate.
If the revision of main changes after the validation, repeat row 1.
On a machine fault, repair it and repeat row 1. The List still runs the old model.

## 2. Stop the List

Before each List stop, look for a saved answer that did not finish. This command only reads:

```sh
find ~/.local/state/showrunner -maxdepth 3 -name '.found-work-*'; echo "find rc=$?"
```

Expect only the line `find rc=0`.
If the command prints a file or a different `rc`, do not stop the List. Tell workqueue at once and wait for the answer.
Nobody removes the file by hand. It holds an answer that the List did not complete.
With such a file, a save of the List can wait for its own lock (List 6380).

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
If either revision changed, repeat row 1.
On simone's “restore”, use row 2. simone tells nate the result.

```sh
scripts/lib/py scripts/message/send.py --to user --text-id nate.adhoc --value sender=simone --value title="List cutover" --value description="The List runs the old model again."
```

## 7. Release the stop

The state `switched` alone does not permit release.
Release only if all four conditions hold.

1. The current `run` ended with status 0.
2. The current `report.md` is complete.
3. Its Faults section shows no fault.
4. simone says “release”.

If the tool died or the report is incomplete, use `restore` in row 2.

```sh
scripts/lib/py scripts/production/cutover.py release
scripts/lib/py scripts/list_stop/list_stop.py status
```

Expect `released` and the final stop time in the report.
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

```sh
scripts/lib/py scripts/production/change_review.py live --merged 9ab86b80bc --step cutover --repo ~/.claude --production workqueue
scripts/lib/py scripts/production/change_review.py show --production workqueue
```

Find the row “A Plan row says why an item did not start” in the result of `show`.
Copy its `--row` argument as ROW. Attach the correct image at once.

```sh
scripts/lib/py scripts/production/change_review.py edit --production workqueue --row "$ROW" --image d8f5d799569a
```

Then withdraw the old row C4993, which says that nate has nothing to check before the cutover.
Copy its `--row` argument from `show`. The command requires a reason.

```sh
scripts/lib/py scripts/production/change_review.py withdraw --production workqueue --row linus/C4993 --reason "Superseded: the List changed to its new form, and each change now has its own row."
```

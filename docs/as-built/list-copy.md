# Sealed copy of the List

A sealed copy gives each run a private view of the List stores. Nothing from the copy goes back.
Use it to check List operations without a change to the real List and without a real message.
The code is in `scripts/list_copy/`. The settings are in `config/list_copy.conf`.

## The copy

`box.fresh_copy(settings)` makes the copy in `TMPDIR` and removes it at the end of the block.
Start each long run through `detached_runs.py start`. Its `TMPDIR` belongs to that run.
The end step of the run then removes the copy that a hard stop or the memory limit left.
After a machine restart, the next recovery of detached runs removes it.
That recovery reads the folder of each open run and of each staff member. Use no other `--session-dir`.
Each `store.<name>` row selects a file or folder.
The run copies private stores into `root`. The folder `work` holds the outbox and the results.
For each store in `shared_copy.stores`, the run makes empty write and work folders in `layers`.
The box mounts these folders over a read-only copy of that store.
Only programs in the box see the full view of a shared store.
The run removes the layers before it releases the base.

### The shared base

The tool keeps bases in the private folder `shared_copy.folder` on the system disk.
Each base has a folder `base-<hex>` and a file `base-<hex>.lock` beside it.
The file records the copy start time and the store names, paths and patterns.
Each run holds a shared lock on this file until it removes its layers.

A run holds `bases.lock` exclusively while it selects or copies a base.
It selects the newest base that another run holds with the same stores and patterns.
`shared_copy.max_age_minutes` limits the age of a base when a run selects it.
The run records, Git data and pictures can be older than the List by up to this limit.
If no base qualifies, the run makes a record, takes the shared lock and copies the stores.
`run`, `prove`, `validate` and `full` accept `--new-base` to copy the stores again.
Use `--new-base` only for the last sealed proof before a live stop.

At the end, the run takes `bases.lock` exclusively again.
It tries to change its shared lock to an exclusive lock without a wait.
Only the last holder can do this. It removes its own base folder and then its lock file.
A new run waits until removal ends. A failed copy removes its own unfinished base before another run can start.

A stop signal ends the run through its normal exit. The run removes its copy and releases its base.
A stop that comes during the removal takes effect after the removal ends.
A stop through the run record gives the run `stop_grace_seconds` from `shutdown.conf`.
A longer removal is killed. It leaves a part of the base. The end step of the run removes the rest of the copy.
A killed program can leave a base without a holder.
The tool reports the path and size of each such base. It never uses or removes that base.
The tool reports the path of an unreadable record and skips that base.

The full nightly sweep on natedev lists free bases under `left-list-base`.
A missing or unreadable lock file keeps the base. An empty lock file permits the lock test.
Removal needs a proof and nate's approval. The kind is off until then.
The sweep takes `bases.lock` and the exclusive base lock again before it removes one base and its lock file.
A timeout, a new holder or a changed fingerprint keeps the base.

Each base uses about 2.2 GB. Allow space for these bases.

- One base for new runs.
- One for each older base that a run still holds.
- One for each run with `--new-base`.
- Each base, or part of a base, that a killed or slow stopped program left.

### Staff and checkouts

The copy reads its private staff file once. It includes each local showrunner's live document at its real path.
Paused and exited showrunners count. The copy skips producer folders and documents on other machines.
It skips documents that another store holds. A missing document or a nested store stops the copy.
The proof checks the real document paths for the marker of the run.
The copy leaves out each credential and an old reply key file.
Each `checkout.<name>` row names one main Git checkout.
Before the box starts, `production_merge_git` reads the **Merge checkout** field and the real Git branch.
The box creates each empty main checkout and adds each distinct merge worktree once on its branch.
The copy stops if a worktree has no row for its main checkout.

## The box

`SealedCopy.command` gives the `bwrap` command for one program.

- The box shows each store at its real path, so the List programs run without a change.
- Only the copy folder is writable. The programs, the config and the system are read only.
- The box has no network, no socket and no process of the real system. It has a cleared environment.
- The real home is not in the box. A path with no store does not exist.

## Sends and models

The box puts a stand-in at the place of each program that sends something.

| Program | Stand-in |
| --- | --- |
| `scripts/message/send.py`, `scripts/notify/pushover.py` | Writes the request to the outbox and answers that it is sent. |
| `claude`, `codex` | Answers a text check with no failure. Refuses to start a session. |
| `tailscale` | Gives the address of the box. |

An import of `send.py` or `pushover.py` gets the real module. A send from that module fails, because the box has no network.
`inside.answer_sends("failed 3")` makes the next sends fail. An empty text lets them succeed.
`inside.outbox()` reads the requests.

## Roles, server and browser

`inside.proof_roles()` returns two `ScriptedRole` objects from the copied staff file.
The first role is the active List producer that `page.list.owner` names. The producer needs a session.
The second role is the active unit with the lowest staff ID that meets all these conditions.

- The unit has a session.
- The unit has no pause or exit request.
- The copy contains the production document of the parent showrunner.

The proof stops before the first operation if either role is unavailable.
Each role runs the agent tools with its own session and no model.

`inside.PageServer` runs the real page server. It can stop and start again.
After each restart, the cutover gives the page server and both pages one shared limit of `cutover_start_seconds`.
The proof also uses this value for the start of its server. That start has its own limit, so the proof can pass with a slower server than the live cutover.
The page server sends a failed message again on its timer. It sends the notice of an assignment again only when it starts.
`inside.box_browser` opens a headless browser that reaches only the box.
The copy gets one library file, `library_address` in `config/list_copy.conf`, before the box starts. The browser answers that address from the file. The Workflows page loads no library.

`list_copy.py run -- <program>` runs one program on a fresh copy and gives its output and exit code. Use the paths in the box.
Run each `list_copy.py` command from the root of a worktree. In `~/.claude`, the command stops with exit 1.

## The proof of the seal

Run `./scripts/lib/py scripts/list_copy/list_copy.py prove --report <folder>` from a worktree.
It makes a fresh copy and prints one line for each check. Exit 0 means that each check passed.
The proof checks that the server retries a failed send without a restart.
It compares the recipient and the full message with the first failed send.
The folder gets `report.json`, the outbox, the server log and the pictures.

1. The proof commits the marker in hanadocs and reads it with `git log`.
   It publishes a picture with the marker and reads the picture and its record.
   The scripted roles and the browser do each List operation with the marker.
2. The escape checks try each way out of the box: the program files, a real socket, an ssh link, the scheduled job, the real server and the internet. Each one must fail.
3. Each writable place of the box must be a folder of the copy.
   For each writable overlay, the proof checks `upperdir` in the mount options. A missing write path fails the check.
4. A search of the real stores, the send and alert records and the real server log must not find the marker.

A failed check of parts 2 to 4 is a leak. Stop each use of the copy until the cause is repaired.
Run the proof again after a change to `scripts/list_copy/` or to the stores of the List.

## The full run

The full run tests the List cutover on a copy of the real records.

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py full --report <folder> --approved <approved folder> --changes <file> --stays <item number>`.
2. Open `<folder>/report.html`.

The command removes the files of an earlier full run from the folder.
It makes one fresh copy. Before a program runs on it, `box.same_start` gives a second copy with the same start.
The run removes the second copy after part (a).
`--approved <approved folder>` names the folder of the approved report. After part (a), the run compares its operations with that report.
The command reads the approved report before it removes a file or makes a copy.
Use another folder for `--report`. In the same folder, the new report replaces the approved report.
A second run then compares with the report of the first run, and the page can say "Ready for your Go" for a wrong result.
All differences are one failure on the page. Its small line names each operation and its changed parts.
Without a compare, the page names the compare as a missing result and is not ready for Go.
There is no compare without `--approved`, with `--cutover-only`, or if part (a) gives no operation.
An absent approved report stops the command with an error before it removes a file.
A damaged approved report gives no compare. The error goes to stderr and stops no part.
`report.json` holds the result of the compare in `differences`. An empty list means that the reports are equal. The notes of the compare go only to the output of the run.
`--changes <file>` names the JSON result of the check of the changes. The command `scripts/production/check_changes_view.py` writes it. That command compares the shown state of each change with the view before the changes moved to the new store.
Run `~/.claude/scripts/lib/py -B ~/.claude/scripts/production/check_changes_view.py --backup <backup of the stop> --tables <saved tables> --moved-at <ISO time with zone> --json <file>`.
`--moved-at` must not be earlier than the last log event that the move wrote. A later time is safe.
Exit 0 means no difference, or only permitted classes. Exit 1 means a difference. Exit 2 means that the input is not usable, or that the page cannot read or show a record.
Use only a file that the command on the current main wrote, because an older version can miss a lost change. Remove the older result file before you start that command. Run the command directly before `full`. Continue only if it wrote a new file.
Exit code 0 or 1 alone does not prove a new file, because Python also gives exit code 1 if the program cannot start.
The keys of the file are `time`, `total`, `total_before`, `different`, `permitted`, `after_move` and `classes`. Each class has `class`, `count`, `permitted` and `examples`.
The command `full` reads the file before it removes a file, and saves it as `changes.json` in the report folder. It saves the file before it makes the copy. An absent file, or a file that is not UTF-8, stops the command with an error before it removes a file.
All differences in `different` are one failure on the page.
An old change that the new view does not read, or does not show on its item, is in `different`, also if the item changed after the move.
`permitted` counts the three classes that are always permitted, and each class that `--permit <class>` names. The help text of the command gives the three classes.
The page shows `total` and `total_before` as information. Two different numbers alone are not a failure, because a person can file a change after the move.
The page shows the time of the check. A file is damaged if a key is absent, a count is not a whole number of 0 or more, or a total is 0.
It is also damaged if the time has no zone, or if the counts of the classes do not add up to `different` and `permitted`.
`after_move` counts the differences on items that changed after the move, or on changes filed after the move.
These differences and the permitted differences are not a failure.
The check does not change the exit code of `full`.
Without the check, or with a damaged file, the page names the check as a missing result and is not ready for Go.
`--cutover-only` skips part (a) and makes no second copy. The page then shows part (a) as not run.
`--stays <item number>` names an item for a known fault that the move does not repair. Use it one time for each item.
Give it for each known fault. Without it, the page names the list of the faults as a missing result and is not ready for Go.
The page shows the title and the ETA of each such item from the copy. It names a missing title or ETA as a missing result.
The code is in `full_run.py`. The file `validation_report.py` writes the page.

| Part | Copy | Content |
| --- | --- | --- |
| (a) | Second | The validation, with its own clock and test roles. |
| (b) | First | The recovery rehearsal, then the cutover and its release. |
| (c) | First | The owner move of the owner of item 1103 and of one more owner with queue entries. |
| (d) | First | One Bug from New to Delivered, with the agent tools. |
| (e) | First | The first run of the daily follow-up. |

Parts (b) to (e) use the normal time.
The page server starts and stops one time before the run reads the data of the stores for the comparison.
The rehearsal checks that no test role, test item or validation clock is in the copy.
It then does the cutover, restores the old List and compares the data of each store.
The restore time comes only from this rehearsal.
The cutover part does not run if the rehearsal does not give back the same data.
Parts (c) to (e) do not run if the List does not use the new model or is stopped.
A part that cannot run gives its reason. A failure of one part does not stop a later part that can run.

The run copies the folder `~/.local/state/owner-move`, which holds the marks of the owners.
It also copies each file that these marks name, and the add-on file of each open run, if the copy does not hold it.
The box shows these files at their real paths. The run copies them after part (a), so the second copy does not have them.
The run keeps each mark. It marks each other entry `keep` and counts it. An add-on also gets a recommendation.
A failed copy of these files is a failure of part (c), but the owner move still runs.
The owner of item 1103 can have no entry. The second owner then tests a move with entries.
Part (c) fails if no moved owner had an entry.
Other files of an owner can be missing in the copy. The `owner_mapping.py` output names them.

The limit of step 2, "End the actions that run now", is `drain_limit_seconds`. No other step of the stop has a fixed limit. The run gives only the measured time of these steps.
`full.json` holds the results of parts (b) to (e). The run writes it after each part.
Its key `producer` is the name of the producer of item 1103. The page tells the user to give the Go to that producer.
If the run cannot read the name, the page names it as a missing result and is not ready for Go.
The folder also gets `report.json`, the cutover `report.md` and `plan.json`, the outbox, the pictures and the recording.
The recording shows the item page of part (d) at each step. A failed picture or recording does not stop a part.
An error that ends part (a) is a failure row in `report.json` with the operation name `list_operations`, so the page shows it.
An absent or damaged `report.json` is also such an error. The run then writes a new empty report with the row.
After all parts passed, the program in the box can still end with a bad exit code or pass the time limit.
The run then adds a failure to the last part in `full.json`, so the page shows it.
`validation.limit_seconds` limits part (a) and, separately, parts (b) to (e).
After a failure or the time limit, the run exports its files and writes the page.
Exit 0 means that no operation or part that ran failed, and that no compare found a difference.
A missing result does not change the exit code. Read the page to see if the run is ready for Go.

## Validate the List

1. Run `./scripts/lib/py scripts/list_copy/list_copy.py validate --report <folder>` in one detached run from a worktree.
2. Read `<folder>/report.json` for all four parts.
3. Run `./scripts/lib/py scripts/list_copy/list_copy.py compare <approved-folder> <new-folder>` from the worktree.

All four parts take about 95 minutes.
To run one part, add `--part <part>` to the validation command.

The output of `compare` has one line `<operation>: <part>` for each difference. Exit 1 means that there is a difference.
Only `scripts/list_copy/compare_rules.py` defines which differences the comparison accepts.
The report uses test item names in plan results and found work answers.
Each run checks the late notices against the copied List. It marks each matching line with `Copied`.
The check excludes items that the workflow scan adds after the notices.
If an ETA passes during the operation, the notice can include or omit that item.
A wrong or extra line fails the operation. A failed send leaves the lines open for another attempt.
Each retry checks the current items for producers without an accepted notice.
The run reports missing lines when the job completes the day, a later day has a notice, or the part ends.

The error stream reports each real producer who gets a late notice in only one report.
The notes identify differences between the two copies. They do not change the exit code.

- `Late notice only in approved: <producer>, part <part>.`
- `Late notice only in new: <producer>, part <part>.`
- `Late notices: no such producer.` means that no producer meets this condition.

Validation removes the previous `report.json` before it starts. It keeps other files in the report folder.
It makes a fresh sealed copy. It then gives each part its own copy with the same start.
With `--part all`, the driver runs the parts in table order.
It waits for each process to end and removes its copy before it starts the next part.
Each part has its own process, producer, two units, page server and browser.
Before the page server starts, the driver removes each copied `first-message.json` marker.
It keeps the other files in each request folder.
No part sees the items of another part.
`PARTS` in `validation_list.py` holds the four parts. `validation_actions.py` holds the types of the actions.

| Part | File | Operations |
| --- | --- | --- |
| `base` | `validation_list.py` | The item types and the basic List operations. |
| `work` | `validation_work.py` | Readiness, results, takes and the "not before" wake. |
| `plans` | `validation_plans.py` | The Plan: design, line numbers, approval and count. |
| `flow` | `validation_flow.py` | Steps, buttons, found work, marks, workflows and rules. |

`--part <base|work|plans|flow|all>` selects the part to run. The default is `all`.
`--first <n>` runs only the first `n` operations of each selected part. The default 0 runs all of them.

Question allocation checks each production folder.
It uses each type that the List command offers.
Each name gives the table and row. A third part names an extra action for that row.
The roles change owners, marks, links and states. They deliver and close items while other items wait for them.
The List starts the followers. Each study includes the report path in the proof words.
The report keeps the original proof and gives the path that the List reads from it in `study_report_link`.
The browser moves a row with the queue grip. It files a Question for the producer.
The producer uses the reply command from Studio. The browser presses Mark read on the answer.
The browser also presses Not fixed, Works and Close.
Each part sets the new List model in its copy. The setting of the real List does not change.

The command saves the joined report after each part, before it removes the copy of that part.
The report joins the results in the order `base`, `work`, `plans`, `flow`.
It gives the Git revision, operation count, failures and each missing feature.
`count` is the number of operations with a result. `expected_count` is the number of operations that the run selected.
`parts` has one row for each selected part. Each row gives `name`, `exit_code`, `count`, `expected_count` and `seconds`.
A part that did not start keeps its expected count. Its row shows zero operations, zero seconds and exit code 1.
The report names each part that did not start, ended early or failed without a failed operation.
The rehearsal page adds the times of all selected parts.
There is no report if no operation has a result.
The summary counts each missing row once under `row`.
`refusal` holds the words of an expected refusal, or the error words of a tool during a planned fault.
Each action records four parts.

1. The changed fields of each List record, including queues and the next number
2. The new outbox lines
3. All test items of each role, with `in_queue` for queue membership and `place` for position
4. The visible state, marks, step and action buttons on each affected item page.
   For a Plan with a visible count, `plan_count` holds the words of the count.

The report uses the fault generation to identify Review alerts for faults that the copy already had.
It keeps those alerts in `background` unless they name a test item. The comparison uses the outbox lines of the operations.
The report uses names for test items and roles. Other items keep their numbers.
The driver compares file stamps before and after each operation. It reads only changed files for the comparison.
The report keeps only changed rows in the handoff index.
It names each Question number, draft, exchange and reply proof. Equal identifiers keep the same name.
The Studio capture includes unrelated List rows and live times. The report keeps the capture structure and records whether each table has rows.
A projection repeats the item, so the report gives its name and a change marker.
A failed notice can follow a successful save. The driver finds the new item in the store in either case.
A read failure names its part. The other parts and later operations continue.

The driver requests a current Studio render before it opens a tab.
The browser uses the open card for the next press. It reads the saved item in a new tab because a press can close the card.
In `config/list_copy.conf`, `validation.operation_seconds` limits each operation. `validation.limit_seconds` is one limit for all parts together.
If the run reaches the limit, the report keeps the completed operations of each part.
After a stop, a start error or the time limit, the command prints a line for each selected part.
The line starts with `RED` for each part that failed or did not start.
It starts a new browser after a page failure.
It waits for the current card and the saved log entry before it reads the badges.
The report uses the fixed names in `workflow.conf`. It keeps other visible action labels as `shown: <word>`.
For a button press, it records the immediate and later results even if the press fails. For a press during a planned fault, it records only the later result.
The driver replaces each report in one step after it writes the complete file.

The report uses the validation clock.
It gives the operation name for a time that the operation sets.
It names each request ID and review delivery key by the operation that first used it.
It numbers additional IDs and keys in that operation.
It gives planned times in seconds from the start.
A missing feature has the value `not built` and the plan step that supplies it.
Validation returns 0 if each part is complete and no operation failed. A missing feature alone does not fail the run.
If not, it returns the first exit code of a part that is not 0, or 1 for an incomplete part.
The comparison ignores the revision. It prints each changed operation and part and returns 1 for a difference.

### Failures of an operation

These rules decide if an operation fails. The types are in `validation_actions.py`.

- **A tool must do its work.** An exit code that is not 0 fails the operation.
  An output that starts with "not taken" or "unchanged" also fails it, because the tool changed nothing.
- **A `Refusal` must give its exact words.** These are the error text, or the output of a tool that ends with 0.
  Other words, an unexpected success or a changed record fail the operation. A changed projection does not.
- **A `Together` holds a `Refusal` and starts its tool two times at one time.** Exactly one start must do the work.
  The start that lost must give the exact words of the `Refusal`.
- **A planned fault must have an effect.** During a `FailedSend`, at least one send must fail.
  During a `BrokenWrite`, the tool must fail, or the page or the server log must show the fault.
  A time-out during a fault fails the operation.
- **An error line about a test item or a test Question fails the operation,** also when the tool ends with 0.
  `FailedSend.error` can give the exact error lines that the operation expects. Lines about other items do not count.
- **Nothing can change between two operations.** The driver looks for writes and messages before each operation.
  Each one is a failure of the next operation: "Before this operation: ...".
  After the last operation of the run of a part, it is a failure of that operation: "After this operation: ...".
  A projection does not count. A Review alert for a fault that the copy already had does not count.
- **The messages of a page action must arrive.** The page server answers first and sends its messages later.
  The driver waits until each new notice of the test items is sent, and then reads the outbox.
  `Press.sends` tells that the server sends a message that no saved notice shows. The driver then also waits for a send.
  A time-out of this wait fails the operation.

### Validation clock

Only the validation command adds `stand_ins/clock` to `PYTHONPATH`.
Python loads `usercustomize.py` at startup.
Each part starts at noon UTC on January 1, 2030. Each operation starts one hour or more after the previous start.
The driver replaces `/sealed/work/clock-offset` with the difference in seconds from the system clock.
Each Python process uses that offset for `time.time()` and `datetime.now()`.
Firefox applies the same offset to each new document before its page scripts run.
Monotonic time stays unchanged for time limits.

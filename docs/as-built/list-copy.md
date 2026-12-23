# Sealed copy of the List

A sealed copy runs the List programs on a fresh copy of the List stores. Nothing from the copy goes back.
Use it to check List operations without a change to the real List and without a real message.
The code is in `scripts/list_copy/`. The settings are in `config/list_copy.conf`.

## The copy

`box.fresh_copy(settings)` makes the copy and removes it at the end of the block.
The folder has two parts. `root` holds each store at its real path. `work` holds the outbox and the results.
Each `store.<name>` row selects a file or folder.
The copy reads its private staff file once. It includes each local showrunner's live document at its real path.
Paused and exited showrunners count. The copy skips producer folders and documents on other machines.
It skips documents that another store holds. A missing document or a nested store stops the copy.
The proof checks the real document paths for the marker of the run.
The copy leaves out each credential and the reply key. The server of the copy makes its own key.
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
The page server sends a pending message again only when it starts. A proof of a retry stops and starts the server.
`inside.box_browser` opens a headless browser that reaches only the box.
The copy gets one library file, `library_address` in `config/list_copy.conf`, before the box starts. The browser answers that address from the file. The Workflows page loads no library.

`list_copy.py run -- <program>` runs one program on a fresh copy and gives its output and exit code. Use the paths in the box.

## The proof of the seal

Run `~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py prove --report <folder>`.
It makes a fresh copy and prints one line for each check. Exit 0 means that each check passed.
The proof checks that the server retries a failed send without a restart.
It compares the recipient and the full message with the first failed send.
The folder gets `report.json`, the outbox, the server log and the pictures.

1. The scripted roles and the browser do each List operation. Each operation holds the marker of the run.
2. The escape checks try each way out of the box: the program files, a real socket, an ssh link, the scheduled job, the real server and the internet. Each one must fail.
3. Each writable place of the box must be a folder of the copy.
4. A search of the real stores, the send and alert records and the real server log must not find the marker.

A failed check of parts 2 to 4 is a leak. Stop each use of the copy until the cause is repaired.
Run the proof again after a change to `scripts/list_copy/` or to the stores of the List.

## Validate the List

1. Run `~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py validate --report <folder>`.
2. Read `<folder>/report.json`.
3. Run `~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py compare <approved-folder> <new-folder>`.

Validation removes the previous `report.json` before it starts. It keeps other files in the report folder.
It uses a fresh sealed copy and the actions in `validation_list.py`.
It adds one producer and two units to the staff of the copy.
It adds each type that the List command offers.
It queues two items, changes their order, starts a task, delivers it and closes it.

The report gives the Git revision, operation count, failures and each missing part.
Each operation records four parts.

1. The changed fields of each List record, including queues and the next number
2. The new outbox lines
3. All test items of each role, including items without a queue place
4. The visible state, marks, step and action buttons on each affected item page

The report uses names for test items and roles. Other items keep their numbers.
The driver compares file stamps before and after each operation. It reads only changed files for the comparison.
A projection repeats the item, so the report gives its name and a change marker.
A failed notice can follow a successful save. The driver finds the new item in the store in either case.
A read failure names its part. The other parts and later operations continue.

The driver uses one tab per operation. It starts a new browser after a page failure.
It waits for the current card and the saved log entry before it reads the badges.
The report uses the fixed names in `workflow.conf`. It keeps other visible action labels as `shown: <word>`.
For a button press, it records the immediate and later results.

The report uses the validation clock.
It gives the operation name for a time that the operation sets.
It gives planned times in seconds from the start.
A missing feature has the value `not built` and the plan step that supplies it.
Validation returns 1 for an operation failure. A missing feature alone does not fail the run.
The comparison ignores the revision. It prints each changed operation and part and returns 1 for a difference.

### Validation clock

Only the validation command adds `stand_ins/clock` to `PYTHONPATH`.
Python loads `usercustomize.py` at startup.
The run starts at noon UTC on January 1, 2030. Each operation starts one hour after the previous start.
The driver replaces `/sealed/work/clock-offset` with the difference in seconds from the system clock.
Each Python process uses that offset for `time.time()` and `datetime.now()`.
Firefox applies the same offset to each new document before its page scripts run.
Monotonic time stays unchanged for time limits.

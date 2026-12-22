# Sealed copy of the List

A sealed copy gives each run a private view of the List stores. Nothing from the copy goes back.
Use it to check List operations without a change to the real List and without a real message.
The code is in `scripts/list_copy/`. The settings are in `config/list_copy.conf`.

## The copy

`box.fresh_copy(settings)` makes the copy and removes it at the end of the block.
Each `store.<name>` row selects a file or folder.
The run copies private stores into `root`. The folder `work` holds the outbox and the results.
For each store in `shared_copy.stores`, the run makes empty write and work folders in `layers`.
The box mounts these folders over a read-only copy of that store.
Only programs in the box see the full view of a shared store.
The run removes the layers before it releases the base.

### The shared base

The tool keeps bases in the private folder `shared_copy.folder` on the system disk.
It locks the folder while it reads the record, removes unused bases and selects or makes a base.
The record lists each base path, copy start time, store names, paths, patterns and completion status.
The tool records an incomplete base before it copies the stores. It publishes the complete record in one atomic write.
An unreadable record stops the run before any removal.
Each run holds a shared lock on its base until cleanup ends.
The tool removes a recorded base only with its exclusive lock. It skips busy bases until a later run.
It replaces incomplete or expired bases and bases with different stores or patterns.

`shared_copy.max_age_minutes` limits the age of a base when a run selects it.
The run records, Git data and pictures can be older than the List by up to this limit.
Both `run` and `prove` accept `--new-base` to copy the shared stores again.
Always use `--new-base` for a proof of a live stop.

### Staff and checkouts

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
`inside.box_browser` opens a headless browser that reaches only the box.
The workflow page loads one library from the internet. The copy gets that file before the box starts, and the browser answers the address from it.

`list_copy.py run -- <program>` runs one program on a fresh copy and gives its output and exit code. Use the paths in the box.

## The proof of the seal

Run `~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py prove --report <folder>`.
It makes a fresh copy and prints one line for each check. Exit 0 means that each check passed.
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

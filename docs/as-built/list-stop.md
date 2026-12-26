# The List stop

A List stop gives one change tool a time with no List change and no effect in flight.
The code is in `scripts/list_stop/`. The settings are in `config/list_stop.conf`.

## Admission

`admission.operation()` holds admission for one List operation, from its start to its last effect.
Each operation holds the lock `.list-admission.lock` shared. The stop holds it exclusive.
The stop first takes `.list-stop.lock`, the gate, so that a new operation waits while the operations in flight end.
`operation(wait=False)` answers `STOPPED` and does not wait.
`admission.prepare()` makes the two locks; the page server runs it at its start, and a stop makes them too.
An operation does not make the locks. Without them no stop ran, so the operation runs without admission.
A process that holds admission is part of that operation, and so is each process that it started.
Take the unit queue file lock before List admission. Take admission before a record lock.
An owner move holds the queue file lock when it starts a List stop.
A queue writer that waits for that lock must let the stop drain.
Without a queue map, `unit_queue show` reads the queue without a lock or admission.
With a map, `show` takes the queue file lock and then List admission because it can complete a pending row.
It reads the map after it takes both.

`@admitted` runs a function as one operation. In a stop it prints one line on stderr and waits for the release.
An operation opens the locks read only, so a read-only sandbox also waits in a stop.
Another refusal of the state folder, such as no permission, runs the function without admission.
The List tools put it on `main`. Long programs, such as the merge, the land queue and shutdown, put it on each List writer
that they call: the change review writers, `file_blocking`, the proposal writers and the List ownership moves.
The New item command does not hold admission while it sends to the page server. In a stop, it follows a held send to its result.
During the drain or a stop, `fire-scheduled` sends nothing and exits with status 0.
The next scheduled check handles due notices.

## Held requests

The page server runs each POST that can change the List in `operation(wait=False)`.
In a stop it saves the POST as a held request, answers 202 with the hold ID, and the page reads the result later.
A held request stays pending until the release, also after a server restart, and then applies one time.
Recovery threads of the server take admission, or try again at their next check.

If an operation in flight does not end in `drain_limit_seconds`, the stop ends. The List has no change.

## A change

```python
with list_stop("the name of the change") as stop:
    stop.back_up(files)
    stop.start_change()
    ...  # change the List data
    stop.start_check()
    ...  # check the result
    stop.switch()
```

`files` names each file of the hanadocs folders that the change can write, also a file that the change makes.
A block that ends before `switch()` gives back the old data and starts the List.
If the switch write fails, the block also restores the backup and starts the List.
After `switch()` the List stays stopped until one of these commands:

- `list_stop.py release` starts the List with the new data.
- `list_stop.py recover` gives back the old data and starts the List.

`list_stop.py status` shows the state.

## The state file

`list-stop.json` in the List folder holds the name of the stop, its state and its backup folder.
When the tool dies, the locks go but the file stays, so a new operation waits.
Run `list_stop.py recover`. It acts by the state.

| State | Recovery |
| --- | --- |
| stopped, backed up | Starts the List. Nothing changed. |
| changing, checking, switched | Restores the backup, then starts the List. |
| restoring | Restores the backup again, then starts the List. |
| released | Does nothing. |

## The backup

The backup holds a read-only copy of each `store.<name>` row and of each named file, with a checksum of each file.
A restore removes a named file that was absent at the backup. It changes no other file of a shared folder.
An `only.<name>` row selects the paths of a store. A restore changes no other path.
The List caches read the stamp of each file, so a restored file is read again. They are not in the backup.
A restore first checks the backup. Then it changes only the paths that are different, and checks the result.
After the restore, recovery prints `Temporary file: <full path>` for each remaining temporary file of a selected target.
The targets include named files and the stop record. A notice does not stop recovery.
The next normal write of the target removes the temporary file after its writer exits.
The next stop keeps the backup of a released stop, and prints its path and size. A person removes it later by hand.

## Page reads during a stop

The page server shows the List from the backup during `changing`, `checking`, `switched` and `restoring`.
It uses the saved state even if the change tool exits or the server starts again.
In all other states, the server reads the live List.
Release and recovery both make Studio and Review discard pages from the backup.

The server installs `stop_view.current` in `record_store`.
`NumberedRecords.folder()` selects the read folder for all List families, including their routes and model setting.
Commands and the change tool keep their live folders.
The locks, number counter and projection files also keep their live paths.
The server checks projection content against the backup and keeps the handoff index in memory.
If the projection differs, the server builds the row from the backup and keeps it in memory.
Only an unchanged Closed import can wait for the Closed rows.
Review and For you read the question links and the native records from the same backup.
The server checks the view again before it sends a page or saves a render.
If the view changed, the server discards the result or error and reads again.
Forms and pending sequence changes use the live path for the record identity.
The server applies a held form once after release.
If the server starts during a stop, it leaves the reply proofs for the next start.

## The proof

Use `--new-base` only for the last sealed proof before a live stop.

This command runs the stop on the full data of a sealed copy. It ends the tool in each state, recovers, and gives the times.
Run it from the root of a worktree. In `~/.claude`, it stops with exit 1.

```sh
./scripts/lib/py scripts/list_copy/list_copy.py run --new-base -- \
    ~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/proof.py
```

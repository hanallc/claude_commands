# The List stop

A List stop gives one change tool a time with no List change and no effect in flight.
The code is in `scripts/list_stop/`. The settings are in `config/list_stop.conf`.

## Admission

`admission.operation()` holds admission for one List operation, from its start to its last effect.
Each operation holds the lock `.list-admission.lock` shared. The stop holds it exclusive.
The stop first takes `.list-stop.lock`, the gate, so that a new operation waits while the operations in flight end.
`operation(wait=False)` answers `STOPPED` and does not wait.
A process that holds admission is part of that operation, and so is each process that it started.
Take the lock of a unit queue before admission.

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
The next stop removes the backup of a released stop.

## The proof

This command runs the stop on the full data of a sealed copy. It ends the tool in each state, recovers, and gives the times.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/list_copy/list_copy.py run -- \
    ~/.claude/scripts/lib/py ~/.claude/scripts/list_stop/proof.py
```

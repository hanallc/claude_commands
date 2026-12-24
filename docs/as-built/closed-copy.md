# Closed copy for probes of phase and berth state (item 6018)

`scripts/direct/closed_copy.py --session-dir <run> --repo <repository> -- <program>` runs one program on the real paths.
A write to the run, the shared Git folder or `~/.local/state` goes to a layer that ends with the program.
The layer of a run folder `<session>/unit` is on `<session>`, because the phase folders are beside the run folder.
The layer of a run folder `<session>/run/<id>` is on that run folder, because it holds its phase folders.
Each other place is read only, except an empty `/tmp`. The program has no network.

## Sockets

The program sees each of these folders empty, so it reaches no live socket in them:

- `/run`, except the link `/run/current-system`
- `/tmp`
- the folder of the pane sessions (the folder of the default herdr socket)
- `~/.claude/remote/run`
- `~/.chatgpt-app/codex/ipc`
- `/nix/var/nix/daemon-socket`

A socket in a different folder stays reachable. A read-only file system does not close a socket. A layer does, so the program reaches no socket of the run.
When a program starts to keep a socket in a new folder, add that folder to `socket_folders()`.

## Code from a worktree

Only the installed code in `~/.claude` writes phase state to a live run folder and its phase folders.
`phase_reservation.py` from another worktree refuses the call before it changes a file or starts a program (`require_installed_code`).
The refusal names the run folder, the code folder, the same command with the installed code, and the closed copy for a probe.

These calls continue:

- a call in the closed copy, because the layer of its run is a mount that ends with the program
- a call in the List copy (`scripts/list_copy`)
- a call from a script pin of the installed code
- a call for the `tmp` folder of a run, for a temporary folder beside the run folder or for a private session root

`migrate-work-names` without `--apply` reads only, so it continues too.
`session_folder.live_run()` finds the run folder from `roots.session` in the `config/build_folders.conf` of the code.
`phase_paths.live_phase_run()` also finds the run of a phase folder beside the run folder. Such a folder has one of these signs:

- a name that the recorder saved for a phase of the run
- the name of a phase with no saved name: `L<item>` or `task-<phase>`
- a `work.json` file, which stays when the recorder replaces the saved name

`phase_directory()` gives no other name, so a new phase is refused too.
A different folder beside the run folder is a temporary folder.
When the recorder state is not readable, each folder beside the run folder is refused.
A phase folder beside the run folder that is a link to a place outside the session root is refused too.
Limit: a link inside the run folder to such a place is not found.
A scratch folder with the name `L<item>` or `task-<phase>` counts as a phase folder.

## Tests

Each test process and its Python children load one write guard (`scripts/lib/python_startup/message_guard_test_support.py`).
The guard refuses each write to a run folder under the live session root: `<session>/unit` and `<session>/run/<id>`.
The `tmp` folder of a run stays writable, because a unit keeps the files of its tests there.
The guard also refuses a write to a phase folder beside the run folder, if the state of the run has its name.
Each other folder there stays writable, because it can be a temporary folder.
The guard reads the live session root from `roots.session` in `config/build_folders.conf`.
A private session root of a gate does not change it.
The guard covers Python programs only. A shell command or another program in a test can still write there.

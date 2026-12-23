# Closed copy for probes of phase and berth state (item 6018)

`scripts/direct/closed_copy.py --session-dir <run> --repo <repository> -- <program>` runs one program on the real paths.
A write to the run folder, the shared Git folder or `~/.local/state` goes to a layer that ends with the program.
Each other place is read only, except an empty `/tmp`. The program has no network.

## Sockets

The program sees each of these folders empty, so it reaches no live socket in them:

- `/run`, except the link `/run/current-system`
- `/tmp`
- the folder of the pane sessions (the folder of the default herdr socket)
- `~/.claude/remote/run`
- `~/.chatgpt-app/codex/ipc`
- `/nix/var/nix/daemon-socket`

A socket in a different folder stays reachable. A read-only file system does not close a socket.
When a program starts to keep a socket in a new folder, add that folder to `socket_folders()`.

## Tests

Each test process and its Python children load one write guard (`scripts/lib/python_startup/message_guard_test_support.py`).
The guard refuses each write to a run folder under the live session root: `<session>/unit` and `<session>/run/<id>`.
Only the `tmp` folder of a run stays writable, because a unit keeps the files of its tests there.
The guard reads the live session root from `roots.session` in `config/build_folders.conf`.
A private session root of a gate does not change it.
The guard covers Python programs only. A shell command or another program in a test can still write there.

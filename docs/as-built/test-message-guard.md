# Message files in Python tests

The unittest hook installs the guard when the loader or runner starts.
It also installs the guard when a program makes a test case, so a direct call of a test method has the guard too.
It sets `DEVTOOLS_TEST_MESSAGE_GUARD` and keeps the startup hook in `PYTHONPATH`.
The test process also marks subprocesses that receive a replacement environment with `DEVTOOLS_TEST_RUN_FOLDER`.
The test launcher passes the guard path, protected folders and report identity to direct Python commands.
The gate checks the script name in the system process list.
The launcher keeps the original command if the startup hook provides the same guard, folders and report.
The interpreter loads the guard before it runs the target, including with `-I` and `-S`.
The guard checks direct Python commands through `Popen`, `execv`, `execve`, `posix_spawn` and `posix_spawnp`.
Each marked Python process takes time to load the guard at startup.
The launcher expects text keys in the environment.
With `os.environb`, the launcher can raise `TypeError` before the child starts.
With isolated flags, the guard reads commands from standard input but cannot run a folder as a script.
An isolated child also guards direct Python commands that it starts.
A fork retains the active guard.
The isolated launcher stops if startup fails.
A marked process stops if it cannot load the proof module, read its required attributes or install the guard.
Python reports a secondary hook error and continues with the guard active.
The folder alone does not activate the guard at interpreter startup.
The gate and detached commands also use this folder for production work.

The guard protects the login account's `.local/state/message` and `.local/state/adhoc_review/.pause-holds` folders.
The gate saves the caller's `XDG_STATE_HOME` in `DEVTOOLS_TEST_LIVE_STATE` before it assigns private folders.
The gate saves the pause folder under the caller’s `HOME` in `DEVTOOLS_TEST_LIVE_PAUSE`.
Direct tests save both paths when they install the guard.
Without `XDG_STATE_HOME`, tests also protect the message folder under the configured home.
Isolated Python children retain both configured paths with the protected folders.
The guard supplies missing paths when a child uses `Popen` to start a marked command with a new environment.
Tests can add a temporary folder with `DEVTOOLS_TEST_MESSAGE_ROOT`.
The guard protects the live run folders too (see docs/as-built/closed-copy.md).
It protects the account notes folder: `notes_directory` in `config/accounts.conf`, saved in `DEVTOOLS_TEST_LIVE_NOTES`.
A private `AGENT_NOTES_DIR` does not change the protected folder.
By default, the guard protects no other folder.
It does not protect `.batches`, `.holds`, `broadcast-deliveries` or the escalate folder outside those paths.
The guard permits ordinary file reads.
It checks SQLite connections even when the caller requests read access.
The guard checks Python file operations, extended attributes, Unix socket paths and SQLite database paths.
It checks the link location for operations that do not follow the link.
The staff and send fixtures also check release and failed notice paths against the active fixture folder.

The runner uses a private report for refused writes.
The guard stops the write and raises an error even if it cannot write the report.
Test cleanup fails if it finds a refusal in the report.
The runner also checks the report after module cleanup.
A check leaves the recorded failures in memory.
Each private report has a separate list of failures.
A child that catches a refusal and cannot write the report leaves no record.
The live file stays safe.
The staff fixture can run without a report if the guard cannot create one.

The guard fails closed only for supported Python operations.
It refuses unsupported Python command forms within that boundary.
It cannot restrict native programs, direct system calls or interpreters that native programs launch independently.

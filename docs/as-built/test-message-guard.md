# Message files in Python tests

The unittest hook installs the guard when the loader or runner starts.
It sets `DEVTOOLS_TEST_MESSAGE_GUARD` and keeps the startup hook in `PYTHONPATH`.
The test process also marks subprocesses that receive a replacement environment with `DEVTOOLS_TEST_RUN_FOLDER`.
The test launcher passes the guard path, protected folders and report identity to direct Python commands.
The gate checks the script name in the system process list.
The launcher keeps the original command if the startup hook provides the same guard, folders and report.
The interpreter loads the guard before it runs the target, including with `-I` and `-S`.
The launcher covers `Popen`, `exec` and `posix_spawn`. A fork retains the active guard.
The isolated launcher stops if startup fails.
A marked process stops if a required startup step fails.
Python reports a secondary hook error and continues with the guard active.
The folder alone does not activate the guard at interpreter startup.
The gate and detached commands also use this folder for production work.

The guard protects the login account's `.local/state/message` and `.local/state/adhoc_review/.pause-holds` folders.
The gate saves the caller's `XDG_STATE_HOME` in `DEVTOOLS_TEST_LIVE_STATE` before it assigns private folders.
The gate saves the caller’s pause folder under HOME in DEVTOOLS_TEST_LIVE_PAUSE.
Direct tests save both paths when they install the guard.
Without `XDG_STATE_HOME`, tests also protect the message folder under the configured home.
The guard protects the message folder there after tests change their environment.
Tests can add a temporary folder with `DEVTOOLS_TEST_MESSAGE_ROOT`.
The guard checks Python file operations, extended attributes, Unix socket paths and SQLite database paths.
It checks the link location for operations that do not follow the link.
The staff and send fixtures also check release and failed notice paths against the active fixture folder.

The runner creates a private report before it loads test modules.
The launcher registers a pending record for each guarded Python command.
The child opens the ledger before it runs the command.
A fork shares the open descriptor and the failure flag. A replacement interpreter gets a new ticket.
A child records each refusal before it raises an error.
Each child records readiness and holds a shared lock until it exits.
The runner records completion only after it obtains the exclusive lock and checks the shared failure flag.
The owner rejects missing, invalid, failed or incomplete records.
Test cleanup checks the report even if the child caught the error.
The suite checks the report again after the final class and module cleanup.
The Linux runner checks the report after it reaps descendants.
A refusal stays in the report until the owner removes it.
Guard regressions use separate reports for expected refusals.

The guard fails closed only for supported Python operations.
It refuses unsupported Python command forms within that boundary.
It cannot restrict native programs, direct system calls or interpreters that native programs launch independently.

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

The runner uses a private report for refused writes.
The guard stops the write and raises an error even if it cannot write the report.
Test cleanup fails if it finds a refusal in the report.
The runner also checks the report after module cleanup.
A child that catches a refusal and cannot write the report leaves no record.
The live file stays safe.
A missing or unreadable report does not stop a correct test.

The guard fails closed only for supported Python operations.
It refuses unsupported Python command forms within that boundary.
It cannot restrict native programs, direct system calls or interpreters that native programs launch independently.

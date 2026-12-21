# Message files in Python tests

The unittest hook installs the guard when the loader or runner starts.
It sets `DEVTOOLS_TEST_MESSAGE_GUARD` and keeps the startup hook in `PYTHONPATH`.
The test process also marks subprocesses that receive a replacement environment with `DEVTOOLS_TEST_RUN_FOLDER`.
The launcher restores a missing `PYTHONPATH` for marked children.
A startup error stops a marked process before its command runs.
The folder alone does not activate the guard at interpreter startup.
The gate and detached commands also use this folder for production work.

The guard protects the login account's `.local/state/message` and `.local/state/adhoc_review/.pause-holds` folders.
The gate saves the caller's `XDG_STATE_HOME` in `DEVTOOLS_TEST_LIVE_STATE` before it assigns private folders.
Direct tests save the configured path at guard installation.
The guard protects the message folder there after tests change their environment.
Tests can add a temporary folder with `DEVTOOLS_TEST_MESSAGE_ROOT`.
The guard checks Python file operations, extended attributes, Unix socket paths and SQLite database paths.
It checks the link location for operations that do not follow the link.
The staff and send fixtures also check release and failed notice paths against the active fixture folder.

The suite shares a private report before class setup.
A child records each refusal before it raises an error.
Test cleanup checks the report even if the child caught the error.
The suite checks the report again after the final class and module cleanup.
The owner removes the report at process exit.

The guard requires the Python startup hook. It does not restrict native programs or direct system calls.

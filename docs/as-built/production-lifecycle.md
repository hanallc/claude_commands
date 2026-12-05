# Production lifecycle

`production_lifecycle.py move-files` reads the approval under the production move lock.
It checks the production, target staff ID, executor, and both destinations against the move plan.
A forward move uses an open approval within its window.
The lifecycle checks the window again before each write.
A cargo-liner reverse move uses the same approval and destinations after the window closes.

The showrunner guard uses `approved_move` to check the same approval before it permits the command.
The lifecycle holds the lock and checks the approval again when it runs the command.

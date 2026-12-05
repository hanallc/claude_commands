# Production lifecycle

`production_lifecycle.py move-files` reads the approval under the production move lock.
It checks the production, target staff ID, executor, and both destinations against the move plan.
A forward move uses an open approval within its window.
The lifecycle checks the window again before each write.
A cargo-liner reverse move uses the same approval and destinations after the window closes.

A verified regular terminal can run `move-files` and `stage-notes` without a staff session.
For a terminal move, pass the target showrunner as `--executor` to `approve-move`.
The target showrunner's staff ID identifies the executor in the approval.
A staff session uses its own staff ID, and only the owning showrunner can stage notes from a staff session.

The showrunner guard uses `approved_move` to check the same approval before it permits the command.
The lifecycle holds the lock and checks the approval again when it runs the command.

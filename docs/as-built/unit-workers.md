# Unit worker end

See `long-lived-workers.md` for the worker lifecycle.

`worker.py end <name>` can end a pass that waits for DONE after the worker pane becomes unavailable.
It checks that the worker has stopped and that the detached runs have finished.
It saves each outstanding result in the pass reply file and keeps earlier reply text.
The recorder cancels the pass before the command retires the staff row.
An open pane still requires the normal completion check.

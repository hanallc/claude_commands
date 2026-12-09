# Unit worker end

See `long-lived-workers.md` for the worker lifecycle.

`worker.py end <name>` can end a pass that waits for DONE on finished detached runs.
The worker pane can be closed, stopped or idle.
The command checks that each detached run has finished and that no run is live.
A closed or stopped worker must have no live native session.
It saves each outstanding result in the pass reply file and keeps earlier reply text.
The recorder cancels the pass. The command then closes an idle pane and retires the staff row (List 354).
A worker in a turn is kept: `end` names the agent state. Run `end` again after the turn ends.
A live detached run keeps the worker: `end` names the live run.

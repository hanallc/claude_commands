---
description: Review a document with gpt-6-astra.
---

# astra_review

The review uses Codex `gpt-6-astra` at `xhigh` on the workers account.
The reviewer has read-only access to the checkout.
Each finding names the section or file and line that supports it.

**Usage:** `/astra_review [--run-directory <dir> --phase <id>] <document path> [focus text]`

To read a completed review, use `/astra_review --read <reply path> --run-directory <run folder>`.
`--read` only reads the saved result.
Use `/astra_review --retry <run folder>` to continue a fresh job or read its saved result.

## Steps

1. Consume `--run-directory <dir> --phase <id>` before reading the document;
   pass both for phase work, neither for standalone work. The next word is the
   path and the rest is focus. With no path, ask for one in one plain line and stop.
   Resolve a relative path from the working directory; if no file is there, say
   so and stop.
2. Run the review as one command, with `dangerouslyDisableSandbox: true` (it
   reads `~/.codex*` and reaches the network):
   `~/.claude/scripts/lib/py ~/.claude/scripts/astra/astra_review.py [--run-directory <dir> --phase <id>] "<path>" <focus>`
   Test callers use a fresh job before checking for a held reviewer.
   A live caller uses a fresh job when both hosts read the effective `new_open=false`.
   The fresh job keeps the phase header when the caller supplies a run and phase.
   The staff authority can refuse fresh admission. The review then checks for a held reviewer.
   The held route uses the document's reviewer pane under the unit or showrunner when one exists.
   The held role uses `worker.py` with the explicit `astra-reviewer` role and keeps its native conversation.
   Report a busy or unavailable reviewer; do not start a replacement.
   A unit or legacy showrunner uses `assign.sh --role review --operation astra-review` for an unheld document.
   The launcher uses the review run's transport pin.
   If worker end fails, its staff row remains visible in `worker.py list all`.
   The exec hold ends with the launcher process.
   An enrolled live showrunner uses `assign.sh --target consultation-pane --operation astra-review` for an unheld document.
   This route works without a recorded run. Callers outside the staff hierarchy also use it.
   Its consultation pane uses Codex `gpt-6-astra` at `xhigh` with read-only access and approval `never`.
   The sandbox hides host processes. The `host_diagnostics` MCP tools show them: `list_processes`, `list_locks` and `read_process`.
   Every Codex Astra reviewer gets these tools: the fresh job, the consultation pane, the unit route and the held reviewer.
   These tools only read. They run outside the sandbox and need no approval.
   The launcher reads the review from the transcript, then closes the pane.
   - **Claude:** run it with `run_in_background: true`, tell the caller in one
     line that the astra review is running, then end the turn or do other work.
     The task notification is the wait. Never poll it, sleep or read its output
     before then. A review at xhigh can take many minutes.
   - **Pane worker:** start it with
     `~/.claude/scripts/lib/py ~/.claude/scripts/agents/detached_runs.py start --label "astra review" -- <the command>`
     End your turn; the result arrives as your next message.
     Exit 3 means the caller is not a worker; run attached in one call only for that exit.
     A live twin takes priority over `config/detached_runs.conf` `live_run_limit`.
     Exit 4 refuses a new run at that limit and names the live runs.
     Wait for a run's result, or put more files in one run. Never run attached after exit 4.
3. Read the command output.
   - For a fresh job, `Review run <run folder>` gives the folder. Exit 0 can mean that the job started.
     The caller receives a notice when the job ends. The job saves the reply in `<run folder>/document-job.json`.
     Run `/astra_review --retry <run folder>` to read the reply or check a pending job.
   - For a direct review with exit 0, present the full review and the path from the `Saved:` line.
     Add your view only on request or to correct a fact that you can check.
   - For exit 1, report the failure and the account if available. Do not retry with another model or account.
   - For exit 2, report the `astra_review:` error. Keep the specific phase or tips-baseline error.

A direct review saves the prompt, the Codex log and the review under `/tmp/claude/astra/`.

# Fresh designer and reviewer jobs

Each Claude or Codex session in a Herdr pane can start a fresh job. The session needs no staff row.
A session whose staff row has no proved owner is refused.
The caller can start a job with or without an open unit phase.
A call for a designer or a reviewer asks for a high end design or a high end review.
Use `worker.review` for the normal code review of a unit.

## Start a job for one document

`/designer <document> [focus]` and `/reviewer <document> [focus]` start a job for one document.
Each command runs `assign.sh` with the document:

```sh
~/.claude/scripts/direct/assign.sh --role designer --document "$document" --focus "$focus"
~/.claude/scripts/direct/assign.sh --role reviewer --document "$document" --focus "$focus"
```

`assign.sh` writes the brief and chooses a request ID. Before it reserves the document, it prints the request ID and the command that continues the job or reads its reply.
The designer can write the document. The document can be a new file in a folder that exists.
The checkout is the current folder. If the document is outside it, the checkout is the folder of the document.
Add `--request-id <request ID>` to choose the request ID.
Add `--session-dir <run folder> --phase <id>` together to record the unit phase of the job.

## Start a job with a brief

Use a brief when the job needs prior findings, rulings, decisions or more than one document.

1. Save a brief with the caller, document, prior findings, rulings, decisions, and allowed plan paths.
2. Record an empty list when there are no prior findings or decisions.
3. For a designer, list one writable checkout path per line in the file for `--paths`.
4. Choose a request ID for the job.
5. Run the command for the selected role from the caller's session.

```sh
~/.claude/scripts/direct/assign.sh --role designer --request-id design-001 --prompt "$brief" --cwd "$checkout" --paths "$plan_paths" --profile-name 'layout #1'
~/.claude/scripts/direct/assign.sh --role reviewer --request-id review-001 --prompt "$brief" --cwd "$checkout" --document "$document"
```

`--profile-name` takes the raw profile name.
Use `--document` for each input document whose revision the job must save.
Use `--prior-finding`, `--ruling`, and `--nate-decision` for each saved entry.
For `layout #1`, lookup checks `designer.layout%20%231.model` or `reviewer.layout%20%231.model` before the role default.
`assign.sh` uses the family, model, and effort of the selected profile for a fresh job.
The native client uses the selected account home.
Use `/set_model designer` or `/set_model reviewer` to change the saved profile of the role.

A designer can edit only the canonical plan paths in the saved job.
A Codex designer reads the checkout through its read-only shell.
The designer uses `edit_plan` and `write_plan` to edit only its listed plan files.
Codex briefs name these tools for designers and for a producer’s reviewer with writable paths.
A producer can give a Codex reviewer writable paths with `assign.sh --role reviewer --paths "$plan_paths"`.
`--paths` also works with a job for one document. For a designer, it adds paths to the document.
The reviewer can edit the input document only if the file lists it.
Claude reviewers and the reviewers of all other callers have read-only access.

Codex designers use `plan_write`. Codex reviewers use `host_diagnostics`.
A producer's Codex reviewer also uses `plan_write`.
A producer's Codex jobs can use `send_message` with the staff name or ID of a producer, showrunner or unit.
If a question blocks work, the producer’s Codex job uses `send_message` and omits the DONE line until the answer arrives.
Each role’s server runs its tools without approval because a document job cannot approve tool calls.
At launch, both roles disable all other MCP servers in the account for that job.
The launcher checks the native permissions before it delivers the brief.

## Retry and recover a result

1. Keep the request ID, brief, reply, and acceptance receipt.
2. Run `~/.claude/scripts/direct/assign.sh --role <role> --request-id <request ID>` from the caller's session.
   This command continues a pending job. It prints the reply of a job that ended.
   The original command with the same request ID and inputs gives the same result.
3. Read the saved reply or interruption outcome when the job finishes.

The same request ID identifies one fresh job for that caller.
The job stays pending while launch evidence is uncertain.
The job checks the content of each input on retry.
Only one open job can hold each writable path.
A start that no-worker mode, a worker hold or a missing caller pane refuses holds no path.
If a start error leaves the job with no client, the job ends as interrupted and its paths are free. Use a new request ID.
If the reservation reply does not arrive, run the command that the start output names.
After an incomplete turn, the job sends at most one reminder per launch. The client must be idle and ready.
The job records an interruption if the transcript stays idle and the job has no final reply.
If the pane of the job closes, the job ends as interrupted and the caller gets that notice.
An account move restarts the saved brief on the new account. It does not include the job of a caller with no staff row.
Set `document_job_idle_limit_minutes` in `config/production.conf` to change the idle limit.
When the job ends, a notice goes to the caller. A caller with no staff row gets it at its session address.
That notice stops only when the session is proved to have ended and its native ID has no staff row. The saved result stays.
After `/clear`, the session has a new ID and the command does not find the job.
Read the reply in the file that the start output names: `document-job.json` in the receipt folder.
The receipt folder keeps the outcome and any available transcript.
The usage collector saves the usage receipt separately in `document-usage` under its state directory.
The account home keeps the native transcript.
Use a new request ID to authorize another job.
`assign.sh` reads the current files, not the saved copies of the previous job.

A job in `/tmp/claude/astra/` has its run folder as the request ID.
`assign.sh` refuses a session with no readable native ID and a session outside a Herdr pane.

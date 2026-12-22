# Fresh designer and reviewer jobs

Producers, showrunners and unit directors start a fresh job. This includes test callers.
The caller can start a job with or without an open unit phase.
A call for a designer or a reviewer asks for a high end design or a high end review.
Use `worker.review` for the normal code review of a unit.

## Start a job

1. Save a brief with the caller, document, prior findings, rulings, decisions, and allowed plan paths.
2. Record an empty list when there are no prior findings or decisions.
3. For a designer, list one writable checkout path per line in the file for `--paths`.
4. Choose a request ID for the job.
5. Run the command for the selected role from the caller's registered session.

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
Explicit `/astra_review` uses Codex `gpt-6-astra` at `xhigh`.

A designer can edit only the canonical plan paths in the saved job.
A Codex designer reads the checkout through its read-only shell.
The designer uses `edit_plan` and `write_plan` to edit only its listed plan files.
Codex briefs name these tools for designers and for a producer’s reviewer with writable paths.
A producer can give a Codex reviewer writable paths with `assign.sh --role reviewer --paths "$plan_paths"`.
A producer's `/astra_review` job can write `review.md` in the run folder.
Use `/astra_review --paths <file> <document>` to allow more paths.
The reviewer can edit the input document only if the file lists it.
Claude reviewers and reviewers for units and showrunners have read-only access.

Codex designers use `plan_write`. Codex reviewers use `host_diagnostics`.
A producer's Codex reviewer also uses `plan_write`.
A producer's Codex jobs can use `send_message` with the staff name or ID of a producer, showrunner or unit.
If a question blocks work, the producer’s Codex job uses `send_message` and omits the DONE line until the answer arrives.
Each role’s server runs its tools without approval because a document job cannot approve tool calls.
At launch, both roles disable all other MCP servers in the account for that job.
The launcher checks the native permissions before it delivers the brief.

## Retry and recover a result

1. Keep the request ID, brief, reply, and acceptance receipt.
2. Repeat the original fresh job command with the same request ID and inputs after an uncertain result.
3. Read the saved reply or interruption outcome when the job finishes.

The same request ID identifies one fresh job for that caller.
The job stays pending while launch evidence is uncertain.
The job checks the content of each input on retry.
Only one open job can hold each writable path.
After an incomplete turn, the job sends at most one reminder per launch. The client must be idle and ready.
The job records an interruption if the transcript stays idle and the job has no final reply.
An account move restarts the saved brief on the new account.
Set `document_job_idle_limit_minutes` in `config/production.conf` to change the idle limit.
The receipt folder keeps the outcome and any available transcript.
The usage collector saves the usage receipt separately in `document-usage` under its state directory.
The account home keeps the native transcript.
Use a new request ID to authorize another job.
`assign.sh` reads the current files, not the saved copies of the previous job.

An unregistered caller can use `/astra_review <document path>` for a standalone consultation.
A standalone consultation waits for the review and prints it.
Use `/astra_review --retry <run folder>` to recover a fresh review job.

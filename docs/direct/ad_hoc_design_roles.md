# Fresh designer and reviewer jobs

Producers, showrunners and unit directors start a fresh job by default. This includes test callers.
A fresh job leaves existing held roles intact.
Use `/astra_review --resume <document>` for a held reviewer.
Use `assign.sh --role designer --resume --document <path> --prompt <file>` for a held designer.
Use `--role reviewer` for a held reviewer. Supply exactly one document.
Both commands refuse the request if the document lacks the requested held role.
The caller can start a job with or without an open unit phase.
A call for a designer or a reviewer asks for a high end design or a high end review.
Use `worker.review` for the normal code review of a unit.

## Start a job

1. Save a brief with the caller, document, prior findings, rulings, decisions, and allowed plan paths.
2. Record an empty list when there are no prior findings or decisions.
3. For a designer, save the allowed plan paths in a file with one checkout path per line.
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
A reviewer has read-only access.
Codex keeps only `plan_write` for designers and `host_diagnostics` for reviewers.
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
One open designer job can hold each canonical plan path.
When a turn ends without the completion marker, the job sends one reminder.
The job records an interruption if the transcript stays idle and the job has no final reply.
Set `document_job_idle_limit_minutes` in `config/design_roles.conf` to change the idle limit.
The receipt folder keeps the outcome, transcript, and numeric usage receipt.
The account home keeps the native transcript.
Use a new request ID to authorize another job from the saved documents.

An unregistered caller can use `/astra_review <document path>` for a standalone consultation.
A standalone consultation waits for the review and prints it.
Use `/astra_review --retry <run folder>` to recover a fresh review job.

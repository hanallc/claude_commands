# Review regime records

## What it is

The review records connect each merged phase to its findings, review time, merge holds, and merge defects.
`scripts/production/review_regime.py` writes `~/.claude/data/review_regime.jsonl` and reports means by regime.

## How it works

`progress_history.py review-trial --session-dir <run> [--phase-id <id>] [--started <ISO time with zone>]` reports one phase instance.
A named phase selects its open instance or its latest completed instance.
Without `--phase-id`, the command selects the current phase, including a completed phase.

Use the `Started` time from the checkpoint notice for `--started`.
The command counts findings that opened at or after this time.
It also counts old entries without `opened_at`.
It counts only passes and activities that started at or after this time.
Without `--started`, the command counts the whole phase instance.
Two items that run at the same time in one phase share one count.

The phase instance's findings ledger supplies both finding counts and the dispatched rounds.
The current instance uses `findings_state.json`; a parked or closed instance uses `findings_state-<instance>.json`.
The recorder uses the shared reader in `findings.py` to select the instance's ledger.
It counts each ledger entry once for each applicable lens, including routed and closed entries.
An entry counts even when its `finding_opened` event is missing.
Review records and closure replies do not change the counts.

If the ledger has no entry in the window, the command checks completed reviews of the same instance that started in the window.
If any have numbered points, one warning on stderr gives the number of those reviews and the total number of points.
The warning shows how to record each finding with `findings.py open --phase <id> ...`.
A clean review can contain numbered points.
The command still prints the trial line on stdout and exits with status 0.

| Field | Source |
| --- | --- |
| UX findings | Ledger entries whose lens names `ux`. |
| Code findings | Ledger entries with no lens or any lens other than `ux`. |
| Review-worker minutes | Finished review passes, `UX review` activities and `Subagent review` activities. |
| UX check minutes | Finished `UX review` activities. |
| UX repair minutes | Finished fix passes joined to ledger rounds that cover a counted UX finding. |

The recorder rounds each time to the nearest whole minute.
A ledger finding with several lenses contributes to each applicable count.

The line has this form:

```text
review trial: ux <N> findings, code <N> findings, review-worker minutes <M>, ux check minutes <U>, ux repair minutes <R>
```

`scripts/production/merge_checkpoint.py` parses it with `review_numbers(line) -> ReviewTrial`.
The checkpoint script passes the fields to `review_regime.py add`.
The reader ignores unknown keys in old rows.

`review_regime.Row` holds the unit, plan, phase, checkpoint, regime, times, holds, merge defects, findings, review minutes, and optional notes.
The regime is `before`, `trial`, or `after`.
`add` requires times with UTC offsets and refuses a merge time before the start time.
`add` requires `--checkpoint` and resolves it to a full commit hash in the current repository.
It keeps an existing row only when the unit, plan, phase and checkpoint match.
Reports count eligible older rows that have no checkpoint.

`report [--since <ISO date>]` excludes rows with an `excluded` reason.
It reports means for findings, holds, defects, and review times.
It reports the median elapsed hours from start to merge.
A phase with zero UX check minutes receives `excluded: no visible change` unless a reason is supplied.

## Calibration / gotchas

The tracked `review-regime-trial.jsonl` contains a fixed data sample.
The live ledger remains outside Git.
Rows without a plan field do not identify the same key as rows that supply a plan.
Missing metric fields do not mean zero.
Older code counts can describe review records or opening events; current counts use the phase instance's ledger file.
Compare records with the same count definition.

The 2026-11-24 change removed the review watch and its push.

## Why

Phase-instance selection keeps reopened phases separate.
The ledger preserves findings after routing and closure.
The row key lets one unit run several plans without merging their phase numbers.

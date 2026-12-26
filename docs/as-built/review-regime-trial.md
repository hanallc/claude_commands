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
Review records and closure replies of Codex reviewers do not change the counts.

Completed `Subagent review` and `UX review` activities in the window can also supply findings.
A canceled review has no result. It adds no count, no warning and, for a `Subagent review`, no minutes.
A `UX review` that was interrupted, canceled or ended with an error adds only its minutes.
`scripts/direct/subagent_reviews.py` finds the subagent reviews that have no code finding in the ledger:

- A finding whose `--detail` contains `subagent review <id>` belongs only to the reviews that it names.
  The `<id>` is the first eight characters of the activity's instance ID.
- Another finding counts only when its `caught_by` is `worker` or `both`.
  It belongs to the last review that ended before the finding opened, and to the ended reviews that overlap that review.
  If no review ended before, it belongs to the reviews that ran at that time.
- A finding whose only lens is `ux` belongs to no subagent review.

The command adds the findings that the result text of each review without a ledger finding names to the code count.
One UX finding in the ledger settles all UX reviews, because a UX review after a repair judges the old rows again.
Without a UX finding, the UX count is the number of findings that one UX review names. Other UX reviews can name 0.
If two or more UX reviews name findings, they can repeat the same rows, and the UX count is `unknown`.
One warning on stderr then gives the `findings.py open` options one time and no known number.
It replaces the warnings for unreadable UX reviews.

The command reads the result text clause by clause.
It accepts counts by severity, one total, a verdict, closed old findings, and a statement of no findings.
A breakdown follows its total after a colon and has the same sum.
A count with a severity can end in `accepted`, `repaired` or `open`. With `closed`, `fixed` or `stays`, it names old findings.
A text that counts the same severity two times has no readable count.
Examples are `2 blockers, 5 minor, 1 nit`, `5 findings: 2 medium, 3 low`, `7 closed, 2 new minor`, `4 defects, all moved` and `clean`.
If one clause has a different form, or the text gives no count, the review has no readable count.

If a review without a ledger finding has no readable count, the line gives `unknown` for that count.
One warning on stderr for each such review gives its activity text, start time and result text.
The warning also gives the `findings.py open` options that enter each finding of that review.

A `Subagent review` activity that is not closed, was interrupted, or ended with an error has no known result.
It adds no minutes, and the line gives `unknown` for the code count.
One warning on stderr for each such review gives its activity text and start time, and the two ways to settle it:

- Enter each of its findings with the `findings.py open` options in the warning. One finding that names the review settles it.
- Record the review again as completed, with the `--phase-id` option, the same activity text, the `--started-at` value in the warning and its real end.
  Each completed review with the same activity text that ended after the start of the review settles it.

For each `unknown` count that a review without a readable count or a known result causes, one more line gives the number of findings that the command can read.

If the ledger has no entry in the window, the command checks completed reviews of the same instance that started in the window.
If any have numbered points, one warning on stderr gives the number of those reviews and the total number of points.
The warning shows how to record each finding with `findings.py open --phase <id> ...`.
A clean review can contain numbered points.
The command still prints the trial line on stdout and exits with status 0.

| Field | Source |
| --- | --- |
| UX findings | Ledger entries whose lens names `ux`. Without such an entry, the findings named by one `UX review` activity. `unknown` when two or more name findings, or when one has no readable count. |
| Code findings | Ledger entries with no lens or any lens other than `ux`, plus the findings named by subagent reviews that are not in the ledger. `unknown` when such a review has no readable count, or when the result of a subagent review is not known. |
| Review-worker minutes | Finished review passes, finished `UX review` activities and completed `Subagent review` activities. |
| UX check minutes | Finished `UX review` activities. |
| UX repair minutes | Finished fix passes joined to ledger rounds that cover a counted UX finding. |

The recorder rounds each time to the nearest whole minute.
A ledger finding with several lenses contributes to each applicable count.

The line has this form:

```text
review trial: ux <N or unknown> findings, code <N or unknown> findings, review-worker minutes <M>, ux check minutes <U>, ux repair minutes <R>
```

`scripts/production/merge_checkpoint.py` parses it with `review_numbers(line) -> ReviewTrial`.
The checkpoint script passes the fields to `review_regime.py add`.
For an `unknown` count, it omits `--ux-findings` or `--code-findings`, and the row has no value for that count.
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

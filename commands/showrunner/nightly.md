---
description: List open nightly review proposals.
---

# Nightly

Use this command for nightly efficiency candidates.
For a production proposal, use `/showrunner:proposal`.
On the moved proposal route, `decision_items.py add-improvement <owner-id> <title>` returns the List number.

1. Run `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/nightly_review/candidates.py"` in the showrunner session on natedev.
2. Print the output exactly.

The command prints one table of open findings. It prints `no open candidates` for an empty queue.
It writes the same result to `~/rust/hanadocs/nightly improvement list.md`. The variable `NIGHTLY_REVIEW_NOTE` selects another path.

- On `source`, the command reads proposed and deferred lines from `~/.local/state/nightly-review/ledger.md`.
- On `moved`, the command reads List items. The Pick column includes the L number. A deferred item shows its waiting reason.
- The order uses weekly gain. Time comes first, then tokens, then findings without a measurement. Equal gains use the oldest night first.
- The first measured candidate has the word `recommended`. The order keeps pins and moves to the end.
- The Area column shows the scope. The words `also found` and `noted` identify other findings from that night.

Use `/next efficiency` to act on a finding.

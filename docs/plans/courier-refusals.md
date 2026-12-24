# New refusals for a Courier (List 6211)

> **Status: decided by iris on December 24.** Refusals 1, 2, 3, 5 and 7 stay. Refusals 4 and 6 go away. No refusal is live.

A Courier is the unit that delivers urgent mail for one family. `hermes` delivers for Claude and `mercury` for Codex. These refusals apply only to those two units. All other commands and members stay as they are.

| # | What it prevents | Command that nate types | Text that nate sees | Way out |
| --- | --- | --- | --- | --- |
| 1 | A Courier on the wrong family by a model change | `agents set-model units MODEL EFFORT --member hermes` with a Codex model | “hermes delivers mail for Claude. Choose a Claude model, or move the duty first: agents duty move claude-delivery --to STAFF.” | Choose a Claude model, or move the duty |
| 2 | A Courier on the wrong family by a change for all units | `agents set-model units MODEL EFFORT` with a Codex model | “hermes stays on Claude, because it delivers mail for Claude. To change it, move the duty first: agents duty move claude-delivery --to STAFF.” | None needed. The other units move. |
| 3 | A duty for a unit of the wrong family | `agents duty move claude-delivery --to STAFF` with a Codex unit | “NAME runs on Codex. claude-delivery needs a unit on Claude.” | Name a unit on Claude |
| 5 | A delivery duty for a showrunner or a producer | `agents duty move claude-delivery --to SHOWRUNNER` | “NAME: choose an active unit by staff ID or unique name.” | Name a unit |
| 7 | A retirement that gives the duty to the wrong family | `agents retire hermes --duty-to STAFF` with a Codex unit | “NAME runs on Codex. claude-delivery needs a unit on Claude.” | Name a unit on Claude |

Notes:

- The sources of refusals 1 and 2 are `~/rust/hanadocs/iris/messaging-requirements.md` lines 101–103 and `messaging-prototype-plan.md` lines 136–140. They come in phase 2.
- Refusals 3, 5 and 7 come with the two new duties in phase 1. Nobody holds the duties yet.
- Refusal 4 (one unit with both duties) is not needed, because refusal 3 already covers it. Phase 1 still has its check. Phase 2 removes that check together with the start of the family lock.
- Refusal 6 (the exit of a holder) is not built. `agents exit hermes` and the exit of a tree work as today. The command prints one line: urgent mail for Claude waits until hermes runs again or the duty moves. The case “Lost session” of `courier-role.md` then applies.
- A pause works as today. The Courier stops its own work and still delivers urgent mail.
- A retirement of a holder with no new holder is refused today for each duty. That does not change.
- A change of model inside the same family, a change of effort, an account move, a rename and a restart are not refused.

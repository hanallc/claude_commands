# New refusals for a Courier (List 6211)

> **Status: for the approval of nate.** iris brings this table to nate. No refusal is live.

A Courier is the unit that delivers urgent mail for one family. `hermes` delivers for Claude and `mercury` for Codex. These refusals apply only to those two units. All other commands and members stay as they are.

| # | What it prevents | Command that nate types | Text that nate sees | Way out |
| --- | --- | --- | --- | --- |
| 1 | A Courier on the wrong family by a model change | `agents set-model units MODEL EFFORT --member hermes` with a Codex model | “hermes delivers mail for Claude. Choose a Claude model, or move the duty first: agents duty move claude-delivery --to STAFF.” | Choose a Claude model, or move the duty |
| 2 | A Courier on the wrong family by a change for all units | `agents set-model units MODEL EFFORT` with a Codex model | “hermes stays on Claude. It delivers mail for Claude.” | None needed. The other units move. |
| 3 | A duty for a unit of the wrong family | `agents duty move claude-delivery --to STAFF` with a Codex unit | “NAME runs on Codex. claude-delivery needs a unit on Claude.” | Name a unit on Claude |
| 4 | One unit with both delivery duties | `agents duty move codex-delivery --to hermes` | “hermes holds claude-delivery. One unit cannot hold both delivery duties.” | Name another unit |
| 5 | A delivery duty for a showrunner or a producer | `agents duty move claude-delivery --to SHOWRUNNER` | “NAME: choose an active unit by staff ID or unique name.” | Name a unit |
| 6 | Urgent mail with no Courier after an exit | `agents exit hermes --why TEXT` | “hermes delivers urgent mail for Claude. Move the duty first: agents duty move claude-delivery --to STAFF. To stop only its work, run agents pause hermes.” | Move the duty, or pause |
| 7 | A retirement that gives the duty to the wrong family | `agents retire hermes --duty-to STAFF` with a Codex unit | “NAME runs on Codex. claude-delivery needs a unit on Claude.” | Name a unit on Claude |

Notes:

- iris agreed on December 24 that refusals 3, 4 and 5 come with the two new duties in phase 1. Nobody holds the duties yet. Refusals 1, 2, 6 and 7 stay off until nate approves them.
- An exit of the whole tree above a Courier also stops at the Courier. The other members exit.
- A pause works as today. The Courier stops its own work and still delivers urgent mail.
- A retirement of a holder with no new holder is refused today for each duty. That does not change.
- A change of model inside the same family, a change of effort, an account move, a rename and a restart are not refused.
- When the last unit on Claude must exit, there is no unit to take the duty. Then turn the route off first: `courier.route.claude` in `send.conf`. The exit is then permitted, and urgent mail uses the present sender.

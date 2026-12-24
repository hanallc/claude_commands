---
description: Review one pending item with the user.
argument-hint: "[change | proposal | efficiency | question | investigation] [oldest | newest] [all-below] | <change ID>"
---

# Next

**Usage:** `/next` · `/next <kind>` · `/next [<kind>] oldest` · `/next [<kind>] newest` ·
`/next [<kind>] [oldest|newest] all-below` · `/next to the end` · `/next <change ID>`

Kinds: `change`, `proposal`, `efficiency`, `question`, `investigation`. The words "next", "next change", "next
proposal", "next efficiency proposal", "next question", "next oldest" and "next newest" mean this
command too.

- No kind: the most urgent item of all five kinds.
- A kind: the most urgent item of that kind.
- `oldest` or `newest`, alone or with a kind: the oldest or newest item instead (user,
  2026-10-22).
- `all-below`, with any of the above: also the items of every production below this one.
- A change ID, such as `C1535` or `<list>/C1535`: that one change row. Run
  `next_item.py show --id <ID>` (with `--production` outside the showrunner session).
  It pins nothing. A row with a verdict, or an ID on no list, prints one line: show that line and stop.

Any other argument: print the usage line and stop.

The user asks for one item and works on that one. Show it in full, wait for
their answer, record the answer, then stop. Never show the item after it, also
when the answer settles it or more items wait: the user asks for the next one
when they want it (user, 2026-10-20). The user can also move the shown item to
the end of its list (user, 2026-10-22).

Use the List number and title, such as `List 2290 — Panels keep shields` (List 2304).
Use only the title when the item has no List number.
Never show the user an I, C, Q, P or E number.
Keep reply arguments for commands only.

Every kind is scoped to one showrunner: the items of its own production
only, from its own unit directors. It never shows the items of the showrunner
above it, and by default not those of the showrunners below it, which show
their own. So each showrunner's review is complete for its level (user,
2026-10-27). `all-below` adds every production below it, at any depth. The
user runs `/next` in the showrunner whose work they want. Run it in the
showrunner session, or pass the showrunner name.

## Order

One order for all five kinds, from `~/.claude/scripts/lib/urgency.py`:

1. What the user called important, the newest mark first.
2. What blocks work.
3. What is due soon, the soonest due first.
4. Normal.
5. Later.

Inside a level the higher value goes first where a kind has one (a proposal's
score, an efficiency gain), then the oldest. Across kinds a value never
compares: the level decides, then the oldest. `oldest` and `newest` order by
age, and the level breaks a tie. An item with a prerequisite comes after it.

An item the user moved to the end goes after every other item of its kind, in
each order, until the user calls it important again. The item shown stays
current until it has its answer, also when a more urgent item arrives.

## Show

1. Run `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/next_item.py" show [--kind <kind>] [--order oldest|newest] [--all-below]`.
2. Add `--production <showrunner name>` outside the showrunner session, for every kind.
3. Judge the item against current events.
4. Print its verdict line only for `obsolete` or `in conflict`.
5. Present the item under its kind's section below.

The command prints the item's kind, then the item or a message that no item waits.

## Current events

Judge every item of every kind before you show it (user, 2026-11-05). The item
may be days old. The work around it may have changed. Use what you already know
first, read git only for the files the item names, and start no worker.

Check, and stop when the answer is clear:

1. The open plans, and the current phase of the owning unit (`/showrunner:units`).
2. Merges since the item's date: `git log --since=<date> -- <files it names>`.
3. The user's recent rulings: your memory and this session.

Classify the item:

- `current`: nothing since its date changes it. Print no verdict line.
- `obsolete`: the work is done, removed or replaced.
- `in conflict`: it clashes with work in progress or a ruling, such as a tuning
  proposal for code the user is redoing. Name that work.

For `obsolete` or `in conflict`, print one verdict line with its reason and evidence (commit, plan, ruling or phase).
Recommend the kind's own answer: for `current`, the answer the item deserves; for `obsolete`, close it.
For `in conflict`, defer it, decline it or reshape it.
Show an obsolete item too: the user answers it.
The one exception is an efficiency item already fixed, which its section records as done.

## To the end

When the user says to move the shown item to the end of its list, run
`next_item.py move-to-end --kind <its kind>`, with the same `--production` and `--all-below`. Say it moved, and stop: do not
show the next item.

## Important

When the user calls an item important, mark it: `mark-important` on its
kind's script (below).

## change

The next change for the user to check, from its current and earlier lists.
A row follows the staff id in its Producer cell. With no Producer and no verdict,
it follows a staff id in its Production cell. A unit id gives that unit's current
production, and a showrunner id gives that showrunner's production. A Producer id
with no staff row is unrouted. Any other row belongs to its list's production.
Mark: `change_review.py mark-important --row <id>`.
Copy the separate `--row` argument, such as `--row <list>/C9`, into the command.
Its prefix names the responsible showrunner from the shared staff resolver.
The list-based ID remains valid.
Use `--list <path>` when the reply ID matches several lists.
Say what changed, how to try it, and what the user sees.
Record the verdict through `/change_review` → verdict.

## proposal

Read the proposal report on the List when the proposal route is `moved`.
On `source`, read the issue file or the file that the backlog line names.
Give the title, the change and the reason.
Show the proposed ranking on one line.
Use `proposal_issue.py mark-important <path>` for an important proposal.
Use the List path or the original issue path for a moved proposal.
Record the answer through `/showrunner:proposal`.

## efficiency

On `source`, read the ledger that the production document names under `Efficiency ledger`.
With `all-below`, include each production below it. A production without a ledger has no source candidates.
On `moved`, use the List item. A deferred item stays open with its reason.
The reports are in `<night>/config.md`, `<night>/rust.md` and `<night>/messages.md` beside the ledger.

1. Check the finding with its measurement script or cited line when the check costs little.
2. Record a finding that already has a fix as `done`.
3. Present only the current finding.
4. After the current-events check, give the current and proposed lines with the file and line number.
5. Give the measured gain and the cost.
6. End with `approve (recommended — reason) / decline / defer / elaborate`.
7. Offer `relay` in place of `approve` for work that belongs to another session.

Record the decision immediately. Never edit the ledger by hand.

`~/.claude/scripts/lib/py ~/.claude/scripts/nightly_review/candidates.py outcome <id> <state> [--ledger <path>]`

Use `E<n>` on `source`. Use `L<n>` on `moved`. An old E number also selects its item.
Pass `--ledger` for a ledger other than the nightly ledger.
The states are `accepted --applied '<repo> <sha>'`, `declined`, `deferred --waiting-why '<reason>'`, `done` and `relayed`.
Apply an approved change. Commit and push only when the user says so.

## question

If `/next` shows a sent Question, keep its full key and fixed owner.
Show the Question and the recipient's reply.
To mark it important, run `update_registration.py mark-important --key "<key>" --production <fixed owner>`.
When the user accepts the reply, run the displayed `answer --key` command to mark the Question read.

For a Question filed outside Review, use `--item` when the title identifies one Question.
If the command lists matching keys, select the intended Question and use its full `--key`.

In a producer session, `/next question` reads the producer's question folder.
The Review page sends an answer to the producer's current session.
To answer in chat, run `update_registration.py answer --production <producer name> --item "<its text>"`.
Use its relay line to send the answer to the producer.

A Question with a pending follow-up stays out of `/next`.
Mark a Question important with `update_registration.py mark-important --production <showrunner name> --item "<its text>"`.
Ask the full Question and show its reason and choices.
Follow the instructions in the Throughout section of `/showrunner:produce`.
Remove the Question through the Open-questions list.

An item shown with `asked by <unit>` was filed with `/unit:question` or
`/showrunner:question`. When the user answers it, run `update_registration.py
answer --production <showrunner name> --item "<its text>"`. It removes the item and
prints whom the answer goes to:

- `relay: to <unit>`: send the unit the answer, beginning
  `From the user (via the showrunner): `, with the question's one-line text.
- `relay: to the showrunner of <showrunner name>, for <unit>`: the item is a production
  below this one (`all-below`). Send the answer to that production's
  showrunner, beginning `From the user (via <your name>): `, naming the unit
  and the item. That showrunner relays it to its unit.
- `relay: none`: act on the answer here.

## investigation

`/next investigation` reads answer-ready records through `review_items.py`.
Show the user the title, question and answer. Keep the final command line private.
When the user marks the answer read, run `investigation.py read --owner <owner> --id <id>` with the supplied arguments.
Open investigations wait for the owner and do not appear in `/next`.

## Review actions

On the source route, all five kinds have Send feedback, Ask question and Later.
Proposals and efficiencies also have Approve and Decline.
Both actions mark the record Done.
Approve sends the words and command to the owner showrunner. Run the command when it arrives.
Decline records the answer. Send feedback closes questions, investigations, proposals and efficiencies.
Ask question moves them to Waiting.

On the moved route, use Work on now or Add to queue for a New proposal.
Use Turn into or Close for a Delivered proposal.
An old form saves the button name and the words as a message on the item.

On a change, Send feedback and Ask question send the words to the showrunner and move the change to Validating.
Answer it with `change_page.py answer-question --item <Review key> --question <id> --text "<answer>"`.
An answer that makes a new List item adds `--new-item L<n>`; an answer that says new item without it is refused.
Use the question ID from the request message for all five Review types.
The item returns to Open with the answer in its log.
Later takes a date and time and hides the item from Review, the count and `/next` until then.

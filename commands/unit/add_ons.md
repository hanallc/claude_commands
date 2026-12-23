---
description: Review a unit run's pending add-ons.
---

# Direct — next items

**Usage:** `/unit:add_ons`

Check `plan_tool.py format` before each assessment, review or reply.
If it prints `sequenced`, follow “Found work” in `~/.claude/docs/direct_plan_format.md` even for a phased plan.
After the move, apply that rule to late showrunner answers. Skip <ReviewPendingAddOns/> and both next-item files.

If no `/unit:direct` run is active, say so in one line and stop.
Before the move, `/unit:add_ons` reviews `${NEXT_ITEMS_PENDING}` through <ReviewPendingAddOns/> in the current session.
After the move, `/unit:add_ons` uses “Found work”.

`/unit:direct` reads this file at each phase boundary and at every interactive
point. It defines <ConsiderNextItems/> and <ReviewPendingAddOns/> in full. Never
work from memory of an earlier read: silence in automatic mode and the
one-line reporting rule are the parts that drift.
Phase-end order: `~/.claude/docs/direct/phase_end.md` → <PhaseEnd/>.

Everything below is the contract.

---

<ConsiderNextItems>
Before the move, assess phased plans only. After the move, assess both plan formats.
The unit director performs this assessment. Do not launch another agent.
In loop or verbose mode, read the current Work Order. In `single`, read the current `As-built` block.
In all modes, read the phase diff and the remaining `todo` Work Orders.
Read `${SESSION_DIR}/phase_review_retrospective_<phase>.md` and `${SESSION_DIR}/phase_review_outcomes_<phase>.md`.
Only before the move, also read `${SESSION_DIR}/next_item_amendments_<phase>.md` and `${NEXT_ITEMS_PATH}` when present.
Inspect relevant consumer or crate code within scope only when those sources cannot confirm a candidate.

A candidate must be needed for the plan's broader outcome and target an
in-scope consumer named by Delegation Context, the crate's API/implementation,
or a crate example. Exclude a current-phase defect, work already owned by a
remaining Work Order, and optional polish or an idea that is not required.
Handle current-phase defects under <PhaseEnd/> step 3; in `single`, return them
to <Synthesize/>.

After the move, ask about each candidate under “Found work”. Skip the rest of this block.

Before the move, each new candidate is an `add` proposal with title, target, need, completion
condition, source phase, and `Class: gate`. Write the title as one plain
sentence saying what changes for the user, with no file, type or phase name:
`/showrunner:proposals` shows it to the user as written. Import each architect proposal with
its exact `Action`, `Current`, `Target`, `Proposed`, `Why`, source phase, and
`Class`, then delete its amendment artifact. Deduplicate all proposals by action,
target, and observable outcome against `${NEXT_ITEMS_PATH}` and
`${NEXT_ITEMS_PENDING}`.

**Obey each proposal's `Class`**, assigned by <NextItemAmendments/> in
`~/.claude/commands/plan/phase_review.md`; do not re-derive it. `apply` is an
as-built correction to an item already in `${NEXT_ITEMS_PATH}`: write every one
now, in one edit, and report them as a single line naming the count and the
file — never as a list or a question. `gate` is an add-on: append it to
`${NEXT_ITEMS_PENDING}` and continue. Nothing here asks the user, stops the
loop, or holds an auto window open, and no add-on reaches the repository
without a disposition from <ReviewPendingAddOns/>.
</ConsiderNextItems>

<ReviewPendingAddOns>
Skip this step after the owner moves.
Run only when `${NEXT_ITEMS_PENDING}` is non-empty **and** the run is at an
interactive point: it is already stopped waiting on the user for a project
decision, a verbose gate outside an auto window is about to ask, the user has
just steered the run with an instruction that is more than an authorization
word, the run is ending through <RunSummary/>, or the user typed
`/unit:add_ons`. Automatic mode never stops for this; a run the user has
walked away from accumulates and stays silent.

**In a production unit the showrunner settles add-ons, not the user**
(`~/.claude/docs/production_format.md` → <ProductionUnit/> item 2; user,
2026-10-12), and no interactive point is needed. At <PhaseEnd/>'s add-on
check, when `${NEXT_ITEMS_PENDING}` holds an item not yet sent, send the
showrunner one message and keep working:

```
<n> add-ons for your call.
1. <title> — recommend current|next|drop: <reason>
```

Add `Sent: <HH:MM zone>` under each item sent, so no item is sent twice. The
answer names a disposition for each number. Apply each as the list below says
when it arrives, with no `/adhoc_review` and no question to the user; at
<RunSummary/> the choices are `next` and `drop`. Never stop the run to wait
for the answer, and never hold an add-on for the user: one that only the user
can judge is the showrunner's to take to them. The rest of this contract is
for a run outside a production, where the user is the one who answers.

At a stop for a decision, resolve that decision first. Then say
`<n> add-ons accumulated since Phase <id>.` and invoke `/adhoc_review` over the
pending items with these settings: no working-doc question, since each
disposition is recorded by where the item lands; skip the shared-model step;
choice line `current (recommended — <reason>) / next / drop / elaborate`, with
the recommendation on whichever fits the item. At <RunSummary/> the plan is
closed, so the line is `next / drop / elaborate` and an item the user wants
built is a new run. A gated `remove` of an existing item offers
`remove / keep / elaborate`.

- `current`: place it in the remaining `todo` phase whose Work Order already
  owns the files or consumer it touches; otherwise the phase just before the
  first one that depends on its result; otherwise a new last phase. Edit that
  Work Order per <MaintainWorkOrders/> in `phase_review.md`, rerun its
  validation, and state the placement in one line. A phase the user names
  overrides this.
- `next`: write it to `${NEXT_ITEMS_PATH}`, creating the file with the structure
  below when absent.
- `drop` or `keep`: discard the proposal. A dropped add never enters the
  repository.

```
# <plan title> — Next

## Items to consider

- [ ] **<title>**
  - Target: <in-scope consumer | crate | crate example>
  - Why needed: <missing capability>
  - Completion condition: <observable result>
  - Revealed by: Phase <id>
```

Remove each resolved entry from `${NEXT_ITEMS_PENDING}` as it lands and delete
the file when empty. Mid-run, plan and next-file edits join the next phase
checkpoint; after <RunSummary/> in loop or verbose, commit a changed
`${NEXT_ITEMS_PATH}` alone as `docs(<plan-slug>): next items` with the session
trailer; in `single`, edits remain uncommitted.
</ReviewPendingAddOns>

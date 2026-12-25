---
description: Review a completed plan phase.
---

Use this after implementing a phase of a multi-phase plan. Review prose is
ephemeral: write it only under `${SESSION_DIR}`, use it to update remaining Work
Orders and prepare as-built input, then let `/unit:direct` delete it after the
shrink. The forward review also checks the plan's sibling `{plan-name}-next.md`
when present. Never append review prose to either file.
Phase-end order: `~/.claude/docs/direct/phase_end.md` → <PhaseEnd/>.

**Read `~/.claude/docs/type_design.md` first and follow it.** Apply its type-name
and `Option<T>` rules to the temporary retrospective, remaining-phase review, and all
Work Order revisions. Include its complete contents verbatim in the architect
subagent prompt so the reviewer receives the same contract as `/unit:direct`.

**Direct-ready plans.** If the plan follows `~/.claude/docs/direct_plan_format.md` (a `## Delegation Context` section + per-phase `#### Work Order`), this command must keep every remaining phase **dispatch-ready**: learnings are folded *into* the remaining Work Orders (Spec, Files, Acceptance gate, and especially **Constraints from prior phases**), not merely appended as review notes. The test after this command runs: `/unit:direct <plan> phase <next>` can assemble its prompt with zero codebase research. See `<MaintainWorkOrders/>` in Step 5.

**Sequenced plan.** For `### Item` headings, follow “Sequenced plan” in `~/.claude/docs/direct_plan_format.md`.

- Treat each result as a phase. Use its item number as the phase ID.
- Review the remaining results. Exclude items that the List shows as Delivered or Closed.
- Skip the `status: done` edits. The List holds the state.
- Edit the document in place. Run `plan_tool.py save --plan <document>` after each edit.

**Work source.** If `plan_tool.py format` prints `sequenced`, follow “Found work” in `~/.claude/docs/direct_plan_format.md` even for a phased plan.
After the move, skip all instructions for `NEXT_ITEMS_PATH`, `NEXT_ITEMS_PENDING` and the amendments file.
After the move, use “Found work” for next-item candidates and architect proposals even in auto mode.
The auto mode rules below still apply to other findings.

**Auto mode.** The `/unit:direct` loop supplies the `auto` token in `$ARGUMENTS`.
In this mode, ask only the questions that “Found work” permits.
Put significant findings that survive filtering into the affected Work Order as `**Pending decision:**` blocks.
Use the format in `~/.claude/docs/direct_plan_format.md`. Without `auto`, follow the steps below.

## Step 1: Locate the plan doc

The plan doc should already be in conversation context — it is the doc the just-completed phase came from.

- Strip the `auto` and `skip-architect` tokens from `$ARGUMENTS` first — they are mode switches, not paths.
- If exactly one plan doc is in scope, use it.
- If `$ARGUMENTS` names a path, use that path (overrides inference).
- If no plan doc is in scope, **ask the user** for the path before proceeding. Do not infer one. This case should be rare.
- Under `/unit:direct`, inherit its `${SESSION_DIR}` and `${WORKING_DIR}`.
  Invoked standalone, create a session with `prepare_session.sh` now so every
  temporary review artifact has an explicit owner.
- Only before the move, use the caller's `${NEXT_ITEMS_PATH}` if available.
  If the caller supplies no path before the move, derive `{plan-name}-next.md` beside the plan under `/unit:direct`'s naming rule.
  The file is optional.

State the path you picked in one line: `Reviewing <relative/path/to/plan.md>.`

## Step 2: Identify the phase that just completed

Infer from conversation: the most recently implemented phase is the one being reviewed. State which phase in one line: `Phase under review: <phase number / title from the plan>.`

If the conversation does not make the phase obvious, ask the user one clarifying question and wait.

## Step 3: Record a temporary retrospective and mark the phase complete

1. Mark the phase complete in the plan's existing convention. In loop/verbose,
   the code checkpoint already set `status: done`; keep its `#### Work Order`
   until `/plan:shrink`. In `single` or standalone, set `status: done` here.
   Do not edit any earlier `done` phase.
2. Write `${SESSION_DIR}/phase_review_retrospective_<phase>.md` using:

   ```text
   Phase <id>: <title>

   **What worked:** <one or two terse bullets>
   **What deviated from the plan:** <bullets — scope changes, approach changes, anything the plan did not predict>
   **Surprises:** <bullets — things learned during implementation that the plan author did not know>
   **Implications for remaining phases:** <bullets — concrete effects on later phases; this is the bridge into Step 4>
   **Split observed:** <bullets — which files or crates turned out independent; the hub file every writer needed; whether the test lane was real; whether a writer finished early and took a test slice>
   **State and consequence audit:** <one disposition per new or changed state/outcome, or `None`>
   ```

   Drop empty fields. Keep bullets short and concrete. This file is input to the
   remaining-phase review and closeout shrink; it never enters the repository.
   Read **Split observed** from `${SESSION_DIR}/board.log` — the `register`
   and `handoff` posts say which worker held which role, and when — and from the
   two `${PHASE_DIR}/impl_summary_<slot>.txt`; never reconstruct it from memory. It is what
   `<MaintainWorkOrders/>` assigns workers to the remaining Work Orders from.

<StateAndConsequenceAudit>
Always perform this audit, including when the caller passes `skip-architect`.
For every new or changed semantic state, transition, failure, availability,
recovery condition, diagnostic, or externally observable lifecycle, record:

1. Who produces it and how long it persists.
2. Which code or application consumers can observe it.
3. Whether it is implementation-only, application-observable, or
   user-actionable.
4. For a user-actionable outcome, what the user sees or can do, including
   recovery, diagnostics, reflection/BRP, documentation, and examples where
   applicable.
5. Its destination, named from this set: a test, an example in this repository,
   a feature in a consuming application, a reified tool in a tool-graph or
   node-runtime repository, or none. For each destination in this repository, name its remaining Work Order and acceptance test.
   Keep a destination when it waits on code or belongs to another repository.
   Before the move, name `${NEXT_ITEMS_PATH}` for work outside the plan and record a next item.
   After the move, use “Found work” for that candidate.
6. When no external surface is appropriate, `implementation-only because
   <reason>` instead of silently omitting it.

Put each disposition under `State and consequence audit` in the retrospective.
Treat an unowned required consequence as an implication for remaining phases or
a necessary next-item candidate. Treat a missing surface required by the
completed Work Order as a current-phase defect. In loop/verbose, insert a
follow-up phase next per `/plan:to_phased_plan` <PhaseNumbering/> and run it
next. In `single`, return the defect to <Synthesize/>. Standalone, fix it before
Step 6.
</StateAndConsequenceAudit>

## Step 3.5: Sweep process comments out of the implementation diff

Before dispatching the review, inspect the implementation diff for the phase: use the working-tree diff if the phase is uncommitted, or the phase commit diff if it has already been committed.

If the phase is uncommitted, first run `git status --short` and `git add -N` every untracked file the phase created (excluding orchestrator-owned files such as handoff docs). `git diff` does not show untracked files at all, so a new source file is invisible to this sweep and to the architect review that follows — and new files are exactly where fresh process comments accumulate. Verify by name that every file the phase claims to have created appears in the diff before continuing.

Remove or rewrite source-code comments that describe phase history, planning decisions, review process, or temporary rationale tied to the just-completed plan phase. Code comments should explain the code as it exists now, not narrate how it got there.

Remove comments that mention phase numbers, "for this phase", "per the plan", "decision from review", "temporary until Phase N", or similar process/history markers.

Keep comments that explain durable code facts: invariants, safety constraints, non-obvious API contracts, performance tradeoffs, data-format requirements, or behavior future maintainers need regardless of the plan history.

Scope this sweep narrowly:

- Only inspect files touched by the just-completed phase.
- Only edit comments. Do not change runtime behavior.
- Do not remove user-facing documentation, changelog text, or comments that are still the best place to document a durable code constraint.
- If a comment contains both process history and a durable constraint, rewrite it to keep only the durable code constraint.

If any comments were removed or rewritten, include that in the final update's `Learned and applied` row.
In loop/verbose, leave those source-comment edits in the tree for the next
phase's checkpoint commit.

## Step 4: Dispatch an architect review of the remaining phases

**Skip this whole step when `$ARGUMENTS` contains `skip-architect`.** The caller
has already applied the trigger test in `/unit:direct`'s `<RunPhaseReview/>`
and determined this phase produced nothing for an architect to find. Write
`not run — phase matched its plan` into the final update's architect row and go
straight to Step 5; the temporary retrospective's implications still get folded into the
remaining Work Orders exactly as written there, and its **Split observed**
still assigns workers to them per `<MaintainWorkOrders/>`. Do not override the token or
re-derive the trigger test — the caller has the review results and the ledger,
this command does not.

The architect reviews the remaining phases against the implementation and the lessons from this phase.
Before the move, the architect also reviews `${NEXT_ITEMS_PATH}` when present.

**When the caller names a scope** — a list of phases whose Work Orders reference
what actually changed — those are the architect's subject. It still reads the
others for consistency, but it verifies the named ones against real code. An
unscoped invocation covers every remaining phase as before.

1. Write the prompt to `${SESSION_DIR}/architect_prompt_<phase>.md`.
2. Select an open worker under `/unit:direct`'s `<RunPhaseReview/>`.
3. Dispatch the review through `assign.sh`.

```sh
bash ~/.claude/scripts/direct/assign.sh --role review --to "<full-worker-name>" \
  --session-dir "${SESSION_DIR}" --cwd "${WORKING_DIR}" --phase <phase> \
  --prompt "${SESSION_DIR}/architect_prompt_<phase>.md" --pass <pass_index>
```

If every open worker is busy, replace `--to "<full-worker-name>"` with `--new-worker <free review name>`.
For a phase review outside a unit run, omit both worker options.

- Set `--pass` to one past the phase's last code review index.
- Use the session from Step 1.
- Apply `/unit:direct`'s `<DispatchContract/>` for progress and completion.

The prompt must include:

- The absolute path to the plan doc.
- The owner's work source. Only before the move, include the absolute `${NEXT_ITEMS_PATH}`.
  In that case, tell the architect to read the file if present. An absent file means no approved next items.
- The phase that just completed (number and title).
- A directive to read the implemented code referenced by that phase (so its review reads what actually exists, not what was planned).
- A directive to read
  `${SESSION_DIR}/phase_review_retrospective_<phase>.md` and not search the plan
  for retrospective or review prose.
- The complete contents of `~/.claude/docs/type_design.md`, under a `Type Design
  Contract` heading.
- The inline sentence: "We believe in three gods, Simple, Fast and Beautiful,
  with correctness as the floor beneath them."
- The review questions:
  1. Are any remaining phases now redundant, partially redundant, or already satisfied by what was just built?
  2. Do any remaining phases need re-scoping (smaller, larger, split, merged, reordered) given the implications surfaced in the retrospective?
  3. Are there new risks, dependencies, or sequencing constraints that the plan does not yet name?
  4. Are any assumptions in the remaining phases now invalidated?
  5. Are there gaps — work the plan does not cover but that the implemented
     phase has revealed as necessary? For every state or outcome in the
     retrospective's `State and consequence audit`, confirm who can observe it,
     what a user should see or be able to do, and which remaining Work Order
     owns that surface and its acceptance test. If no external surface is
     appropriate, confirm the implementation-only reason.
  6. (Direct-ready plans only) For each remaining phase, is its `#### Work Order` still self-contained — could a fresh codex session implement it from the named files + Delegation Context alone? Name any Work Order that now needs an added **Constraints from prior phases** fact, a corrected file/line ref, or a changed acceptance gate because of what just shipped.
  7. Do type names state their semantic role, state, lifetime, or guarantee
     without requiring the reader to inspect callers? Does any remaining phase
     introduce or retain a bare `Option<T>` in a domain-owned type or API where
     a semantic type should replace it, including conversion around an external
     API boundary?
  8. After the move, identify necessary results missing from the plan and proposals to remove planned work.
     Name the target item and give evidence for each proposal.
     Before the move, if `${NEXT_ITEMS_PATH}` exists, did this phase or the revised remaining plan
     make any item inaccurate, redundant, already satisfied, or aimed at the
     wrong target? Quote the current item and propose its exact replacement or
     removal with concrete evidence. Do not propose optional polish.
  9. (Direct-ready plans only) For each remaining phase, does its **Workers**
     still describe a real partition against the code that now exists —
     disjoint owner sets, one owner per hub file, a test lane that exists? Name
     a better opening where one is visible, in the field's own words
     (`1 writer + 1 tester` or `2 writers`, then one line per slot).
- **The narration instruction**, verbatim: *"Narrate as you go: before each new
  activity, output one short present-tense line of plain text naming it. These
  lines stream to a liveness monitor."* This is what makes the dispatch legible
  in the wrapper heartbeat digest. Do **not** give the architect the heartbeat file path —
  it runs read-only and cannot write; its narration reaches the heartbeat log
  through the `[wrapper]` digest instead. Same rule as a code review prompt.
- Output format: a numbered list of findings. Each finding has a one-line title,
  a body of one to three sentences, and a `Severity:` tag — `minor` (safe to edit
  straight into the plan), or `significant` (changes scope, ordering, or
  architectural intent and needs user approval before editing). A Q8 finding
  also has `Destination: next-items`, `Action: add|amend|remove`, `Current:`
  quoted verbatim for `amend`/`remove`, `Target:`, and `Proposed:` with the exact
  new item, replacement text, or `remove`.

The architect does **not** edit the plan. It returns findings only.

## Step 5: Fold findings back into the plan

<NextItemAmendments>
After the move, separate `Destination: next-items` proposals from ordinary findings.
Combine duplicates and exclude unsupported proposals, optional changes and current-phase defects.
The director handles the remaining architect proposals under “Found work”.
Skip the rest of this block after the move. Keep the current-phase defect procedure in <StateAndConsequenceAudit/>.

Before normal finding routing, remove every `Destination: next-items` finding
from the plan-finding set. Deduplicate by current item and observable outcome,
reject unsupported or optional changes, then write validated proposals to
`${SESSION_DIR}/next_item_amendments_<phase>.md` with `Action`, `Current`,
`Target`, `Proposed`, `Why`, source phase, and **`Class`**.

`Class` is `apply` or `gate`, and it decides whether the user is asked.
Rewriting an item the user already approved so it describes the code that now
exists is the same operation `/plan:shrink` and `/plan:to_as_built` perform on
completed phases — an as-built correction, never a decision. What earns a gate
is a judgment about what is worth doing, and every new item is one.

A proposal is **`apply`** when the shipped code decides it and the item is
already in `${NEXT_ITEMS_PATH}`: any `amend`, however large — a drifted file or
line reference, a re-key onto a type this phase introduced, a re-target at the
crate that now owns the work, a capability moved out because a phase absorbed
it, a restatement of what would satisfy the item now that the surrounding code
has changed; and any `remove` the shipped code has already satisfied. An `amend`
is never gated for changing what the item asks for.

A proposal is **`gate`** when it rests on judgment: **every `add`**, and a
`remove` proposed because the work looks not worth doing, out of scope, or
superseded by a direction nobody has taken yet. Nothing new enters the next
file, or the current plan, until the user places it through
<ReviewPendingAddOns/>. When an `amend`/`remove` split is genuinely unclear,
`apply` — a wrong record edit is one line to revert.

**A defect in what this phase just shipped is never an `add`.** It is a
current-phase defect: in loop/verbose, insert a follow-up phase next per
`/plan:to_phased_plan` <PhaseNumbering/> and run it next; in `single`, return it
to <Synthesize/>; standalone, fix it before Step 6. A Work Order's **Files**
list is the scope the plan predicted, not a limit on what this phase may repair.

Under `/unit:direct`, stop there; <ConsiderNextItems/> writes the `apply` ones
and accumulates the rest for <ReviewPendingAddOns/> at the run's next
interactive point. Invoked standalone, write every `apply` proposal to
`${NEXT_ITEMS_PATH}` now and report it as one line naming the count and the
file; walk the `gate` proposals through <ReviewPendingAddOns/> in
`~/.claude/commands/unit/add_ons.md` before Step 6; then delete the
artifact once every proposal is resolved.

Do not route an `apply` proposal to the user under any framing — not as a
question, not as a list awaiting acknowledgement, not as a "confirm before I
apply". A correction with verified evidence and no alternative answer is not a
decision, and presenting it as one spends the user's turn to buy nothing.
</NextItemAmendments>

Execute <NextItemAmendments/> before `<MinorFindings/>` or
`<SignificantFindings/>`.

<MaintainWorkOrders>
**Direct-ready plans only** (skip for plans not in the format-doc structure).
Before processing findings, keep the remaining Work Orders dispatch-ready:

**Write boundary:** only remaining `todo` Work Orders may change. The current
phase is replaced later by shrink; every earlier `done` phase must remain
byte-identical.

1. **Propagate forward.** Apply the **Propagate-Forward** rule from the format doc
   (`~/.claude/docs/direct_plan_format.md` → "Forward-propagation") for the facts
   the just-shipped phase produced. This is the single most important maintenance
   step: it is what lets the next `/unit:direct` assemble without research.
2. **Reassign workers.** For each remaining Work Order that shares files or crates with
   the shipped phase, revise its **Workers** from the retrospective's **Split
   observed** and any Q9 finding: owner sets that turned out independent, the
   hub file every writer needed, a test lane that was or was not real. Add
   **Workers** to any remaining Work Order that lacks one (format doc rule 7).
   Mechanical, no gate.
3. **Apply each Q6 finding** by editing the named Work Order in place — add the
   missing constraint, fix the drifted file/line ref, adjust the **Spec** or
   **Acceptance gate**. Do not record these as prose-only notes; the Work Order
   text itself must change so it stays self-contained.
4. **Self-containment check.** After edits, each remaining Work Order must still be
   implementable from its named files + Delegation Context alone. If a finding
   widened scope, update **Files** and **Spec** to match.
5. **Own every consequence.** For each application-observable or
   user-actionable audit disposition, name the remaining Work Order that owns
   its surface and acceptance test. If none does, route the required work as a
   plan gap or next-item candidate; never leave it only in retrospective prose.
6. **Revalidate the complete Work Orders.** Run the command below separately
   for every remaining `todo` phase. Do not validate archived `done` Work
   Orders, which this command must leave byte-identical:

   ```sh
   env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.berth.work_order \
     --repository-root "${WORKING_DIR}" validate --document "${PLAN_DOC}" \
     --phase <todo-phase>
   ```

   This shared tagged contract validates Goal, Spec, and Files together, and a
   non-empty Workers wherever the field is present. After any Files edit or newly
   named implementation path, rerun this command; failure blocks Step 6.

Mechanical Work Order edits (added constraints, corrected refs, gate tweaks, a
reassigned worker opening) need no user gate — they go straight in. A finding that changes a remaining phase's
*intent, scope, or ordering* is a significant finding: route it through
`<SignificantFindings/>` below, and once resolved, write the outcome into the
affected Work Order, not a prose review note.
</MaintainWorkOrders>

<MinorFindings>
Edit each minor finding straight into the plan — inline amendment to the affected remaining phase or a short note under that phase. No user gate. For a direct-ready plan, "inline amendment" means editing the affected phase's Work Order per `<MaintainWorkOrders/>`.
</MinorFindings>

<SignificantFindings>
**`<DecisionEconomy/>` binds this command**, by the same import `/unit:direct`
uses. Read it before deciding anything reaches the user:

@~/.claude/docs/decision_criteria.md

**Forbidden tool: `AskUserQuestion`.** Surveys collapse the decision to a one-line label and strip the concrete recommendation. If you reach for `AskUserQuestion`, stop and route through `<FilterFindingsForUserReview/>` first.

Execute `<FilterFindingsForUserReview/>` before presenting anything to the user. Subagent `Severity: significant` means "needs filtering," not automatically "ask the user."

**Auto mode:** do not execute `<PresentInlineSingle/>` or `<DispatchAdhocReview/>`. For each unresolved user decision after filtering, write a `**Pending decision:**` block containing the filled `<DecisionPresentationTemplate/>` into the Work Order of the earliest affected remaining phase — the `/unit:direct` loop stops for it at that phase's pre-dispatch check. List each deferral in the final update's `User decisions` row as `deferred to phase N: <one-line title>`. Then skip the rest of this block.

After filtering, count unresolved user decisions, not raw subagent findings:

- 0 unresolved user decisions → skip this block.
- 1 unresolved user decision → execute `<PresentInlineSingle/>`.
- 2+ unresolved user decisions → execute `<DispatchAdhocReview/>`.

There is no fixed maximum number of user decisions. If filtering leaves a large list, think harder about grouping, mechanical edits, and already-implied work before invoking `/adhoc_review`; if a decision is truly distinct, present it.
</SignificantFindings>

<FilterFindingsForUserReview>
Convert raw significant findings into real user decisions. `<UserFacingText/>`'s
four tests — is it real, does it have at least two buildable answers, is it the
user's, would the finished thing differ — decide what survives; these steps are
how they apply here:

1. Apply mechanical plan-doc findings directly.
2. Merge duplicate findings that point to the same actual decision.
3. Drop findings that only restate work already implied by the current phase.
4. Convert abstract findings into the concrete implementation problem:
   - What code, file, type, module, phase, or behavior is missing or wrong?
   - Which phase should create or change it?
   - What exact plan text should be added or replaced?
5. If a finding says an abstraction, contract, API, or boundary is incomplete, determine whether:
   - the completed phase was supposed to create it,
   - the next phase is supposed to create it,
   - or the plan is missing a task or phase that should create it.
   Present that answer directly.
6. **Resequence rather than ask.** When the plan already defines the behavior and
   only the shape of the work is wrong, split, merge, reorder, or renumber the
   phases yourself, preserve scope, API, invariants, tests, and ownership, update
   the affected Work Orders, and continue. State the change in one line. This is
   `<DecisionRouting/>`'s first rule and it is not discretionary: a phase that grew
   too large, a split between phases drawn in the wrong place, or two phases that
   should be one are
   decisions about how work is packaged, not about what gets built, and they cost
   a one-line revert. Never spend a user turn on one.
7. Make a recommendation. Do not ask the user to reason from labels.

Only decisions that change **what gets built** survive this filter: product
behavior, architecture direction, an externally observable contract, or whether a
piece of scope exists at all. **How committed work is packaged never survives it**
— phase count, phase boundaries, ordering, numbering, and which phase owns a task
are the orchestrator's to decide. If the answer to "what will the finished
deliverable do?" is the same under both options, it is not the user's decision.
</FilterFindingsForUserReview>

<DecisionPresentationTemplate>
Use this structure for inline decisions and pending decisions in Work Orders. Apply `<RequiredSubSections/>` in the body.

```markdown
**Decision N: <concrete thing to decide>**

Actual problem:
<one or two sentences about the implementation issue, naming files/types/phases>

What exists now:
- <concrete current code/doc state>

What should change:
- <recommended plan/code direction>

Recommendation:
<direct recommendation>

Approve this direction, or modify it?
```

Do not present a finding as "the architect flagged X". The user should not have to infer the actual task from review vocabulary.
</DecisionPresentationTemplate>

<RequiredSubSections>
For a proposed plan change, name the exact phase and location in the document.
When the decision needs source details, include these facts in its body:

1. **What the plan currently says** — quote the exact line(s) being changed.
2. **What just shipped** — concrete files / types / line numbers; the gap that triggered the finding.
3. **Why it matters** — what breaks, what regresses, or what test fires if left as-is.
4. **The proposed plan change** — exact replacement or insertion text.
</RequiredSubSections>

<PresentInlineSingle>
Write the decision using `<DecisionPresentationTemplate/>`. Ask once for approve / reject / redirect. Apply on approve. Drop or apply the user's redirect on rejection. If the user answers with confusion instead of a decision, execute `<ExplainOnDemand/>` and re-ask — a decision the user cannot restate is not resolved.
</PresentInlineSingle>

<UserFacingText>
**Applies to every turn this command shows the user** — inline decisions,
`/adhoc_review` items, the Step 6 final update.

**Read `~/.claude/docs/user_facing_explanation.md` and follow it.**
Explain how the parts relate so the user can assess each item.
Follow its build order, naming rules, comprehension gate, decision criteria, and choice-line format.
`/unit:direct` and `/adhoc_review` use the same guide.
</UserFacingText>

<ExplainOnDemand>
**Trigger:** the user says they do not understand, asks what something means,
asks for a reframe, or answers a decision with confusion instead of an answer.
This fires wherever it happens — an inline decision, an `/adhoc_review` item,
the Step 6 final update — and preserves whatever was pending. Explaining never
counts as approval.

**Read `~/.claude/docs/explain_on_demand.md` and follow it.** It owns the
method: rebuild from the bottom, stay technical, name real signatures read from
real source, and put a short code example under every mechanism — problem code
before fix code. `/unit:direct` shares the same file, so the two commands
cannot drift.

This is the one place terseness is wrong. Do not compress and do not re-emit the
same wording softened. Afterwards, restate the pending question and wait.
</ExplainOnDemand>

<DispatchAdhocReview>
Prepare the filtered decisions with the shared ad hoc review template and reader test in `<UserFacingText/>`.
Apply `<RequiredSubSections/>` in the body of each item.
Invoke `/adhoc_review` with those items. Apply each decision to the plan when the user makes it.
</DispatchAdhocReview>

Write `${SESSION_DIR}/phase_review_outcomes_<phase>.md` instead of appending any
review block to the plan:

```text
Phase <id>: <title>

Shipped:
- <concrete behavior, types, and modules now present>
Files:
- <path — current role>
Gotchas:
- <durable implementation constraint, if any>
Consequences:
- <state/outcome — classification, audience, surface or implementation-only reason, and owning phase/test>
Ruled out:
- <rejected proposal in one clause, if any>
Forward propagated:
- <affected todo phase and exact Work Order change, if any>
```

This is the closeout input for `/plan:shrink`; do not paste raw findings into it.
The plan retains only the resulting `As-built` block and edits already applied
to remaining Work Orders.

## Step 6: Final user update

This is the command's final step and final output. Run it only after all plan edits are complete, including any inline decision or optional `/adhoc_review` decisions that were applied back into the plan.

Produce a succinct markdown table:

```markdown
| Area | Update |
| --- | --- |
| Implemented | <one sentence naming the completed phase and concrete implementation scope> |
| Learned and applied | <one sentence naming what the retrospective/review changed in the plan automatically; use "None" if nothing was applied automatically> |
| User decisions | <one sentence summarizing inline or `/adhoc_review` decisions and their outcomes; use "None" if no user decisions were needed> |
| Recommended next step | <if a next phase exists: one sentence summarizing what that phase will build or accomplish, then one sentence with the direct recommendation; if no phases remain: just the direct recommendation> |
```

Style rules for the final update:

- `<UserFacingText/>` applies to every row. Name files, types, phases, and plan
  sections **only when** the name itself is informative; otherwise say what the
  thing does.
- Terse. One short sentence per table row.
- Do not echo the whole retrospective; summarize only what was learned and actually applied back to the document.
- Do not include passed-check filler. If every remaining phase came through clean, say that in `Learned and applied`.
- Include rejected or deferred `/adhoc_review` decisions in `User decisions` so future passes do not relitigate them.

## Rules

- Do not modify implementation code in this command except for Step 3.5's narrow source-code comment cleanup. That cleanup may only remove or rewrite process/history comments from the just-completed phase diff; behavioral code changes belong to the next phase or to a follow-up.
- Do not commit any changes.
- Do not relitigate the just-completed phase's implementation. The temporary retrospective records what was learned; the review is about what comes next.
- Raw significant findings must be filtered before user review. Only unresolved user decisions go through the user; mechanical changes and already-implied work go straight into the plan.
- User decisions never use `AskUserQuestion`. Single decision → inline decision template; two or more → `/adhoc_review`. See `<SignificantFindings/>`, `<FilterFindingsForUserReview/>`, and `<DecisionPresentationTemplate/>` in Step 5.
- In auto mode, ask only the questions that “Found work” permits.
  Record unresolved plan decisions in `**Pending decision:**` blocks for the `/unit:direct` check before dispatch.
- Before the move, keep next-item amendments separate from plan findings.
  In that case, `/unit:direct` collects them for its next interactive point. Edit the next-items file only with approval.
- Never write retrospective, finding, reviewer, pass, or approval prose into the
  plan. Review text exists only under `${SESSION_DIR}` until shrink cleanup.
- Never edit an earlier `done` phase. A finding about past work becomes an
  `As-built` fact for the current phase, a forward Work Order change, or a new
  pending decision.
- Any signal that the user does not understand triggers `<ExplainOnDemand/>` and preserves whatever was pending. Terseness is the default everywhere else; here it is the defect.

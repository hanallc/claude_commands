# Direct-ready plan format

The shared contract for a **direct-ready phased implementation plan**. Five
commands read or write this format and must not drift from it:

- `/plan:to_phased_plan` — compiles a design/plan doc into this format.
- `/unit:direct` — dispatches a phase by *assembling* its Work Order (fast path),
  not by researching the codebase.
- `/plan:phase_review` — keeps review prose temporary and folds durable learnings
  into remaining Work Orders.
- `/plan:shrink` — rewrites completed phases into their shrunk archive form,
  leaving the live zone and Delegation Context untouched.
- `/plan:to_as_built` — distills the completed plan into an as-built overview.

`/producer:to_production` also writes this format when it splits a plan into unit
plans for a production (`~/.claude/docs/production_format.md`).

The single design goal: **a compacted orchestrator can dispatch any remaining
phase by copy-and-assemble, with zero codebase research.** Everything expensive
to rediscover after a context compaction lives in the doc.

---

## Document structure

```markdown
# <Feature name>

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** <one line: what this builds>

<!-- Optional; set by the originating design doc. Preserved verbatim
     by /plan:to_phased_plan and /plan:phase_review; consumed by /plan:to_as_built.
     amend = on completion, fold the shipped changes into the named existing
     as-built docs — no new doc; create (or line absent) = distill a new as-built doc. -->
> **As-built disposition: <amend | create>** — <amend: name the target as-built docs>

<!-- Style units use /unit:style and <StandingPlanRefill/> in docs/direct/style_unit.md.
     Git-exclude the standing plan. The ledger stores tickets, checkpoints and pinned rule texts.
     It omits the plan head (Delegation Context) and hand-written phases.
     Keep a copy of both with the production. -->
> **Standing:** style_plan.py

<!-- Optional; the hanadocs issues whose work this plan builds (/showrunner:proposal).
     Preserved verbatim by every command that edits this doc. /unit:direct marks each
     active at run start; its end-of-run as-built pass closes each. -->
> **Issues:** <issue path>[, <issue path>]

## Delegation Context
<!-- Shared across all phases. /unit:direct prepends this to every dispatch. -->

- **Project:** <crate / workspace member name — one-line purpose>
- **Project started:** <ISO-8601 timestamp — written once by the
  `progress_history.py start-run` recorder; if absent, the recorder derives it
  from the oldest Git commit touching this plan and persists it>
- **Stack:** <language + key frameworks/versions the work touches>
- **Layout:** <only the dirs/files phases touch, as a short map. Paths are
  repository-relative; the plan never names its worktree or branch, which
  /unit:direct reads from git at dispatch>
- **Key files:** <path — role> for each file a phase reads or modifies
- **Test lanes:** <for each crate a phase touches, its `tests/` directory or
  `none` — what a Work Order's **Workers** opens the `test` worker against>
- **Build:** <for Rust always `bash ~/.claude/scripts/direct/verify.sh check [<pkg>]`;
  otherwise the project's exact build command>
- **Test:** <for Rust always `bash ~/.claude/scripts/direct/verify.sh test [<pkg>]`;
  otherwise the project's exact test command>
- **Lint:** <for Rust always `bash ~/.claude/scripts/direct/verify.sh lint [<pkg>]`;
  never raw cargo commands. <PhaseChecks/> defines scope and the phase's
  style review under <ReviewPromptContract/>>
- **Invariants:** <project-wide rules every phase must preserve; omit if none>

## Phases

The reader accepts an optional uppercase letter followed by an integer or a decimal.
An optional suffix has one or two lowercase letters. An integer can also have digits
after that suffix. Examples include `14.5`, `D0a`, and `5p2`.

The reader uses the status in the heading first. Otherwise, it uses the first
`**Status:**` line outside a closed column-zero fence in that phase. A heading at the
same or a higher level ends the search. This includes headings underlined with `---`
or `===`. The reader ignores case and recognizes the first word, `in progress`, or
`not started`.
`PHASE_STATUS_DONE` in `scripts/direct/plan_history.py` lists the recognized values.
An unknown status keeps the phase pending and produces a diagnostic.
With no status, a dash heading is complete and a colon heading is pending.
The owner move reads every phase with no status as open.

<!-- PHASE NUMBERING — binds every command that edits this doc.
     N is a bare integer, numbered from 1, contiguous, in execution order.
     Never a letter suffix (`4a`, `2b1a`) — those stop sorting and make ranges
     unreadable. Any spine edit (insert, split, merge, reorder, delete)
     resequences from the edit point to the end AND updates every cross-reference:
     substitute highest-first so `Phase 8` does not corrupt `Phase 12`, and
     re-check that each `Phases X–Y` range still spans the same set.
     Insert after the last `done` phase where possible — a done phase's number
     is baked into its checkpoint commit message and cannot be rewritten; if one
     must be renumbered, add an old→new mapping note to the doc.
     Full procedure: /plan:to_phased_plan → <PhaseNumbering/>. -->

### Phase N — <title>  · status: todo
<!-- Write todo for a new phase. The checkpoint changes it to done in loop and verbose modes.
     /unit:direct shrinks the phase to As-built after the code commit.
     See <PhaseEnd/> in ~/.claude/docs/direct/phase_end.md. Keep review prose out of this document. -->

#### Work Order
<!-- The dispatch prompt. Self-contained against Delegation Context + named files.
     A fresh worker session reads ONLY the files named here — no exploration. -->

**Goal:** <one line — the observable outcome of this phase>

**Spec:**
<the implementation detail, verbatim from the design where one exists: types,
signatures, APIs, patterns, edge cases. Name files with line refs where known.
Text that moves or resizes gets its minimum readable size and where it goes.
This is the meat — do not paraphrase a resolved design down to a summary.>

**Files:**
- `<path>` — <what changes here>
- ...

**Workers:** <opening line: `1 writer + 1 tester` or `2 writers` — then the split
(by crate, module, or file group) or why nothing splits>
- `impl` — <files it owns>; hub: `<path>` (<why every writer needs it>)
- `test` — <what it writes from the Spec alone, and where under `tests/`>
<!-- A slot is an identity; the role it opens in is what its line says. A line
     without `opens as` opens in its own name. A `test` worker with no test lane
     reads `opens as impl`. Writers hold disjoint files; every hub file has
     exactly one owner. Rule 7. -->

**State:** <optional: lasting state this phase writes, or `none` — records,
marks, locks, claims, state files, file moves or deletes, or a list of steps
where one step can fail>
<!-- Accepted with or without this field. Naming lasting state arms the rerun
     review lens. `none` and an absent field do not arm it; /unit:direct always
     checks the phase diff too, so neither can suppress a detected write. -->

**Constraints from prior phases:** <concrete facts a worker would otherwise
re-derive — what earlier phases built, decisions that bind this phase. Empty for
Phase 1. Maintained by /plan:phase_review.>

**Acceptance gate:** <name the build, test, and observable behavior that prove the phase complete.
Use `bash ~/.claude/scripts/direct/verify.sh test [<pkg>]` with the package name and a named test.
Use only `verify.sh` lines. Add example or integration test lines only when the phase's Files include them.
Do not add workspace commands.>

### Phase N (transient closeout form) — exists only between review and shrink:

### Phase N — <title>  · status: done

#### Work Order
<the dispatched work order; /plan:shrink replaces this span after the code commit>

Retrospective and review outcomes live only under the unit session directory.
`/plan:phase_review` first propagates durable decisions into remaining Work
Orders; `/plan:shrink --closeout` then writes the archive form:

### Phase N — <title>  · status: done   ← heading byte-for-byte, including any existing commit annotation

#### As-built
<what the phase shipped, present tense: types, signatures, modules, behavior —
the Work Order's Spec corrected by temporary closeout facts>

**Files:** `<path>` — <what it holds now>
**Binds later work:** <facts remaining phases still depend on, named by fact and
by consumer *title* — never by forward phase number, which resequencing moves and
a frozen `done` phase cannot follow; omit if none>
**Gotchas:** <durable traps; omit if none>
**Ruled out:** <rejected proposals, one clause each; omit if none>
```

---

## Sequenced plan

A sequenced plan lists results in work order. Each result represents one List item.
Use this format for a document with `### Item` headings.
For a new plan, run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py format`.
It prints `sequenced` after the owner moves to the List.
It prints `phased` before the move or when the session has no staff row.
Existing phased plans keep their format.

Keep the Status line, Delegation Context, Work Order and As-built sections from the phased format.
Use this form for each result.

```markdown
### Item 12 — <result that nate can check>
**Owner:** sleepy
**After:** item 10, item 11

#### Work Order
```

- **Number.** Write `### Item — <title>` for a new result. The save command assigns the List number.
  Keep the number when you move or edit the result.
- **Owner.** Write `**Owner:** <staff name>` to assign the work.
  You can omit the field or write `**Owner:** none`.
  The item then has no owner. The page shows "No owner".
- **After.** List the items that the result waits for. Write `**After:** none` for independent work.
  Use a title in double quotes to name another new result.
  The save command replaces a unique title with the item number when it numbers new results.
- **Order.** Put each result after the work that it needs.
- **State.** The List holds the state of each result. Omit the state from the heading.

### Save

A new result has no number until you run the save command.
Request approval only after the last save succeeds.

1. Edit the document in place.
2. Run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py save --plan <document>`.
   Once the Plan item exists, include `--item L<number>` on every save.
   Add `--run <design run>` only on the last save before approval.

The command numbers the results before it links the document to the Plan.
Without `--run`, the design stays unchanged. The current design run makes the design ready.
If the link fails, correct the cause and repeat the command. The results keep their numbers.
The command prints the revision and the results, then reports problems to the producer.
It leaves malformed lines in place. It skips the document write when no result needs a number.
If the document changes before replacement, the command reads it again and uses the reserved numbers first.
A reserved number that no result uses stays unused.
Approval creates the items for the revision that nate approved.
Use `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py show --plan <document>` to read the revision, owners and dependencies.

---

## Found work

Run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py format` in the director's session.
The owner's work source determines how to handle new work, even if the plan still uses phases.

- `phased` means the owner still uses the existing next-items file and pending add-on list.
  Follow `~/.claude/commands/unit/add_ons.md` until the owner moves.
- `sequenced` means the owner has a queue map and uses the List.
  Skip all instructions to use `NEXT_ITEMS_PATH` or `NEXT_ITEMS_PENDING`.
  Do not write a `-next.md` file or an add-on list.

### Before and after development starts

After the move, use this section for each necessary result that the approved work does not cover.
Include candidates from <ConsiderNextItems/> and proposals from the architect.
Combine proposals for the same result. Keep repairs to the current work in its existing review process.

Plan writing ends when nate first presses “Work on now” or “Add to queue” on the Plan. Development starts at that press.
A later edit of the approved plan does not start plan writing again.
For an item with no Plan, use the same press on the item. A Task has no such press, so its development has always started.
Read the state that the List page shows for the Plan, or for the item with no Plan.
The saved state of a Plan can stay New after the press. A Plan with a “Plan approved” entry in its log is in development.

| State | Time | Action |
| --- | --- | --- |
| New | Plan writing | Ask nate a question. He can put the work in the plan. See “Ask nate while you write the plan”. |
| Each other state | Development | Ask no question. File a New item. See “File a New item after development starts”. |

### Ask nate while you write the plan

1. Choose a distinct `--request` ID for each question on the item.
   Combine the phase ID and a short word without spaces, for example `p6-export`.
2. Ask the question on the Plan, or on the item with no Plan.
   Only the owner, a worker of the owner or the producer can ask on it. If you cannot, send the found work to the producer, who asks.
3. Keep the question ID that the command prints, for example `W2` on `L42`.
4. Continue to write the plan. Do not create an item, add a result or start the proposed work before nate answers.

After a stop, repeat the same command as the same asker with the same request ID and inputs.
The List returns the original question. A different request ID creates a second question.

For example, the owner finds a missing export option while it writes the plan of L42.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py found-work L42 \
  --title "Export the filtered rows" \
  --words "The table shows filtered rows. Export includes every row." \
  --done-when "The exported file contains only the visible rows." \
  --item-type Enhancement --recommend "add: The plan covers the same table." \
  --request p6-export
```

Use `Bug`, `Enhancement`, `Feature`, `Investigation` or `Task` for `--item-type`.
Give `--recommend` one answer code followed by a colon and a reason.
The question leaves the item in its current state. Nate's answer determines the action.

| Answer | Code | Result |
| --- | --- | --- |
| Add it to this item | `add` | Put the work in the plan, or do it on the item with no Plan. |
| Deny it | `deny` | The question closes. The work stays unchanged. |
| New item, work on now | `start` | The List creates and starts a related item. |
| New item, add to queue | `queue` | The List creates a related item and puts it last in the owner's queue. |

An answer to an older question on an item in development stays valid.
“Add it to this item” then returns a Delivered item to Working.

### File a New item after development starts

1. Look on the List for an item with the same result. If one exists, make no second item.
2. Choose the type. Work that is not minor is a Proposal.
   Found work that only improves a thing that exists is an Enhancement. A broken thing is a Bug.
3. File one item for each result. Name the item where you found the work in the words.
4. Continue the current work. Do not add the result to the current item. Do not start the New item. Nate decides on it.

```text
/new_item <proposal, enhancement or bug> <your unit name> "<what you found, on which item, and why it is necessary>"
```

### Propose removal of planned work

Ask a regular question on the item you propose to remove. Keep the planned work until nate answers.
Only the owner or the producer of an item can ask on it, and the item needs an owner.
If you cannot ask on that item, ask on your own item and name the target item in the words.
Use the same request ID rule. Use `--work continues` when work can continue or `--work waits` when it must wait.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py question L53 \
  --words "L42 now covers export. Should we remove the separate export task?" \
  --work continues --request p6-remove-export
```

### Record a late showrunner answer

If a showrunner answers an old add-on after the move, find its entry in the mapping file for that move.
A late answer creates no item and starts no work.

1. Record the answer in the mapping file. If the entry has a question, include the question ID.
2. If you own the item that holds the question or the work, and it is not Delivered or Closed, also record the answer in its log.

Only nate's answer decides a question. The log entry leaves the question unchanged.

Use `update` to write the log entry. For example, the showrunner recommended the next run for W2 on L42.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py update --id L42 \
  --latest-status "The showrunner recommended the next run for W2 after the move."
```

---

## Forward-propagation <!-- shared rule; cited by /plan:phase_review and /plan:to_phased_plan -->

**Propagate-Forward.** Whenever a phase is added, edited, or completed, the
concrete facts it produces — new types/signatures, file paths, decisions that now
bind — must be pushed into the **Constraints from prior phases** of every later
phase that would otherwise re-derive them. This is the single mechanism that lets
the next `/unit:direct` assemble its prompt with zero codebase research. After
propagation, each remaining Work Order must still be implementable from its named
**Files** + **Delegation Context** alone; if a change widened scope, update
**Files** and **Spec** to match.

---

## Pending decisions <!-- written by /plan:phase_review (auto mode) and /unit:direct; consumed by /unit:direct -->

A user decision deferred by the `/unit:direct` loop lives inside the affected
phase's Work Order as:

```markdown
**Pending decision: <concrete thing to decide>**

Actual problem:
<one or two sentences naming files/types/phases>

What exists now:
- <concrete current code/doc state>

What should change:
- <recommended direction>

Recommendation:
<direct recommendation>
```

Rules:

- `/unit:direct` must NOT dispatch a phase whose Work Order carries an
  unresolved `**Pending decision:**` block — its pre-dispatch check presents the
  block(s) to the user first.
- Resolving a decision means editing the outcome into the Work Order's
  **Spec** / **Files** / **Acceptance gate** and deleting the block — never
  annotating the block in place.
- A pending decision on phase M never blocks dispatch of an earlier, unaffected
  phase.

---

## Rules

1. **Delegation Context is written once.** `Project started` is the one field
   the progress recorder may add later: once present it is authoritative and
   must not be recomputed from Git or selected by the agent. Per-phase Work
   Orders reference the context
   ("build/test/paths: see Delegation Context") rather than repeating it. The
   dispatch step concatenates the two.
2. **A Work Order is self-contained against named files.** A fresh worker agent
   with no conversation history must be able to implement it by reading only the files
   the Work Order names plus the Delegation Context. If it would have to *search*
   for something, that something belongs in the Work Order or Delegation Context.
3. **Spec stays verbatim.** When the plan derives from a resolved design, copy the
   design's concrete types/signatures/constraints into the Work Order. Do not
   compress a settled decision into a one-liner — the worker needs the detail.
4. **Live zone vs archive zone.** Remaining (`todo`) phases are dispatch-ready
   Work Orders. Every completed (`done`) phase is reduced to the `As-built`
   archive form by its own shrink commit, after its code commit
   (`~/.claude/docs/direct/phase_end.md` → <PhaseEnd/>). Retrospective, finding, reviewer,
   and approval prose never persists in the plan. `/plan:shrink --closeout`
   changes only the current phase; earlier `As-built` blocks and remaining Work
   Orders are byte-stable during shrink.
5. **No design narrative in the plan.** Justification essays, alternatives
   considered, and resolved-decision debates do not belong in a direct-ready
   plan. `/plan:to_phased_plan` strips them; anything a phase depends on becomes a Work Order
   **Spec** line or a Delegation Context **Invariant**. The full rationale lives
   in the eventual as-built doc, not the implementation plan.
6. **Every constraint names its source.** A boundary in **Layout**, **Files**,
   **Invariants**, or a **Spec** — "read-only", "do not touch", "out of scope for
   this plan" — is a claim about what the user or the repository requires, so the
   plan states which. A scope note the author chose ("this phase does not change
   X; phase N does") says so in those words. Never write a crate, module, or
   dependency off as unchangeable because the plan happens to be aimed elsewhere:
   a defect gets fixed where it lives, and an authored boundary that hides that is
   how a workaround gets built on purpose. See `~/.claude/docs/decision_criteria.md`
   → "Where a fix goes".
7. **Workers decides the opening.** Every `todo` Work Order carries **Workers**;
   `/unit:direct` opens its two workers from it and partitions files by it
   instead of deciding at launch. `impl` always opens as `impl`. `test` opens
   as `test` wherever the phase has a **test lane** — a `tests/` directory in a
   touched crate (Delegation Context → **Test lanes**) and a Spec concrete
   enough to test before the implementation exists; with none, `test` opens as
   a writer, its line says `opens as impl`, and the opening is `2 writers`.
   Writers hold disjoint file sets. Each hub file — `lib.rs` / `mod.rs`
   re-exports, `Cargo.toml`, plugin registration, a shared types file — sits
   on exactly one writer's line as `hub:`; the other writer messages that owner
   for the line it needs. A tester's line names what the Spec alone lets it
   write; a Spec too thin for that is a reason to open the worker as a writer.
   When nothing splits, the opening line says so and `impl` takes every file.
   A repair runs one worker whatever Workers says. An older three-worker field maps
   down per `/unit:direct` → `<PhaseTeam/>`.


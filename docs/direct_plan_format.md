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

A sequenced plan is a list of results. Each result is one List item, in the order of the work.
`plan_tool.py format` prints the format for your new plans: `phased` or `sequenced`.
A document that has `### Item` headings is a sequenced plan. A phased plan keeps the format above.

The Status line, the Delegation Context, the Work Order and the As-built form are the same as above.
Each result has this form:

```markdown
### Item 12 — <the result, as nate can check it>
**After:** item 10, item 11

#### Work Order
```

- **Number.** The number is the List number of the result. The plan tool gives it. Never type a number for a new result.
  Write `### Item — <title>` for a new result. The number stays when the result moves or its words change.
- **After.** `**After:**` names the items that this result waits for, or says `none`.
  Name another new result by its title in double quotes. The save puts the number there.
- **State.** The document holds no state. The List holds the state of each item.
- **Order.** Put a result after each result that it waits for.
- **New work.** A result that the approved plan does not hold is found work. See "Found work" below.

### Save

Only `plan_tool.py` writes the document. Never edit the document itself.

1. Print the revision: `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py show --plan <document>`.
2. Copy the document to your scratch folder and edit the copy.
3. Save the copy with the revision of step 1:
   `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py save --plan <document> --from <copy> --revision <revision>`.
   Use `--revision none` for a new document.

The save prints the new revision and the number of each result.
A refused save changes nothing. When the document changed after step 1, start again at step 1.
The save makes no List item. The approval of nate makes the items of the revision that nate approved.

### Found work

Found work is work that the plan needs and does not hold. It is a question for nate on the item that you work on:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py found-work L<n> \
  --title "<result>" --words "<what and why>" --done-when "<done check>" \
  --item-type <Bug|Enhancement|Feature|Investigation|Task> \
  --recommend "<add|deny|start|queue>: <reason>" --request <id>
```

Use the same `--request` when you run the command again, so nate gets one question.
Do not make the item, and do not add a result for it before the answer. The answer arrives as a message. Continue your work.
Ask a usual question on the item when you propose to remove planned work.
A sequenced plan has no `-next.md` file and no list of pending add-ons.
A style team keeps its style list.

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


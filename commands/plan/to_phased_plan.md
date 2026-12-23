---
description: Create a plan with dispatchable phases.
---

# Phase Plan

**Purpose:** Turn a plan/design doc into a **direct-ready implementation plan**
(format: `~/.claude/docs/direct_plan_format.md`). After this runs, a compacted
orchestrator can hand any phase to `/unit:direct` by copy-and-assemble — the
expensive codebase research is paid **once**, here, and baked into the doc.

**Usage:** `/plan:to_phased_plan [plan-doc-path] [--out <path>]`

**Argument:** the plan doc path. If omitted, infer the single plan doc in
conversation; if none, ask for the path rather than picking one.

**`--out <path>`** (optional) writes the compiled plan to `<path>` and leaves the
source doc untouched. Use it when the plan should live with the code it describes
— typically inside a worktree — while the design doc stays in a separate docs
repo. Without it, this command rewrites the doc **in place**, which is the normal
case. It does not write code.

This command is **idempotent**. Run it on a fresh design (compile mode) or on an
already-compiled, in-progress plan to bring a hand-inserted or edited phase up to
Work Order standard (reconcile mode). `<Locate/>` picks the mode; every later step
branches on it.

**Sequenced plan.** For a new plan, run `~/.claude/scripts/lib/py ~/.claude/scripts/direct/plan_tool.py format`.
If it prints `sequenced` or the document has `### Item` headings, follow “Sequenced plan” in `~/.claude/docs/direct_plan_format.md`.

- Write one result for each outcome that nate can check. Include supporting work in the result that needs it.
- Use the Work Order rules in <Restructure/>. Skip <PhaseNumbering/> and omit status from headings.
- Edit the document in place during <Rewrite/> and all later edits.
- Run `plan_tool.py save --plan <document>` after each edit.
  Once the Plan item exists, include `--item L<number>` on every save.
  Add `--run <design run>` only on the last save before approval.
- Validate each open result with `--phase <item number>` after the save.

---

<ExecutionSteps>
**EXECUTE IN ORDER:**

**STEP 1:** Execute <Locate/> — sets ${MODE} ∈ {compile, reconcile}
**STEP 2:** Execute <GatherContext/>
**STEP 3:** Execute <Restructure/>
**STEP 4:** Execute <Rewrite/>
**STEP 5:** Execute <ValidateWorkOrders/>
**STEP 6:** Execute <Report/>

<PhaseNumbering/> is an invariant, not a step: it binds STEP 3 and STEP 4 in both modes.
</ExecutionSteps>

---

<PhaseNumbering>
**Phases are integers. Always.** Every phase is `### Phase <N> — <title>` where
`N` is a bare integer, numbered from 1, contiguous, in execution order. Never
`4a`, `0c`, `2b1a`. This holds in compile mode, in reconcile mode, and after
every spine edit.
The phase reader also accepts `### Phase <N>: <title>`; write the em-dash form.

The reader accepts existing phase IDs such as `5p2`. See the reader rules in
`docs/direct_plan_format.md` for supported phase IDs and status values.

Letter suffixes look free at insert time and are not. They encode insertion
*history* into the identifier, so the sequence stops sorting, ranges stop being
readable (does `Phases 4a–4c` include `4b2`?), and after a few edits the doc
carries phases like `2b1a` and `4f3` that only their author can order. Renumbering
later is a doc-wide sweep of hundreds of cross-references — pay the cheap
resequence at edit time instead.

**Every spine edit resequences.** Inserting, splitting, merging, reordering, or
deleting a phase renumbers from the edit point to the end so the run stays
contiguous:

- Insert one phase after `7` → old `8..N` become `9..N+1`.
- Split `7` into three → the parts are `7`, `8`, `9`; old `8..N` become `10..N+2`.
- Merge `7` and `8` → merged phase is `7`; old `9..N` become `8..N-1`.

**Renumbering is only half the edit — then fix every reference.** Sweep the whole
doc for references to phases that moved: **Constraints from prior phases** lines,
Retrospectives, acceptance gates, ranges, and prose. Two rules make this reliable:

- **Substitute highest-first**, from the end of the doc backwards. Rewriting
  `Phase 8` before `Phase 12` turns `Phase 12` into `Phase 92`.
- **Re-check every range.** Endpoints that both shift may no longer span the same
  set. Verify each `Phases X–Y` still covers exactly what it covered; if it does
  not, rewrite it as an explicit list.

**Insert after the last `done` phase whenever possible.** A `done` phase's number
is baked into its checkpoint commit message, which cannot be rewritten. Renumbering
a `done` phase silently severs the doc from `git log`. If an edit genuinely must
renumber one, add an old→new mapping note to the doc so history stays traceable,
and say so in `<Report/>`.

**Every todo phase states its dependencies** on the line after its heading:
`**Depends on:** Phase 2, Phase 4` (the plan phases that must be done before it
starts), or `**Depends on:** none`. Use phase ids only.
Update these references when you renumber phases.
</PhaseNumbering>

---

<Locate>
Resolve the plan doc path (argument → conversation inference → ask). Read it.

**Resolve the destination separately from the source.** `${DEST}` is the `--out`
path when that flag is given, otherwise the source doc itself. Every write in
`<Rewrite/>` targets `${DEST}`; when the two differ the source doc is read-only
for this run and nothing writes to it. Create `${DEST}`'s parent directories as
needed. Mode detection below inspects `${DEST}` when it already exists, since
that is the doc that carries prior phases.

When the two differ, `<Report/>` states both paths and says the source doc was
not modified — otherwise the two silently drift while looking in sync. Reducing
the source doc to a pointer is a **separate, later** action the user takes once
the compiled plan is good; never do it as part of this run.

Read `~/.claude/docs/direct_plan_format.md` — it is the target format and the
contract `/unit:direct`, `/plan:phase_review`, and `/plan:to_as_built` all depend on.

Resolve `${PLAN_REPOSITORY_ROOT}` from `${DEST}`'s containing Git repository.
When `${DEST}` is not in Git, use its parent directory.

**Detect the mode.** The doc is already direct-ready if it has both a
`## Delegation Context` section and the `Status: IMPLEMENTATION PLAN — phased,
direct-ready` line.

- Not direct-ready → **${MODE} = compile** (the original full compile).
  State: `Compiling <relative/path> into a direct-ready plan.`
- Already direct-ready → **${MODE} = reconcile**. The plan is in flight; the job
  is to bring uncompiled/edited phases up to standard without disturbing the rest.
  State: `Reconciling <relative/path> — already direct-ready; compiling uncompiled phases only.`

In **reconcile** mode, also identify the **target phases**: every `todo` phase
whose body is *not* a well-formed `#### Work Order` (rough narrative, a stub, a
a phase inserted by hand), plus any phase `$ARGUMENTS` names explicitly.
A hand-inserted phase carrying a letter suffix is itself a target: renumber it
and resequence the doc per `<PhaseNumbering/>`.
`done` phases and `todo` phases that already carry a complete Work Order are **not**
targets — they are preserved byte-for-byte. List the target phases in one line.
</Locate>

---

<GatherContext>
**Reconcile mode:** the `## Delegation Context` block already exists — do **not**
regenerate it and do **not** run the full sweep below. Reuse it as-is. Only if a
target phase names files absent from its **Key files** list, dispatch a *narrow*
Explore for just those files (return `path — role` rows to append), leaving the
rest of the block untouched. Then skip to `<Restructure/>`.

**Compile mode** (the rest of this step):

**Goal:** produce the **Delegation Context** block without spending orchestrator
tokens on exploration.

Assign one read-only worker through `/showrunner:worker` when enrolled.
Keep its order and reply in the existing run directory. Before enrollment, use one built-in helper.
Ask for the codebase facts each phase needs. Include:

- The absolute plan-doc path (the subagent reads it to learn which files/areas
  the phases touch).
- Do not return `Project started`; `/unit:direct`'s progress recorder derives
  that runtime provenance from Git and memorializes it on the first delegation
  run.
- A directive to determine and return, terse:
  1. **Project** — the crate / workspace-member name and one-line purpose.
  2. **Stack** — language + key frameworks/versions the work touches.
  3. **Layout** — a short map of only the dirs/files the phases touch.
  4. **Key files** — `path — role` for each file a phase reads or modifies, with
     line refs where the plan already cites them.
  5. **Build / Test / Lint** — use these forms for Rust.
     Fill in the package name for a package check. Omit it for a workspace check.
     Write exact commands for workers. Never use raw Cargo commands.
     Cargo's default target selection compiles a package's examples even with `-p <pkg>`.
     Build = `bash ~/.claude/scripts/direct/verify.sh check [<pkg>]`;
     Test = `bash ~/.claude/scripts/direct/verify.sh test [<pkg>]`;
     Lint = `bash ~/.claude/scripts/direct/verify.sh lint [<pkg>]`.
     <PhaseChecks/> defines the lint scope and the phase's style review under
     <ReviewPromptContract/>. For
     non-Rust projects, record the exact commands the project uses (read
     `package.json`/`justfile`/CI config; do not invent).
  6. **Invariants** — project-wide rules every phase must preserve (from the plan
     and from obvious code constraints).
  7. **Test lanes** — for each crate a phase touches, its `tests/` directory
     path or `none`. **Workers** (`<Restructure/>` step 2) is drafted from this
     line without opening the tree again.
- Output format: the `## Delegation Context` bullet block from the format doc,
  omitting `Project started` until `/unit:direct`'s progress recorder resolves
  it. No prose, no findings list.

Use the read-only reply as ${DELEGATION_CONTEXT}.
When enrolled, send the plan edits to the unit that owns the plan.
</GatherContext>

---

<Restructure>
**Goal:** decide the phase set and what each Work Order contains. This is
orchestrator work (you hold the design intent) — but it is reading + structuring,
not codebase searching.

0. **Check for a `## Worktree Placement` section** (hand-written, or carried
   over from an older design doc).
   Optional — if absent, proceed normally and skip this item entirely. If
   present, read its `**Base:**`, `**Scope now:**`, and
   `**Scope deferred:**` fields, and let them shape the phase set:

   - **Phase the whole design, not just the unblocked part.** Deferred work still
     gets phases — it is real work with real content, and dropping it makes the
     plan look finished when it is not.
   - Order phases after their dependencies.
   - Record start-order waits as owed actions in the showrunner's notes.
   - Use `cargo-berth sequence` for merge order.
   - **`**Scope now:**` sets the working repo** for the early phases. When the
     placement names a worktree, the Delegation Context's paths and `verify.sh`
     package names refer to *that* checkout, not the primary — getting this wrong
     sends every worker to the wrong tree. Write those paths relative to the
     repository, never the worktree's absolute path or its branch: /unit:direct
     reads both from git at dispatch, so a renamed worktree needs no plan edit.
   - **Open questions in the placement become phases or blockers**, never silent
     assumptions. A gate that reads "decide publish vs git-rev pin" is a decision
     the plan must surface, not resolve on its own.
   - **A placement block does not imply a destination.** Where the plan is
     *written* comes from `--out` alone (see `<Locate/>`); a worktree may exist to
     initialize something or to carry a big feature, and neither shape says where
     its plan belongs. Do not infer a path from the worktree.

1. **Identify existing phases.** If the doc already has phases, use them as the
   spine. If it is an unphased design, decompose it into **separable, substantive
   commits** — each independently buildable and reviewable, ordered so each
   leaves the tree green. Prefer the smallest set of phases that are each a real
   chunk of work; do not over-split.

   **Right-size each phase — split signals.** A phase must be **worker-sized**:
   two concurrent workers on disjoint file sets, with no prior context, get the
   tree green in a single pass — one writer where the files cannot split, two
   where they can. Whether the spine is inherited or freshly decomposed,
   test every phase against these signals **before** drafting its Work Order.
   If any fires, split the phase into worker-sized units — the usual split is
   **types → systems/wiring**, or one subsystem per file group. Tests are never
   the split: the `test` worker writes them inside the phase, against the Spec,
   while the writers build.

   - **Gate breadth:** the Acceptance gate would enumerate more than ~8–10
     distinct checks / test requirements. A long gate is the compile-time tell
     that one phase number is wearing several units of work.
   - **New subsystem:** the phase stands up a *new* multi-file subsystem — a new
     module plus its own cross-cutting surface (new schema/config, a new
     API/protocol boundary, a generated/compiled artifact such as a shader or
     migration, a new render/IPC/service path) — rather than extending an existing
     one. Standing it up and wiring its callers are separate units when the
     callers cannot compile until it lands.
   - **File span:** the Spec expects a single new or edited file to grow by many
     hundreds of lines. Creating several files is not this signal: independent
     new files go to different workers (step 2, **Workers**), and split a phase only
     when one cannot compile until another lands.
   - **Serial kinds:** the phase bundles work whose second half cannot start
     until the first compiles — data types, then the systems that consume them
     — and each half is a real chunk. Bundling tests with the code they prove
     is not this signal: the `test` worker writes them concurrently from the Spec.
   - **Compound goal:** the Goal joins two outcomes with "and" that need not ship
     together.

   **Counter-signal — do NOT split** when the pieces are not independently
   buildable (one won't compile or pass without the other) or a split would leave
   an intermediate phase red. Cohesion beats count: never break one atomic change
   just to lower a number, and never merge unrelated work just to raise one.

   **Divisibility check.** A phase whose Files cannot partition into two or more
   owner sets **and** that has no test lane (Delegation Context → **Test lanes**)
   idles one of two workers. Merge an independent-by-file sibling phase into it,
   or let its **Workers** opening line say a single writer holds it and why.

2. **For each phase, draft a Work Order** per the format doc:
   - **Goal** — one line, the observable outcome.
   - **Spec** — the implementation detail. Where the source doc has a resolved
     design (concrete types, signatures, constraints), copy it **verbatim** into
     the Spec. Do NOT compress a settled decision to a summary — the worker
     needs the detail to implement without searching.
   - **Files** — the files to create/modify, with line refs the doc already cites.
   - **Workers** — the opening. One line `1 writer + 1 tester` or `2 writers` and
     where the work splits (by crate, module, or file group — or why it does
     not), then one line per slot. `impl` always opens as `impl`. `test` opens
     as `test` when the phase has a test lane — a `tests/` directory in a
     touched crate (**Test lanes**) and a Spec concrete enough to test before
     the code exists — and otherwise reads `opens as impl`. Writers hold
     disjoint files; every hub file (`lib.rs`/`mod.rs` re-exports,
     `Cargo.toml`, plugin registration, a shared types file) sits on exactly
     one writer's line as `hub:`; a tester's line names what the Spec alone
     lets it write. Always present: when nothing splits, say so and give
     `impl` everything. Format and rule 7 are the format doc's.
   - **Constraints from prior phases** — facts later phases need from earlier ones
     (what got built, decisions that bind). Empty for Phase 1.
   - **Acceptance gate** — name the build, test, and behavior that prove the phase complete.
     Use the Delegation Context's `verify.sh` lines.
     Add `verify.sh example [<pkg>] --name <name>` only when the phase's Files include that example.
     Add `verify.sh test [<pkg>] --test <int_test>` only when the phase owns that integration test.
     Name the package in these phase commands. Do not add workspace or example build commands.
   - **UX rules** — only for a phase that changes what users see, in the app
     or in any example, in a project
     with a UX guide (Hana: `~/rust/hanadocs/ux`). Add a `**UX checks:**` line
     to the Acceptance gate with the one-line tests of the rules the change
     touches, from
     `zsh ~/.claude/scripts/ux_style/load-ux-style.sh --checklist --tags <tags>`.
     Never paste the whole guide; workers carry only these lines.

3. **Fold design history into the phases, then drop the narrative.** Justification
   essays ("why this exists", "what's wrong with the old model"), alternatives,
   and resolved-decision debates (e.g. `D1–D6`) do NOT survive as prose. Each
   fact a later phase depends on becomes either a Work Order **Spec** line in
   the phase it constrains or a Delegation Context **Invariant**. Nothing useful is lost; the
   debate format is.

4. **Preserve completed phases.** If a phase is already `done`, keep its status,
   commit ref, Work Order, and any existing Retrospective as the archive zone. Do
   not rewrite shipped history. Only compile the remaining `todo` phases into
   Work Orders.

**Reconcile mode** narrows steps 1–3 to the **target phases** from `<Locate/>`:

- Do **not** re-decompose the plan or touch the phase spine — the insert/edit
  already set it — **except** to apply the **Right-size** check (step 1) to the
  remaining `todo` phases. Run that check now: any `todo` phase that trips a split
  signal is split into worker-sized phases, preserving order and leaving every
  `done` phase untouched. Splitting is a spine edit: resequence per
  `<PhaseNumbering/>` — splitting `4` into three makes them `4`, `5`, `6` and
  pushes the old `5..N` down to `7..N+2`, with every reference updated. This is
  the one spine edit reconcile may make, and only on un-started `todo` phases.
  The newly created phases join the target set.
- Compile **only** the target phases into Work Orders (steps 2–3 above, applied to
  each target). Already-complete `todo` Work Orders and all `done` phases are left
  byte-for-byte unchanged — no churn, no drift. A `todo` Work Order without
  **Workers** is not already-complete: add that field from its Files and **Test
  lanes**, and leave every other byte alone.
- **Forward-propagate.** For each freshly compiled target phase, apply the
  **Propagate-Forward** rule from the format doc (`~/.claude/docs/direct_plan_format.md`
  → "Forward-propagation"): push the facts it produces into the **Constraints from
  prior phases** of every *later* phase that depends on them. A phase inserted
  after done-`4` becomes the new `5` and pushes the old `5..N` down one; those
  phases may now depend on what it builds — this step is what keeps them
  dispatch-ready. This is the only edit reconcile mode makes to a
  non-target phase, and it touches only the **Constraints from prior phases** field.
</Restructure>

---

<Rewrite>
**Reconcile mode:** make **surgical Edits only** — never a full-doc rewrite. Edit
each target phase's body into a `#### Work Order`, append any new **Key files** rows
to the existing Delegation Context, and edit the **Constraints from prior phases**
of the later phases the propagation step touched. Leave every other byte (title,
status line, done phases, untouched todo phases, links) exactly as found. Then go to
`<Report/>`.

**Compile mode:** rewrite the doc **in place** to the format-doc structure:

1. Title + a one-line `> **Status: IMPLEMENTATION PLAN — phased, direct-ready.**`
1b. Directly under it, the source doc's `As-built disposition:` line, carried
   across verbatim when it has one. `/plan:to_as_built` reads it there at the end
   of the run, so it survives this rewrite rather than going out with the
   stripped narrative. A source doc without one leaves the line absent, which
   that command reads as `create`. Carry its `Issues:` line across the same
   way (`~/.claude/docs/direct_plan_format.md`).
2. `## Delegation Context` = ${DELEGATION_CONTEXT}.
3. `## Phases` — each phase with its `#### Work Order`. Completed phases keep their
   archive form (status `done`, Work Order, Retrospective) below or after the live
   `todo` phases.
4. Remove the stripped narrative sections entirely.

Use Edit/Write. Preserve any relative links the doc relies on (e.g. `as-built/…`).
Do not change code. Do not commit.
</Rewrite>

---

<ValidateWorkOrders>
The shared module is the only Work Order structure/parser contract. After
`<Rewrite/>`, run its complete structural validation separately for every
remaining `todo` phase. Do not validate archived `done` Work Orders; their
byte-preserved historical format is outside the live Work Order contract:

```sh
env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.berth.work_order \
  --repository-root "${PLAN_REPOSITORY_ROOT}" validate --document "${DEST}" \
  --phase <todo-phase>
```

The final validation covers the complete Work Order: non-empty Goal, Spec, and
Files, lexical repository-relative paths, and a non-empty Workers wherever the
field is present. Any edit in this command that
changes Files or adds an implementation path must revalidate the whole Work
Order before this command returns. Do not copy the parser into this command.
</ValidateWorkOrders>

---

<Report>
**Compile mode** — produce a succinct markdown table:

```markdown
| Area | Result |
| --- | --- |
| Compiled | <plan path → direct-ready; N phases> |
| Live phases | <count of todo phases, with titles> |
| Workers | <per todo phase: `N: <opening line>`> |
| Archived | <count of done phases preserved, or None> |
| Stripped | <what design narrative was removed and folded where> |
| Next | `/unit:direct <plan path> phase <first todo N>` |
```

**Reconcile mode** — report what changed vs what was left alone:

```markdown
| Area | Result |
| --- | --- |
| Mode | Reconcile (already direct-ready) |
| Compiled (new) | <target phases brought up to Work Order, with titles> |
| Workers | <per compiled phase or phase with reassigned workers: `N: <opening line>`> |
| Propagated | <later phases whose Constraints from prior phases were updated, or None> |
| Preserved | <count of done + already-compiled todo phases left untouched> |
| Next | `/unit:direct <plan path> phase <first todo N>` |
```

Then stop. Do not start implementing a phase.
</Report>

---

## Rules

- This command edits the plan doc only — never implementation code, never commits.
- Phase identifiers are bare integers, contiguous, in execution order — never letter
  suffixes. Any spine edit resequences the doc and updates every cross-reference.
  See `<PhaseNumbering/>`; it binds both modes.
- Offload codebase research to the subagent (`<GatherContext/>`); the orchestrator
  must not explore the repo itself — that is the token cost this whole design
  exists to remove.
- Every remaining Work Order must satisfy the format doc's self-containment rule:
  a fresh codex implements it from the named files + Delegation Context, no search.
  It also carries **Workers** (format doc rule 7), so the opening is decided here
  and never at launch.
- Never delete completed-phase history. Strip design *narrative*, not shipped facts.
- Every phase must be **worker-sized** (Restructure step 1): two workers on
  disjoint files build it green in one pass, one writer where nothing splits.
  Apply the split signals at compile time — an over-size phase is a
  decomposition miss, not the worker's problem to absorb.
- Reconcile mode is **additive and surgical**: it compiles uncompiled/edited phases
  and propagates their facts forward (format doc → "Forward-propagation"). It never
  re-runs the full Explore sweep and never rewrites a `done` phase or an
  already-complete `todo` Work Order. It may split an over-size **un-started `todo`**
  phase into sub-phases (Restructure step 1 check) — the only spine edit it makes.

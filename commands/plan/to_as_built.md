---
description: Document shipped work as built.
---

# Plan → As-Built

**Purpose:** Once every phase of a direct-ready plan is implemented, convert the
plan into an **as-built doc**: a standalone overview of the feature as it actually
exists, written for the next implementer who has to touch this code — not a
process record. Then move it into the repo's as-built directory.

Plans stamped `As-built disposition: amend` (set by the originating design doc)
invert the emphasis: the shipped work refactored surface that
existing as-built docs already describe, so the end state is those docs updated
in place — no new doc, no fragment describing "the cleanup" as if it were a
feature.

**Usage:** `/plan:to_as_built [plan-doc-path] [--from-diff]`

**Argument:** the implemented plan doc. If omitted, infer the single plan doc in
conversation; if none, work from the diff (`--from-diff`).

**`--from-diff`:** describe the shipped work from the repository diff instead of
a plan doc. Use it when the work shipped without a phased plan — a
`/unit:direct single` ad hoc task, or any change already in the tree. The plan
doc argument is then absent and nothing is deleted at the end.

**Sequenced plan.** When the document has `### Item` headings, every phase is `done` when each item of the document
is Delivered or Closed on the List. A result with no number was never saved: stop and name it.

This command does not change code and does not commit.

---

<ExecutionSteps>
**EXECUTE IN ORDER:**

**STEP 1:** Execute <Verify/>
**STEP 2:** Execute <Distill/>
**STEP 3:** Execute <ChooseDestination/>
**STEP 4:** Execute <Relocate/>
**STEP 5:** Execute <ReconcileAsBuilt/>
**STEP 6:** Execute <Report/>
</ExecutionSteps>

---

<Verify>
**Resolve the source.** ${SOURCE} is `plan` or `diff`.

`plan` — the default. Resolve the plan path. Read it. Confirm **every phase is
`done`**. If any phase is still `todo`, stop and tell the user which phases
remain — an as-built doc describes shipped code, so it is premature. Do not
proceed.

`diff` — selected by `--from-diff`, or when no plan doc was supplied and none can
be inferred. Nothing is verified and nothing is deleted at the end, because there
is no plan. Resolve the base:

- This branch has commits ahead of trunk → the branch diff,
  `git diff <trunk>...HEAD`, plus any uncommitted work in the tree.
- It does not → the working tree alone: `git diff HEAD` plus untracked files.

State the base and the changed-file count in one line. An empty diff stops the
command — there is nothing shipped to describe.

**Read the disposition.** An `As-built disposition:` line under the Status line
sets ${DISPOSITION}: `amend` (fold changes into the existing as-built docs it
names — no new doc) or `create`. Line absent → `create` (the default flow).

In `diff` mode there is no plan to carry that line, so read it from the design
doc the work implemented when one is named or can be inferred from the branch. If
no such line exists anywhere, decide from the change surface — work that only
alters surface the existing as-built docs already describe is `amend`, work that
adds a feature they do not cover is `create` — and state the choice with its
reason.

State the mode in one line. Every later step branches on it.
</Verify>

---

<Distill>
**Amend mode:** no new doc is distilled. Instead assemble the **change surface** —
the types, signatures, renames, deletions, invariants, and behavior the work
shipped:

- ${SOURCE} `plan` — from the plan you already read, per phase, as the Work
  Orders shipped it and their Retrospectives corrected it.
- ${SOURCE} `diff` — from the diff resolved in `<Verify/>`. Read it in full, and
  read the changed files themselves wherever the diff alone does not show a
  type's or a signature's finished shape. A diff shows what moved; the file
  shows what it became.

Capture it as ${CHANGE_SURFACE} and skip to `<ChooseDestination/>`.

**Create mode** (the rest of this step):

**Goal:** an as-built overview, drafted without burning orchestrator tokens on a
codebase re-read.

Assign one read-only worker through `/showrunner:worker` when enrolled.
Keep its order and reply in the existing run directory. Before enrollment, use one built-in helper.
Give it these instructions:

- ${SOURCE} `plan` — the absolute plan-doc path, and a directive to read the plan
  **and** the key shipped files it names (the Delegation Context **Key files**
  and each Work Order's **Files**), so the overview matches what actually exists,
  not only what was planned.
- ${SOURCE} `diff` — the diff base resolved in `<Verify/>` and the list of
  changed files, and a directive to read the diff **and** those files as they now
  stand. There is no plan to state intent, so the shipped code is the only
  source; where a change's purpose is not evident from the code, say so rather
  than inventing a rationale.
- The instruction to return an **as-built overview** that **keeps**:
  - **What it is** — one-paragraph summary of the feature and the problem it solves.
  - **How it works** — the architecture and data flow as built; the concrete
    types, signatures, and the key files/modules, with their roles.
  - **Invariants** — the rules future changes must preserve (carried from the
    plan's invariants + anything the retrospectives surfaced).
  - **Calibration / gotchas** — magic numbers, budgets, edge cases, and the
    surprises recorded in the phase retrospectives that a future implementer needs.
    On a plan that `/plan:shrink` has run over, a completed phase carries a
    `#### As-built` block instead of a Work Order + Retrospective; its
    **Gotchas** and **Ruled out** lines are the same input, already distilled.
  - **Why** — the rationale behind the decisions the design rests on,
    reconstructed as "why it is this way" (the useful residue of the
    resolved-decision record), not a debate transcript.
- The instruction to **drop**: Work Order scaffolding (Goal/Spec/Files/Acceptance
  gate phrasing), phase sequencing, commit refs, Delegation Context
  build/test/style boilerplate, and process retrospective framing. The reader is
  someone modifying the feature later, not someone re-running the project.
- Output: the finished as-built markdown (title + the sections above). It reads as
  an overview of a feature, with no trace that it was once a phased plan.

Capture the draft. Review it yourself for accuracy against the plan; tighten if
needed. Do not pad — keep only content a reader needs.
</Distill>

---

<ChooseDestination>
**Amend mode:** the destination is the existing docs. Resolve the target list:
the as-built docs the disposition line names; if it names none, the sibling
`as-built/` docs whose subjects ${CHANGE_SURFACE} touches.

In `diff` mode there is no plan-doc location to take siblings from; use the
as-built directory the flavor rule below resolves for this repo.

State the target list in one line, then skip `<Relocate/>` and go to
`<ReconcileAsBuilt/>`; a plan doc, when there is one, is deleted there after the
edits are applied.

**Create mode** (the rest of this step):

Determine the repo flavor and choose the as-built directory:

- **Flavor A — workspace** (root `Cargo.toml` has `[workspace]`, members under
  `crates/*`, and docs are organized per-project as `docs/<project>/…`): the
  plan lives at `docs/<project>/<plan>.md`, so the destination is
  `docs/<project>/as-built/`.
- **Flavor B — single package** (one crate, flat `docs/`): the destination is
  `docs/as-built/`.

In practice the as-built dir is `as-built/` as a sibling of the plan doc's
location (matching how direct-ready plans already link `as-built/…`). Examine
the repo to confirm which flavor applies.

Choose the filename, then state in one line the doc to create and, in `plan`
mode, the plan it replaces.
</ChooseDestination>

---

<Relocate>
**Amend mode:** skipped — nothing is created; the plan doc is deleted at the end
of `<ReconcileAsBuilt/>`.

**Create mode:**

1. Create the as-built directory if it does not exist.
2. Write the distilled as-built doc at `<destination>/<filename>.md`.
3. Remove the original plan doc from its docs location (it has been superseded by
   the as-built). If the plan named a predecessor as-built to delete (e.g. an
   `as-built/<old>.md` the feature replaced), remove it too — but only what the
   plan explicitly marks for deletion. In `diff` mode skip this step entirely:
   there is no plan doc and nothing was marked for deletion.
4. Fix every in-repo link that pointed at the old plan path.

Do not commit.
</Relocate>

---

<ReconcileAsBuilt>
**Amend mode: this step is the primary act.** The subagent's directive changes
from "check siblings for contradictions" to "fold ${CHANGE_SURFACE} into the
target docs": for each target doc from `<ChooseDestination/>`, rewrite the
stale types/signatures/invariants/behavior to the shipped state and integrate
what the plan added — as current design, not as a changelog. A change with no
home doc gets a new section appended to the closest existing as-built; only if
genuinely nothing fits, return it in a `needs_new_doc` list (suggested path +
reason) for the orchestrator to create — the subagent never creates a file.
The subagent prompt gets the target-doc list and ${CHANGE_SURFACE} in place of
the "new as-built doc" input (there is none). The sibling/peer contradiction
scan below still runs after the targeted folds. When the subagent returns and
the edits spot-check clean against ${CHANGE_SURFACE}, delete the plan doc and
fix every in-repo link that pointed at it. In `diff` mode there is no plan doc: the edits are the
whole act, nothing is deleted, and no links need repointing.

**Both modes:**

The new feature may have invalidated docs in the same docs directory as the
source plan (and/or in the as-built directory). If this feature changed a type,
signature, invariant, behavior, or ownership model, nearby docs may now be stale.
Reconcile them so the as-built corpus and surrounding docs stay accurate.

When enrolled, send each write step to the unit that owns the documents.
Before enrollment, assign one built-in helper with edit access. Include:

- The absolute path of the **source plan** doc, when there is one. In `diff` mode
  give the diff base and the changed-file list instead.
- The absolute path of the **new** as-built doc just written.
- The **change surface**: the types, signatures, invariants, and behavior this
  feature added or altered (carry these from the plan or the diff and the
  distilled overview — do not make the subagent re-derive them from scratch).
- The as-built directory path, and the source plan directory path when there is a
  plan; in `diff` mode the docs directory that holds the as-built directory takes
  its place for the peer scan. Directive:
  - read each **sibling** as-built doc in the as-built directory and decide
    whether this feature contradicts anything it states;
  - read each **peer markdown** doc in the source plan directory (except the
    source plan doc itself) and do the same check for contradicting or stale
    statements.
- For each peer doc that survives reconciliation, classify it:
  - `contract` — it describes the current shipped design (status says
    implemented, no pending work orders); it is an as-built in fact, just not
    in location.
  - `working` — a plan, draft, or notes doc still in progress; leave it where
    it is.
  Return each `contract` doc in a `relocate` list: current path, suggested
  `as-built/<name>.md` destination, one-line reason. If a sibling as-built
  already covers the same subject, suggest a merge target instead of a move.
  Do not move any file yourself.
- For each affected doc, **apply the correction in place** — edit the stale
  types/signatures/invariants/behavior so the doc matches what now exists. Fix,
  do not flag. This is a **correct-everything pass**: an `Archived`/`Superseded`
  banner does **not** exempt a doc.
- **As-built means as-built: describe only the current design.** An as-built doc
  is not a history. Do **not** preserve retrospectives, phase-by-phase records,
  "today's model (what gets replaced)" sections, dated decision logs, or
  narration of an old design that a later design superseded. When you hit that
  material, delete it or rewrite it to the current state — do not keep it as
  "history." The **only** reason to retain something about an old approach is if
  it would help a developer working in this code today (e.g. a still-live
  migration shim they must not remove, or a gotcha that still trips people
  up); that is rare. When in doubt, cut it. If stripping the historical narrative leaves a
  doc that is wholly about a replaced/removed design, treat it as `obsolete`
  (return path + reason for the orchestrator to delete) rather than
  keeping a hollow record.
- If a doc is rendered **wholly obsolete** (its feature was replaced/removed),
  do **not** delete it. Return its path plus a one-line reason in an
  `obsolete` list for the orchestrator to delete.
- Output: a structured result — `edited` (paths + one-line summary of each fix),
  `peer_docs_scanned` (paths checked in the source plan directory),
  `obsolete` (paths + reason), and `relocate` (path + destination + reason).

After the subagent returns:
- The content edits are already applied; spot-check them against the change
  surface for accuracy.
- Decide each `obsolete`, `relocate`, and `needs_new_doc` entry yourself and act
  on it: delete the doc; move it into the as-built directory and fix in-repo
  links to its old path (including links in the new as-built doc); or create
  it. State each in one line.
</ReconcileAsBuilt>

---

<Report>
Produce a succinct markdown table:

```markdown
| Area | Result |
| --- | --- |
| Mode | <create / amend> |
| Source | <plan doc path / diff: base + changed-file count> |
| As-built | <create: new path / amend: target docs updated, one line each> |
| Removed | <old plan path; any predecessor + obsolete as-built deleted, or None> |
| Reconciled | <sibling as-built and peer source-doc edits made, one line each, or None> |
| Relocated | <peer docs moved into as-built/, or None> |
| Flavor | <A workspace / B package; create mode only> |
| Links fixed | <paths whose links were repointed, or None> |
```

Then stop.
</Report>

---

## Rules

- Verify all phases `done` before distilling — never write an as-built for an
  unfinished plan. In `diff` mode there is no plan to verify; an empty diff is
  the equivalent stop, because nothing shipped.
- A plan states intent and a diff does not. Working from a diff, describe what
  the code now is and leave rationale you cannot source from the code unstated —
  never reconstruct a "why" the shipped work does not support.
- Offload the code re-read to the subagent (`<Distill/>`); the orchestrator must
  not re-explore the repo itself.
- The as-built is for a future implementer: keep architecture, types, invariants,
  gotchas, and rationale; drop phase/Work Order/process scaffolding.
- Never ask the user. The session running this command chooses the folder and
  filename and makes every create, delete, and move, stating each in one line;
  the user asks for a redo if they disagree (user, 2026-10-06).
- Reconcile sibling as-built docs and peer docs in the source-doc directory after
  writing the new one: apply content fixes in place (fix, do not flag) and
  delete obsolete docs.
- Peer docs classified as current-state contracts move into `as-built/`.
- `amend` disposition: no new doc and no distillation — fold the plan's change
  surface into the existing as-built docs, then delete the plan. The
  orchestrator creates any `needs_new_doc` items.
- Do not change code and do not commit.

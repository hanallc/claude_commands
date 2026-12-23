# Compose the work order

Read at the point of use from `/unit:direct`. Defines `<ComposeWorkOrder/>` in
full.

**Read when:** starting a phase, before any prompt is written. Read it every
time — a work order composed from memory is the most common source of a phase
that builds the wrong thing.

If `plan_tool.py format` prints `sequenced`, follow “Found work” in `~/.claude/docs/direct_plan_format.md` even for a phased plan.
After the move, skip step 5 and the pending add-on review.

In a sequenced plan, the List selects the next item. Its number is the phase ID.
Use `--phase <number>` in step 1.
In step 3, start the item with `--item L<number>`. Omit `--plan-doc` because `--item` identifies the work.
Skip step 5.
After each edit, run `plan_tool.py save --plan <document>` as described in “Sequenced plan” in `~/.claude/docs/direct_plan_format.md`.

1. For a phased plan, validate the target Work Order before reading any of its
   fields:

   ```sh
   ~/.claude/scripts/lib/py -m scripts.berth.work_order \
     --repository-root "${WORKING_DIR}" validate --document "${PLAN_DOC}" \
     --phase <target-phase>
   ```

   The tagged output is authoritative for complete Goal/Spec/Files structure
   and lexical paths. Work Orders do not declare reservations; the edit hook
   claims exact paths on first touch.

   Then scan the target Work Order for `**Pending decision:**`.
   Verify cited code still matches the block. **Re-test the block against
   <DecisionRouting/> before presenting it** — a block is a claim that a decision
   is the user's, not proof of it, and the pass that wrote it may have been wrong
   or may have been overtaken by later phases. Resolve a packaging-only block
   yourself under <DecisionEconomy/>: edit the resolution in, delete the block,
   state the call in one line, and do not stop. If it is genuinely the user's,
   present it, apply
   <ExplainOnDemand/> when needed, edit the resolution into Spec/Files/gate, and
   remove the block before continuing. A resolution introduces behavior nothing
   else audits — `/plan:phase_review`'s `<StateAndConsequenceAudit/>` inspects
   only what a phase already shipped — so run that audit against the resolution
   here and state its destination and owner alongside it. An in-repository
   destination is the Spec/Files/gate edit already being made. For another repository, follow “Found work” after the move.
   Before the move, put the destination in `${NEXT_ITEMS_PENDING}`. Do not write directly to the next-items file.
   This stop is an interactive point. Before the move, run <ReviewPendingAddOns/> after the resolution.
   After editing a resolution into Spec, Files, or the acceptance gate, rerun
   the shared validation above before continuing. A validation failure blocks
   dispatch.
2. Parse the complete bounded-auto phrase before a standalone phase selector.
   Reject `single` plus `verbose`, auto without `verbose`, non-positive N, or an
   invalid range. Set `MODE=single` for `single` or non-phased work,
   `MODE=verbose` for a phased verbose invocation, otherwise `MODE=loop`.
   Infer absent work from the conversation.
3. Run `progress_history.py start-run --session-dir "${SESSION_DIR}"
   --working-dir "${WORKING_DIR}" [--plan-doc <path>]`. It is idempotent; stop
   if the unit director's exact identity cannot be detected. The recorder alone owns the
   project clock: for a supplied plan it validates and uses `Project started`,
   or derives and persists it from the plan's oldest Git commit or run start;
   for ad hoc work it reuses the latest plan-backed clock for the exact working
   directory and branch, or starts at this run when none exists. Never
   calculate, pass, edit, or correct a project timestamp in the agent.
   Then set `PHASE_DIR` to the output of `progress_history.py work-folder
   --session-dir "${SESSION_DIR}" --phase-id <id> --phase-title <title>`. Run it before
   the first file of the phase. Add `--plan-doc <path>` or `--item L<n>` when
   `start-phase` gets it: the folder takes its name from the item, else from the plan.
4. A direct-ready plan has `## Delegation Context` and a target
   `#### Work Order` per `~/.claude/docs/direct_plan_format.md`. `verbose`
   requires one.
5. For a phased plan before the owner moves, derive `${NEXT_ITEMS_PATH}` beside `${PLAN_DOC}`. Lowercase
   its filename stem, replace each run of non-alphanumeric characters with one
   hyphen, trim leading/trailing hyphens, and append `-next.md`. Stop if the
   normalized stem is empty. The file need not exist.

**Direct-ready fast path:** do not research the codebase. Assemble
`${PHASE_DIR}/implementation_prompt.md` under <WritePromptContract/>:

- Project Context: Delegation Context except **Style**, plus Constraints from
  prior phases. Its first line names the worktree and branch git reports at
  dispatch (`git rev-parse --show-toplevel`, `git branch --show-current`), never
  a path from the plan's text: a renamed unit's plan still names its old worktree.
- Work Specification: Goal, Spec, Files, Workers verbatim, plus command-line
  amendments. Workers is what <LaunchImplementation/> partitions and opens from;
  when a plan predates the field, the launch step decides and says so.
  Copy the optional `**State:**` field after `**Workers:**`: what lasting state
  the phase writes, or `none`. A Work Order validates with or without State.
  Neither `none` nor an absent field skips <DualReview/>'s diff check.
- Verification: translate Build/Test/Lint/Run/Smoke and Acceptance gate into
  <VerificationContract/> lines and rules. Remove any requirement to finish
  lint before starting test.
  Convert old raw Cargo/full-clippy entries to
  scoped `verify.sh`, and a folder-wide basedpyright line to one line per
  slot over its own files; the unit director retains live smoke ownership.
- Three Gods: <WritePromptContract/> item 9's section, verbatim.
- Build rules: <WritePromptContract/> item 10's section, verbatim.

Do not open code to fill a plan gap. Name the gap and let review catch its
effect. Mark the dispatch as assembled from the Work Order without research.

**Fallback:** research only enough to write the same prompt structure. Quote an
applicable plan section verbatim, or compose a complete spec from the
conversation with files, behavior, APIs, edges, and constraints. Point to files
instead of copying their contents. Do not load style. Derive verification per
<VerificationContract/>.
If State is supplied, put it after Workers and name the lasting writes or `none`.

Use `build_folders.py run --owner O --name N -- CMD...` for a build experiment.

Build the fallback prompt only from this unit's own Work Order, plan and
conversation. Never read, copy or transform another unit's prompt files in its
session folder (`/session/<name>/*` or `/tmp/claude/unit/*`): they are another session's state. When this unit's Work
Order does not say what a build needs, send the gap to the showrunner for a
production unit, or the user otherwise; do not borrow another unit's prompt.

If an initial verbose invocation contains a bounded-auto control, resolve
`AUTO_WINDOW` and run <AutoWindowBatchBriefing/> before
<CoordinatePhaseReservation/>. Otherwise
follow <AuthorizationContract/>.

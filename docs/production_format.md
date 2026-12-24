# Production format

This contract defines a **production** with units that build one deliverable in parallel.
One showrunner coordinates the units.
Commands use one folder per role under `~/.claude/commands/`.
These commands read or write this format:

- `/producer:greenlight` — judges whether phased plans should run as a
  production and proposes the units.
- `/producer:to_production` — splits the plans into unit plans and writes the
  production doc.
- `/showrunner:produce` — runs the production from the showrunner session.
- `/showrunner:units` — shows the production status.
- `/unit:direct`, `/unit:merge`, and `/unit:style` — unit commands selected by the staff row's `unit_type`.

Use Hana console, Accounts to view the accounts board.

The staff row stores each unit's type: `direct`, `merge`, or `style`.

| Type | Command | Work |
| --- | --- | --- |
| `direct` | `/unit:direct` | Phased implementation plans |
| `merge` | `/unit:merge` | Authorized merge, gate, build, and promotion orders |
| `style` | `/unit:style` | Standing tickets under `docs/direct/style_unit.md` |

An absent type reads as `direct`; invalid values make the row unreadable.
Readers discard the field on other staff kinds; the next write removes it.
`agents promote UNIT` removes the type. `agents demote SHOWRUNNER` uses `--unit-type` or defaults to `direct`.
Pending admission and demotion records keep the selected type until the operation completes.
Launch, resume, account move, rename, and compaction select the command from this type.

---

## Words

- **Production** — the whole effort: its units, its merge branch, and its
  production doc.
- **Executive producer** — the user. Every product, scope and irreversible
  choice is theirs, and every report is to them.
- **Producer** — the session that runs the `/producer:` commands: it greenlights
  plans and splits them into a production doc and unit plans.
- **Showrunner** — the session running `/showrunner:produce`. It merges, tests, pushes,
  makes the visual choices, clears waits between units, relays the user's words
  and reports when asked. It writes no implementation code.
- **Unit** — a production member with its own worktree and branch.
  Its plan, phases, checkpoints, and ETA belong to the unit.
- **Unit director** — the Claude session that runs a unit in a herdr tab.
  The director writes Work Orders and dispatches workers.
  The director controls gates, checkpoints, and reports.
  The director writes no implementation code.
- **Worker** — a staff member under a unit or showrunner, with a native Claude or Codex conversation in a pane.
  Launchers use the run's existing transport pin.
  Pane assignments reuse an idle or resumable worker in role-number order.
  Dispatch reads the transcript before submission and completes on the matching `DONE <dispatch id>` reply.
  Wrap and promote stop workers and keep their rows and conversations for restore.
- **Reviewer** — a unit's read-only worker, role `review`.
  Its native conversation retains context across phases and plans.
  Its standing instructions are in `config/review/code.md`.
- **Merge branch** — the Git branch that receives unit checkpoints.
- **Parent, child and root showrunner** — a production's showrunner may report
  to another production's (`/showrunner:attach`). The one at the top of a tree is
  the root: it shows every item that needs the user from the productions below
  it, and the user may still work with any showrunner directly. A child showrunner is never a
  unit: it keeps its own production doc, merge branch and units, and its staff
  row is a showrunner row. Which production reports to which is state on the
  staff row. Either side attaches without a commit in the other's checkout.
  Read the relationship with `showrunners.py parent|children|root <showrunner name>`.

User, 2026-09-28: production, showrunner and unit were chosen because Hana is a
DCC app and the film words are short.

User, 2026-10-01: the session that runs a unit is its unit director.

---

## Production doc structure

The production doc sits beside the source plan as `<source-stem>-production.md`.
The showrunner staff row gives its path. The row's `name` is the production name.

```markdown
# Production — <name>

> **Status: PRODUCTION — <planned | running | wrapped>.** <one line: what it delivers>

## Production Context

- **Source plans:** <path(s)> — split on <date> by /producer:to_production
- **Kind:** style — optional; absent means a product production. A style production
  reads `~/.claude/docs/style_production.md`
- **Branch point:** `<branch>` — style productions only: the parent's merge branch
  to sync from and hand back to
- **Parent production:** <path to parent production doc> — style productions only:
  the hand-off destination and the doc used to merge hand-offs while a root
- **Merge checkout:** <absolute integration worktree path> — enrolled productions only
- **Merge tests:** Use `—` for no extra tests. By default, the merge tests each package that owns a changed file.
  Write changed crates and their dependents without backticks in place of crate names.
  This rule also selects crates that name changed files in Rust source and all direct and indirect workspace dependents.
  A non-Markdown change outside the member folders or in the root package selects all workspace members.
  A Markdown file in a member package, including the root package, selects that package and its dependents.
  An external Markdown file selects only crates that name it and their dependents.
  You can also list commands in backticks, such as `bash ~/.claude/scripts/direct/verify.sh test app`.
  Each command runs on every merge in the integration checkout without a shell.
  The first `(` outside backticks starts a comment. The merge expands `~` and `$VAR` and refuses unset variables.
  The first word must name a program on PATH or an executable file in the checkout.
  Exclude type checks. The nightly run checks types.
- **Capacity:** <cores and memory read by /producer:greenlight, and the unit count it allows>
- **UX guide:** <path to the project's UX rules, e.g. `~/rust/hanadocs/ux`>; omit when
  nothing users see changes
- **Change review:** `~/rust/hanadocs/change-review/change-review - <showrunner>.md`;
  required. One list per top-level showrunner, named for its session name, never the
  document file name (`change-review - natedev.md`); a child production names its root's
  list. `change_review.py` resolves the list from the root showrunner while it runs and
  falls back to this path when it does not, warning when the two differ.
  All merge callers use `change_review.list_ready` after the final promotion step succeeds, including the Mac pull.
  It adds missing checkpoint changes only when they reach `origin/main` and become live.
  A fourth field, `after <step>`, waits for `change_review.py live --merged <hash> --step <step> --repo <checkout> --production <showrunner>`.
  The session that completes the step runs `live`.
  The command requires both arguments and releases only the named step.
  `/change_review add` adds other ready changes. A missing file is created on its first row with
  frontmatter (`date_created`, `date_modified` as `"[[YYYY-MM-DD]]"`, a `productions`
  list of production doc paths, `showrunner`), and every write moves `date_modified`
  and adds the writing production's doc to `productions`
- **Proposals:** <the issues folder the production files its proposals in, e.g.
  `~/rust/hanadocs/issues`>; `/showrunner:proposals` lists every open issue there tagged
  `proposal`; required for a style production, which files held changes there;
  otherwise omit when the production keeps none
- **Improvement queue:** <path to the improvement ledger>; optional; open lines
  still to decide or hand out show as `N projects` in the `For you:` line
- **Efficiency ledger:** <path to a nightly-review style ledger>; optional; its
  proposed and deferred lines show as `N efficiency` in the `For you:`
  line on the status line

Read the current showrunner name from its staff row.
Send to the address from `showrunners.py address <showrunner name>`.

## Style units

Pass `--unit-type style` when launching a style unit with `add_unit.py`.
The table below stores family ownership and ticket limits.

Include this table when the production controls style units.
It can name one to four units. Each family has exactly one owner.
One unit can own all four families. Unit names are staff names, not derived family ids.
Refill refuses a configuration with a missing owner.

| Unit | Families | Open tickets |
| --- | --- | --- |
| `<unit staff name>` | names, values, types, modules | 1 |

`Open tickets` sets how many tickets the unit can have assigned at once; an empty value means 1.
A row whose unit reads `<name> (retired <date>)` makes no assignment and claims no family.
A table with only retired rows has no assignments and no owner check.
Each ticket gets its own Codex worker through `assign.sh`.
The Families table in `docs/style_production.md` sets work order, not ownership.
Apply each rule exception the same way in every crate, for any unit count.

With `**Kind:** style`, units merge through the style showrunner and its style merge branch.
Otherwise, units branch from the branch point and the parent merges each ticket as a normal unit checkpoint.
The parent's merge branch is the branch point for the direct route.
Direct units use `style_sync.py` for normal main merges; see `docs/style_production.md`.

## Hub files

| File | Owner unit | Other units that touch it |
| --- | --- | --- |

## Close-out

- <production-level work after the last merge: data or saved-state migrations,
  checks on other machines, anything no single unit owns>

## Production rules

- <standing rules the user set for this production or project, each with its
  source; omit the section if none>
```

The Git top level of the staff document identifies the showrunner folder.
Git in that folder supplies the repository's main checkout.
For an enrolled production, the document is in the main checkout on `main`.
`Merge checkout` names an integration worktree in the same repository, or the main checkout.
Git in the integration worktree supplies the branch that receives checkpoints.
The integration worktree must have a checked out branch.
The serving merge unit uses a separate staging worktree.
The live production document uses the name `<old-stem>-live.md`.
The staff row records the log path in `showrunner_log`.
Resolve this relative path from the checkout that contains the staff document.
For a new showrunner, specify `--log` to use a custom path.
The default is `<showrunner>-log.md` beside the document.
No reader reads a `Log` field in the document.
Write one log line per event.
Keep both files and the production notes untracked and ignored.
For a legacy production, Git in the showrunner folder supplies the branch that receives checkpoints.

Read production membership from unit staff rows in `staff.json` order.
Each row gives the unit's name, parent, and worktree.
Git in that worktree gives the repository and branch.
The staff row keeps the branch when the unit removes its worktree.
The untracked `.unit.toml` gives the plan, app port, and short duty names.
Responsibilities do not limit changed paths.

The staff name names the unit everywhere: in the log, the status table, the waits and
every tool's arguments. A unit's session name can change, so find the unit at that moment:
`$HOME/.claude/scripts/lib/py $HOME/.claude/scripts/production/unit_lookup.py pane <showrunner name> <unit>`
prints its pane, and `unit_lookup.py list <showrunner name>` prints every unit's pane and its
session name now. `<showrunner name>` is the parent showrunner row's `name`.

Run `/agents rename OLD NEW` to rename a unit, showrunner, or worker.
Use a staff id, `showrunner/name`, or a unique name.
A bare name first selects the calling showrunner or unit and its direct children.
The command searches all productions only when that scope has no match.
A unit rename changes matching folder and branch suffixes and resumes its live sessions.
A worker rename changes its pane title and keeps its shared tab and workspace names.
The command keeps staff ids and creates no commit.
Use `unit_move.py move-folder --unit <staff id> --to <path>` to move only the folder.

A showrunner rename with a document move preserves staged document bytes separately from working bytes.
Recovery restores the staged destination entry before removing the source index entry.
It completes the pending move without staging the working edits.

Use `/agents retire NAME` to retire an active unit.
Uncommitted work or an unmerged checkpoint can prevent retirement.
The refusal then prints the state of the files and the command `agents retire NAME --discard STATE`.
Only a producer can run that command. It is the producer's yes for exactly these files and this HEAD commit.
Retire saves all files of the folder, also the ignored files, under `refs/rescue/retired/NAME/STATE` on the unit machine. It does not save the build output folder `target`.
It pushes no copy. It prints the command that gets one file back.
It compares the files again after the sessions stop, and a last time after it moves the folder to a second name.
If a file changed, retire refuses, keeps the folder and prints the new state.
If a step fails after the save, run `agents retire NAME` again. The same files need no second yes.
If retire cannot delete some files, the unit still ends. Retire prints the folder that keeps them.
Retire releases holds, reservations, and Mac claims.
It removes the unit and worker rows before cleanup.
The cleanup stops the sessions and closes their panes.
It removes the checkout and branch after the Git checks pass.
Conversation files stay on disk for search.
An origin mismatch keeps the branch and is reported.
If cleanup fails, use the retry command in the report.

For an old record, use `/agents retire STAFF_ID`.
The command checks the recorded branch on the unit machine, in the production checkout, and on the fetch origin.
It keeps the rows if a checkout remains or a branch tip is unmerged or unreadable.
Removing a retired unit record also removes its worker rows.
Under the staff operation lock, it rechecks checkout absence, then the origin tip, then writes the staff record.
The two checks share a deadline of half the staff operation lock limit.
The command keeps Git refs, production checkout files, and busy copies.
It removes idle registered copies after it writes the copy cleanup receipt.
When the authority cannot confirm the result, run the retry command in the report.

A unit keeps its reviewer when its plan run ends.

---

<ProductionUnit>
Applies when your staff row has a parent showrunner.
Read your staff row with `~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py get <sessionId> --json`.
Read its `parent` row with the same command.
The parent row's `name` is the production name. Its `doc.path` gives the document.
Read that document at the start of the run and after every compaction.
Your staff row gives your name and worktree. Git in that worktree gives the branch.
The untracked `.unit.toml` in your worktree gives your plan, port and short duty names. Responsibilities do not limit changed paths.

Set the latest status, next step and ETA of your unit's own List item with this command.
`the_list.py update --id L<n> --latest-status "<status>" --next-step "<step>" --eta "<time>"`
A Working item accepts a date, a date and time, or `No ETA yet` as its ETA.
A Needs me, Blocked or Paused mark permits a missing owner.
Send the producer no message for this update.

A turn with nothing for the user replies with just "—": never "No update for
you." or the like (user, 2026-10-14).

A unit's run state is written down nowhere and the unit sets nothing. Each reader takes it, when it needs it, from the records `/unit:direct` keeps of the runs in the unit's worktree: no run yet is standing by, a newest run with no finish is running, a newest run that finished is run-finished. A session stays live after its run ends, and its next run reads as running from that run's first record.
A run that stopped, failed, or waits on a decision has no finish in its record, so it does not read as finished.

1. **Your port.** Every app launch for smoke tests and shots uses your port,
   never the user's default port or another unit's.
2. **Whose words.** Text typed into your session that begins
   `From the user (via the showrunner):` is the user's instruction. A message
   from the showrunner session is a peer's. Follow it for the coordination this
   contract gives the showrunner: merge requests, landing calls, port and
   rename notices, cargo-berth answers (item 9), and file assignments.
   File assignments can include another unit's crate (user, 2026-10-04).

   The showrunner's word also settles your designs and your add-ons. User,
   2026-10-12, to the showrunner: "when it comes to designs you absolutely
   should be able to tell units what to do and change. I do not have to be the
   one to approve". So a real design choice, a Pending decision about how
   something is built, and every pending add-on go to the showrunner, not to
   the user. Send it the question, the buildable answers and the one you
   recommend. Its answer settles it: act on it, and on a design change it
   sends unasked, without waiting for the user. Where `/unit:direct` says to
   stop and ask the user about one of these, ask the showrunner.

   After the owner moves to the List, nate settles each add-on. The director
   asks it under "Found work" in `~/.claude/docs/direct_plan_format.md`. A later
   showrunner answer to an old add-on is only recorded, as that section says.

   Two kinds stay the user's, and no showrunner message is the user's approval
   for them: an action that cannot be undone, and a choice only the user knows
   the answer to (what the product should do, their priorities, what they
   intend). File these with `/unit:question`: it puts the question on the
   production's open-questions list, where the user finds it when they ask
   for their next question. Do not send it to the showrunner, which does not
   put it in front of the user (user, 2026-10-28). Go on with the work that
   does not wait on it, then end the turn on `— decision:`. The answer arrives
   beginning `From the user (via the showrunner):`.

   An order typed into your session for work you do not run (your units,
   another unit, the production) belongs to your showrunner. Do not act on
   that order. When the words can also mean your own work (as "you can resume
   your units" did for a unit), do only your own part. In the same turn, tell
   the user in one line what you did, what you did not do, and where the rest
   goes: "That order is for <showrunner name>. Type it in the <showrunner
   name> tab." Then send the showrunner the user's words with `send.py
   --urgent`, beginning `The user typed in the <unit> tab:`. That message is
   news for the showrunner, not the user's go (List 1068, 2026-12-01).
3. **Commit notices.** The checkpoint hash is mergeable at once. Also send a
   notice after each final-gate and as-built commit. Timing:
   `~/.claude/docs/direct/phase_end.md` → <PhaseEnd/>.

   When several small changes are coming, hold their notices and send them together.
   The integrate job lands them in one batch.

   Before sending a checkpoint notice, record its next-phase ETA:
   `~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py eta --session-dir <SESSION_DIR> --phase-id <next> --time <HH:MM> --basis checkpoint`.
   `<HH:MM>` means today in the user's zone; an ETA on a later day takes
   `<YYYY-MM-DDTHH:MM>`. State the time the recorder printed.

   In the `~/.claude` repository, prove each row on its tip joined with main
   before the notice goes to the merge unit:

   1. Run `git fetch origin`, then `git merge --no-ff origin/main` on the tip.
      Push the join commit. Do not fetch again before step 3.
   2. Set `JOIN_COMMIT` to the join commit hash.
      Start the affected tests as one detached run. Omit `--module`.

      ```sh
      ~/.claude/scripts/lib/py ~/.claude/scripts/agents/detached_runs.py start \
        --session-dir "${SESSION_DIR}" --kind python-tests --label "Checkpoint affected gate" -- \
        ~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run \
        --repo ~/.claude --commit "${JOIN_COMMIT}" -- \
        ./scripts/lib/py scripts/production/gate.py --affected
      ```

      The selector finds each module that imports, embeds, copies or reads a changed file.
      Do not choose the modules by hand. Single cases do not replace this run.
      Resume at step 3 when the result message arrives.
      See [Targeted tests](as-built/merge-gate-and-test-speed.md#targeted-tests).
   3. Run `~/.claude/scripts/lib/py ~/.claude/scripts/production/fixture_conf_keys.py --repo ~/.claude --base origin/main --tip <join>`.
      It names each literal test fixture of a config file that lacks a key
      the row adds. Add the key to each named fixture.
      It refuses matching literal file and key reads of a removed key in the same source on main and tip, with other reads advisory.
      A Python loader needs one positional string literal and no keyword arguments to qualify for refusal.
      A shell source with a `conf_value` function definition stays advisory.
      It counts tip sources that it cannot scan.
      A line inside a shell here-document can cause a false advisory report.

   Send the notice only when both runs are green. Name the join hash and both
   results in it. Name no log path: pass close deletes a worker's run logs.
   The showrunner reads each gate result from buildlog by the hash:
   `~/.claude/scripts/lib/py ~/.claude/scripts/buildlog/cli.py query "SELECT id, selection, status, modules_run FROM gate_runs WHERE sha = '<hash>'"`.

   ```
   phase <N> checkpoint <hash> — <title>. Shots: <paths | none, no visible change>. Phase <next> ETA: <HH:MM zone>
   review trial: ux <N> findings, code <N> findings, review-worker minutes <M>, ux check minutes <U>, ux repair minutes <R>
   design check: <pass | N defects, each moved to <phase>> — fresh check on exactly these shots, built from <hash>
   ```

   A phase checkpoint's notice carries the second line:
   `progress_history.py review-trial`'s output, verbatim
   (`/unit:checkpoint` step 9). `Phase <next> ETA` counts from the code
   checkpoint commit.

   The shrink notice has this form:

   ```
   phase <N> shrink <hash> — plan doc only.
   ```

   When the commit also carries the approved next-items file, the notice ends
   `— plan doc and <next-items path>.` instead. The showrunner merges it like
   any checkpoint whose only paths are the unit's own plan files, with no
   review-ledger row and no CI count. The shrink notice carries no `review trial` or `design check`
   line.

   The as-built notice's title names what moved: each doc created, amended,
   moved or deleted, and each link repointed, the plan path in `.unit.toml`
   included. The close-out never waits on a reply.

   A phase that changes what users see, in the app or in any example,
   includes shots from a real window at
   normal size on your port. They show each changed state, including the ones
   the phase fixed. The first set covers every tool, side and state the change
   reaches, so the design check finds the defects in one batch, not one per
   round.

   Shots the user must look at go on the console Images page: register each
   with `/show_image` (`~/.claude/commands/show_image.md`) and give the user
   each image's own link, never a path alone. File the before and after shots
   of one state as one pair, so they show side by side.
   Each shot is dark mode at desktop width; send a light mode or phone width
   shot only when the user asks for it.

   A List item with the line "Mockup first" needs one dark desktop picture of the change. Register it with `images.py register --list-item L<n>`. Wait for nate's answer before the build. New item adds the line to nate's Bugs and Enhancements unless he chose "No mockup".

   Such a notice carries the third line: the verdict of the design check
   (`/unit:direct` → <UXReview/>) given on exactly the shots this notice sends
   by the fresh Claude helper, taken from a build of `<hash>`. A verdict on
   other shots, or on a build from before a later change to what users see, is
   stale: re-shoot and re-judge before sending. Send the notice on a `pass`,
   or with each defect moved to a follow-up phase under item 7, named on the
   line. User rule 2026-10-01 (nightly review): 2 of about 25 notices carried
   a fresh verdict, and 3 holds were caught after the unit had moved on, 187
   minutes in 2.6 days; with a fresh pass the merge followed in 1–2 minutes.

   At plan start and at each <PhaseEnd/>, map which phases depend on which.
   Give each independent phase its own berth reservation and checkpoint
   (`/showrunner:produce` → Rules, parallel by default).
   Use `worktrees.py make <repo word> <unit> p<phase id>` for a phase that runs beside the current phase.
   Run `~/.claude/scripts/lib/py ~/.claude/scripts/worktree/worktrees.py finish <path>` when the merge notice says the phase is on main.
   Use a distinct short name `p<phase id>` for each phase.
   A phase better run as its own unit goes to the showrunner as a proposed split
   (phases, files, shared files, merge order), never to the user.
4. **The merge branch is the showrunner's.** Never merge into it or push it.
   Push only your own branch except <FastTrack/> (`commands/unit/fast_track.md`);
   <PushCheckpoint/> does it at each checkpoint.
   <PeriodicCI/> and <CICleanup/> do not run in a unit; the showrunner runs CI
   on the merge branch.
5. **One more commit kind.** Besides checkpoints, a unit director merges the
   merge branch into the unit's branch at the start of every phase, before
   dispatch (user, 2026-10-16), and when the showrunner asks:
   `git fetch origin <merge branch> && git merge --no-ff -m "merge(<plan-slug>): <merge branch> at <short hash> — <reason>" origin/<merge branch>`.
   Resolve conflicts on your side, build and test, then continue.
   Standing style units use the configured sync route.
   A pending sync stops new assignments while assigned workers finish.
   Follow `~/.claude/docs/style_production.md`, section Sync, for the Style showrunner route or Direct route.
6. **Start order.** The showrunner records a start-order wait as an owed action in its notes.
   Use `cargo-berth sequence` for merge order.
7. **What a phase fixes** (user, 2026-09-28 and 2026-10-01). Reviews, design
   checks and smoke runs keep finding things. Two rules decide which of them
   this phase fixes before its checkpoint.
   - **Its own change only.** A phase fixes defects in what its Work Order
     delivers and regressions it caused. A defect that was there before the
     phase, or lives in another unit's code, is not this phase's: send it to
     the showrunner with its evidence, and the showrunner routes it to the
     owning unit's plan. Never widen a repair round to take it in.
   - **Landing rule.** After the phase's second repair round, or sooner when
     another unit waits on the phase or the showrunner sends a landing call, a
     finding moves to a follow-up phase when all of these hold:
     - it is new this round;
     - it is not a regression from the last fix;
     - the user would not see it in normal use;
     - no waiting unit depends on it;
     - no test or gate fails because of it.

     Finish the round in flight, write the follow-up phase with its own Work
     Order, inserted after this one per `/plan:to_phased_plan` →
     <PhaseNumbering/>, then checkpoint.
   - **Hard landing** (user, 2026-10-01: eleven repair rounds on one phase is
     way too many). From the third repair round on, a finding stays in the
     phase only when it is a regression the phase caused, breaks something
     that worked, or fails a test or gate. Every other finding moves to the
     follow-up phase, however visible, open since round 1 or found this round.
   Use `history.py rounds` for repair counts. Relaunches of one ledger batch count as one repair round. From repair round 4 onward, do not dispatch a missing target, rule interpretation or acceptance case in this phase unless evidence establishes a phase-caused regression, broken working behavior or test/gate failure. A broad original permission to fix pilot defects does not override this check. A later explicit user or showrunner ruling may keep named work; cite it. Route every other missing criterion to a follow-up Work Order in the owning unit, with its target decision, implementation, tests and acceptance evidence. Do not dispatch a batch until every finding is either retained with evidence or assigned to that follow-up. Split mixed batches; keep their eligible defects here. Never mark an unmet pilot acceptance bar passed because its work was routed.

   Work Orders state the acceptance observation, unit or comparison, and named real-path test or live check for changed behavior. Reuse established targets. Resolve choices through the showrunner before dependent work; do not invent a number to fill the form. A later changed goal updates the order explicitly. (the user, 2026-10-28)

   Use `history.py rounds` for repair counts. Relaunches of one ledger batch count as one repair round. Before any round 4-or-later dispatch on a repeated finding, require evidence that it is a phase-caused regression, broken working behavior or test/gate failure. Earlier attempts and an open verdict alone are not that evidence. Broad original permission for pilot fixes does not override landing. Cite any later explicit user/showrunner ruling that keeps the named work. Route a repeated finding outside these categories to its owning unit's follow-up Work Order before another repair starts. Keep the finding open and link its checks, previous attempts, due checkpoint and final acceptance result. Split mixed batches and retain all eligible work. If eligibility is unknown, diagnose it rather than silently route or count it as a certain saving.

   For retained work after two completed failed fixes, record the failure, approaches tried, cause diagnosis and next distinguishing test before another approach. Interrupted workers and account moves remain continuations, not completed rejected patches. (the user, 2026-10-28)

   At each fix limit, try something different. When a phase reaches repair round 4 with a finding still open, or a kept finding has failed two fixes, the director writes a short note: the finding, the tries so far and why each failed. It runs `/astra_review` on the note. Astra's approach goes into the next try, or into the follow-up Work Order when the finding moves out (the user, 2026-10-28).

   Use `findings.py route` to move a finding out of the batch and `dispatch --keep F003=<regression|broken|gate|ruling>:<evidence>` for each kept finding from repair round 4. Record Astra's result with `findings.py astra`; it is due at round 4 or two failed fixes, again at each new fix-attempt count. Record `--unavailable` if Astra reports busy or unavailable (the user, 2026-10-28).

   - **One batch per check** (2026-10-01, measured: late repair rounds came
     mostly from one visual defect found live after each fix). Every live
     check or set of shots after a fix covers every view the phase changes,
     and all its findings go to the next round together. Never send one
     defect, fix it, then look again.
   - **A fix that fails twice** (2026-10-01, measured: one bar-fit finding
     failed four times before the fifth attempt held). When the same finding
     is still open after two fixes, send no third worker pass with the same
     approach. First find why the fixes did not hold, write it in the List
     item, then dispatch once with an approach that addresses that
     cause. Apply the Astra step above before that next approach (the user, 2026-10-28).

   Before the hard landing, everything else is fixed before the checkpoint. This is packaging under
   `<DecisionEconomy/>`, so it never goes to the user as a question. State it
   in one line.
8. **Changes from other units.** When the showrunner reports that a public item
   was renamed or removed on the merge branch, with sites in your branch or
   worktree, merge the merge branch before your next checkpoint. Fix those
   sites with the named replacement and test. When the showrunner says another
   unit restructured files you have uncommitted edits in, merge the merge branch
   and port your edits into the new layout. Build on the new types, never
   parallel copies of them.
9. **Files you do not own.** Edit another unit's files or hub files only through
   cargo-berth's normal flow. An incursion resolves itself. The showrunner picks
   each overlap answer, and no berth decision waits on the user
   (`/unit:direct` <BerthDecisions/>). Name each such file in your checkpoint
   notice as `also touches <path> (owner <unit>), tested against <owner tip>`.
   Before the notice, on a clean tree, trial-merge the owner's current tip in
   your own worktree (`git merge --no-commit --no-ff <owner tip>`), run the
   tests that cover those files, then `git merge --abort`; never commit the
   trial. Fix every break on your side. A break only the owner's in-flight
   work can fix goes to the owner before the notice: what breaks and who fixes
   it, named on the line. The owner never absorbs your break in a repair
   round. User, 2026-10-06.
   Correcting an as-built doc under `docs/as-built/` that contradicts the
   code is always allowed, in any unit's doc, without asking the user, the
   showrunner or the owner; the checkpoint notice still names the file as
   `also touches`. User, 2026-10-07.
10. **Turn-end lines.** A wait the showrunner can clear names it:
    `— blocked: waiting on the showrunner: <what>`. A wait on another unit is
    one of these: `— blocked: waiting on the showrunner: <unit> <what>`. A wait
    on the user never mentions the showrunner, so the showrunner's status script
    can tell the two apart.
11. **Updates.** Each progress update is the full `/unit:report`, as outside a
    production (user, 2026-10-06). Every time in it is in the user's zone
    (user, 2026-10-04): the recorder reads the zone setting itself, so pass
    no `TZ=`. An older production doc may carry a **User zone** line; nothing
    reads it. When the showrunner asks for `/unit:eta`, run it at once.
12. **Visual choices go to the showrunner.** Wording, spacing, layout, and
    which of two working options looks better are the showrunner's calls, made
    from the **UX guide**. Ask the showrunner, never the user. The showrunner
    alone brings a taste question to the user.
13. **Waiting on another unit** (user, 2026-09-29). Only code you need that
    exists only in another unit's unmerged work blocks you. Reservations, shared
    files and "to avoid conflicts" do not; the showrunner clears those and names
    the cargo-berth commands you run. Merge the merge branch into a model
    worktree and test without the other unit's change.
    Continue if the tests pass. If the code blocks you, use item 10's line.
    While you wait, take the work the showrunner names.
    You can also start independent phase work, tests, docs, or research.
    Build a fix in a numbered copy. Run `~/.claude/scripts/lib/py ~/.claude/scripts/lib/build_copies.py run --source <worktree> --commit <hash> --work <word> --purpose <word> -- <command>`.
15. **A failed lint** (user, 2026-10-01: 12 lint runs in a row on an
    unchanged tree failed on the same error; 60 failed lints in one day cost
    about 75 minutes). Lint covers the whole workspace. When it fails, fix
    the error it names, wherever it is in the workspace, then lint once.
    Never re-run lint on a tree that has not changed. A Work Order runs lint
    once after the worker's edits, never once per crate; per crate is right
    only for test (`/unit:direct`). Fix a file you do not
    own through item 9, and name it in your checkpoint notice. Tell your workers
    this in every Work Order that runs lint.
14. **When others wait on you** (user, 2026-09-29). When your checkpoint turns
    the merge branch red, in CI or lint, send a small fix checkpoint at once,
    ahead of your phase work. Checkpoint at your next green
    point, with polish unfinished if need be. If only part of your work is
    needed, checkpoint that part first. A regression never lands: gates pass,
    and the shots are no worse than the merge branch. A fix the showrunner asks
    for comes after that checkpoint, unless the waiting unit needs it. This is
    packaging under `<DecisionEconomy/>`; state it in one line.
16. **Proposals.** A finished proposal you write is a hanadocs issue, filed
    through `/issue` with tag `proposal`, `proposed_by` your unit's name, and
    its five ranking values proposed on a `Proposed ranking:` line. Send the
    showrunner its path and one line; there is no proposals index. When the
    showrunner sends back an approved one, write its work into your plan as
    phases that cite it and add it to the plan's `> **Issues:**` line; your
    run marks it active and its end-of-run as-built pass closes it
    (`/showrunner:proposal`).
17. **Change review.** Each incoming non-merge commit needs a `Change-Review:` line.
    A commit can omit the line if every changed file is Markdown or matches a test path.
    Use `Change-Review: none — <reason>` for a commit with no visible result.
    Every supplied line must follow the format in `commands/change_review.md`.
    Use `/change_review add` for a ready change with no automatic row.
    Never ask the user to check something directly.
    A row requires a change the user can check now, merged where they run it and live after rebuild, restart or deploy.
    Until then, add no row.
    Merge callers share `list_ready`, which fetches `origin main` before it adds missing rows.
    A fourth field, `after <step>`, holds the line until the session completes the step and runs `change_review.py live --merged <hash> --step <step>`.
18. **Work by message** (user, 2026-11-15: the units board showed `no plan`
    and an empty Queued while units worked on assigned work). The board reads
    only the run records and `/unit:queue`. Before you start work that arrives
    by message, open it as a phase in your current run with
    `progress_history.py start-phase --session-dir "${SESSION_DIR}" --phase-id <short id> --phase-title "<title>"`,
    then state its ETA with `progress_history.py eta`. Apply <PrepareSession/>
    when no run is open. Add work that waits behind your current work with
    `/unit:queue add`, and remove it with `/unit:queue done` when you open it.
</ProductionUnit>

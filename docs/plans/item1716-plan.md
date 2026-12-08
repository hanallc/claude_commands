# Item 1716. Switch the model family for any staff role

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A producer, showrunner, unit director, worker, designer or reviewer can use either family.
> **As-built disposition: amend** — `docs/as-built/agent-registry.md` and `docs/as-built/accounts.md`.
> **Production: familyplan** — unit `morticia`; production doc `docs/plans/familyplan-production-live.md`

## Delegation Context

- **Project:** Item 1716 adds one operation to choose a profile and reconcile its members. Keep the producer → showrunner → unit director → worker hierarchy.
- **Project started:** 2026-12-06T23:08:08.822+00:00
- **Stack:** Python and shell in the Claude commands repository, native Claude and Codex clients, Herdr 0.9.5, and Nix on Linux and Darwin.
- **Layout:** All phases of this plan use the Claude commands repository.
- **Key files:** The inventory below gives the source entry points for the phases of this unit. Each Work Order gives its exact write set. Installed hook and skill files come from their tracked source.
- **Test lanes:** The Python modules keep their tests beside the source. The repository has no separate test lane for these changes.
- **Build, test and lint:** Run the affected gate from the phase checkout after committing the candidate. It checks a separate copy. Run the named focused test in that copy. Use the repository interpreter. See `scripts/direct/verify.sh:1062`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Invariants:** Preserve the hierarchy, identity, checkout and authorized work of each continuing member. Keep immediate hand moves and restart unfinished work for those members. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family. The new session reads what the old session holds since its last compaction: the summary, where one exists, and the later turns. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** These phases use installed services or files: Phases 6, 7 and 8; wednesday phases 3 and 4; pugsley phase 5. pugsley phase 5 closes old admissions, retires drained roles and verifies the owner’s live guide. Phase 6 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

**Configuration.** List 2399 approves one section for role assignments. The following named members illustrate the syntax. Migration preserves the operator’s actual values.

```ini
[roles]
producer=claude:fable:medium
producer.bob=claude:fable:high
showrunner=claude:opus:high
unit=claude:opus:high
unit.rolecfg-pilot=codex:astra:xhigh
worker.implement=codex:sol:high
worker.test=codex:sol:high
worker.fix=codex:sol:high
worker.review=codex:sol:high
worker.4b1e9d2a-7c3f-4e85-9a06-2f8d6c1b5e74=claude:opus:high
designer=codex:astra:xhigh
reviewer=codex:astra:xhigh
designer.layout=claude:opus:high
reviewer.layout=claude:opus:xhigh
```

`designer` and `reviewer` are the final keys (Nate, Dec 5 14:20 EST). A call for a designer or a reviewer asks for a high end design or a high end review. The normal code review of a unit stays `worker.review`. A named profile such as `reviewer.layout` overrides its role default. The name selects settings for a new job. It does not identify a saved conversation. Encode each name with the component encoder from wednesday phase 1. Ordinary worker exceptions continue to use staff IDs. Preserve catalogs, aliases, compact windows and CLI choices.

**Unit names.** Keep `unit.NAME` for a globally unique unit, including a first launch. For namesakes, use the existing `SHOWRUNNER/UNIT` address as the instance name. For example, `unit.east/duplicate` and `unit.west/duplicate` select different members. A member selector can use the qualified path or staff ID. Both resolve to the same owner and key. Use the immediate showrunner and unit names from the staff snapshot. Encode each name separately, then join parent and unit with one literal slash. See `scripts/production/staff.py:1039,1747–1752,2403`.

**Name encoding.** wednesday phase 1 adds the shared component encoder in `scripts/lib/registry_rows.py`. Its existing `_indexed_records` parses section headers and rows at lines 35–46. Use the name’s UTF-8 bytes. Copy ASCII letters, digits, hyphens and underscores. Encode every other byte as `%HH` with uppercase hexadecimal digits. Preserve case and Unicode spelling. Split the role prefix and qualified path before decoding each component once. Reject malformed or noncanonical keys. Compare encoded keys for equality. Decode names for display. For example, `ops#1=on` gives `showrunner.ops%231%3Don` and `unit.ops%231%3Don/duplicate`. The literal name `ops%231` gives `ops%25231`.

Try the qualified key first, then a unique bare key, then the unit default. Before a second namesake enrolls, rekey the existing bare override to its proven owner. Use that owner’s staff ID, parent, row value and enrollment revision as preconditions. A pre-existing ambiguous bare row cannot identify its owner. Report both staff IDs and their qualified paths. Preserve the row until the operator assigns its value to the intended qualified key. Rename and transfer move the affected qualified keys under the same operation. Never collapse a qualified row just because a namesake leaves.

**Operator contract.** Use `agents set-model units sol high` for a group. Accept a unique name, qualified path or staff ID with `--member`. Resolve a continuing member’s name to its staff ID before preview. An ad hoc profile uses its exact registry key. Use `--dry-run` for the same preview as Accounts. Use `agents set-model units sol high --member STAFF_ID --account codex2 --request-id R` for a combined move. Here `codex2` is the selected numbered workers account. Append `--dry-run` to preview both changes. Append `--preview-id P` to submit or retry the preview with the same request ID. Keep `agents move` for account-only requests. Use `agents set-model units --member STAFF_ID --remove-override` for deletion. Both interfaces pass scope, target and request ID to `preview_move`. Both submit through `apply_move` with the preview ID and request ID. For `remove_override`, publish the selected key’s absence. Show the inherited source and triple, including after later default changes. Return each member’s actual profile, desired profile, account, eligibility, reason, revision and operation ID. Keep pending until the destination proves the selected state. For an ad hoc role, save the default or named profile for the next job. Report the profile source and revision. Leave current jobs on their original profile. Codex unit directors use the workers accounts pool. Verify its selected numbered account on the launch host.

**Inventory.** File references below use the Claude repository unless a host or package is named. The previous scan checked 2,960 files and found 1,493 candidates. Its line anchors use revision `6099578c78`. The inventory uses main at `be077818d3`. Local and remote main lacked the built footer at that revision. For release, enumerate all configured routes and follow resolver callers, including pages without family literals.

In the Phase column, a bare number is a phase of this plan. A unit name with a number is a phase of that unit.

| Phase | Source location and behavior |
|---|---|
| 2, wednesday 1, wednesday 3 | Registry and publication. `scripts/lib/models_registry.py:199,264,587–645,700–749`, `scripts/lib/registry_rows.py:35–46,68,132`, `scripts/lib/conf_fixture.py:629`, `config/models.conf:10–116`, `config/cli.conf:1–23`. |
| 2, wednesday 1, gomez 2 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 2, wednesday 1 | Key encoding and parent changes. `scripts/production/staff.py:1318,1747–1752,2989–3032,3140–3150`, `scripts/agents/shutdown.py:4018–4024`, `scripts/production/transfer_unit.py:27–55`, `scripts/production/test_transfer_unit.py:92–139`. Demotion and restoration use `scripts/production/demote_showrunner.py:57–74,220–223,285–287,357–364`. |
| 1 | Role instructions. `CLAUDE.md:1,12,34`, `codex/AGENTS-messaging.md:1`, `scripts/message/install_codex_agents.py:97`, `scripts/claude_to_codex/sync.py:126,132,242`, `commands/producer/produce.md:15,215`, `commands/unit/direct.md:112,632`, `commands/unit/worker.md:66`. |
| 1 | Native events. `settings.json:111,332,403,415,448,482,509`. In `scripts/hooks/`, inspect `hook_dispatch.py:133–155`, `codex_hooks.py:118–145`, `session-start-direct-resume.py:49–66`, `session-start-pane-record.py:34`, `session-start-review-hold.py:19`, `showrunner-compaction.py:35`, and `stop-direct-continue.py:59`. |
| 1, pugsley 5 | Runtime policy. `scripts/herdr/worker_panes.py:56–60,1456,1544–1560,1752,1942`. Under the active Codex home, inspect `AGENTS.md:60`, `config.toml:3,491`, `hooks.json:3,71,138,150`, and `rules/default.rules:1`. Check the installed Herdr state hook at `hooks/herdr-agent-state.sh:3–5`. |
| 2, wednesday 1 | Normal CLI and ownership. `scripts/agents/shutdown.py:839–842,1062–1065,3899–3918`, `scripts/agents/set_model.py:493`, `scripts/agents/test_shutdown_cli.py:287,6185–6195`. |
| 3, gomez 2 | Restart catch-up. `scripts/agents/catch_up.py:62,149,170,213`, `scripts/agents/stop_resume.py:164,2264`, `scripts/agents/restart.py:1368`. |
| 4, 5 | Accounts, Models, Tokens, Moves, Faults and quota. `scripts/review_links/accounts_page.py:316,374,909,1084,1262,1403,1468,1546,1884,2570,3197`, `scripts/review_links/serve.py:4246,4296`, `scripts/review_links/console.py:444,474`, `scripts/accounts/accounts.py:6502,8057`. |
| 5, pugsley 4 | Branches, Rebuilds, Alerts, Mockups, Placement disk, Settings and shared controls. In `scripts/review_links/`, inspect `branch_page.py:137`, `change_browser.py:203`, `alerts_page.py:226`, `images.py:356,457`, `placement_disk.py:26`, `settings_page.py:385`, `page_frame.py:67,98`, `review_submissions.py:1646,1856`, and `serve.py:184,2055,2070`. |
| 6 | Built footer, List 2401. Implementation `d9ec590d33:scripts/statusline/codex_footer.py:75,145–175,193` reads local assignment state and renders `statusline.jq` for its MCP resource. Gate revision `5e9a6c5f43` contains that implementation. Native model proof uses `scripts/lib/session_footer.py:27,63` and `scripts/agents/set_model.py:236`. |

**Pilot acceptance.** Phase 6 owns steps 1–9. Apply the timed switch trials in steps 1–8 to the four continuing roles. Test fresh document jobs separately in step 9. Phase 7 owns step 10.

1. Measure one native switch and one matched account move in each direction before pricing the remaining pilot.
2. Start both timers at the operator request. Stop each timer at the first verified action on the assigned work.
3. Include configuration publication, host confirmation, the catch-up read, stop, start and ownership proof. Record pane readiness separately.
4. Run at least 20 matched pairs per direction. Match role, work, host, turns since the last compaction and starting state.
5. Cover both hosts, busy and idle members, and members with and without a compaction.
6. Require median and nearest-rank p95 times to equal or beat their matched account controls in each direction.
7. Per direction on each host, test the member with the most turns since its last compaction. Include a Codex member that moves directly after a compaction.
8. Require each long trial to meet its own matched control. For 20 trials, p95 uses result 19.
9. Record failed and unproved attempts. For the four continuing roles, verify ownership, permissions, receipt counts, and that the new session has the summary, where one exists, and the turns since the last compaction. For each ad hoc role, verify a fresh session, the document inputs, the write limits and one reply under each family.
10. Compare matched work in two consecutive 24-hour windows after functional acceptance. Phase 6 test parents schedule fresh work for each window. Phase 7 reads their receipts.

On December 4, 33 account moves succeeded, with a 31.9-second median and a 116.1-second p95. Their timer ended at the move result. Use fresh controls with an actual work receipt. The source is `~/.local/state/accounts/move-progress/` on natedev.

## Phases

### Phase 1 — Load role instructions, hooks and permissions  · status: done

#### As-built

- `scripts/hooks/codex_hooks.py` installs and checks Codex hooks, `config.toml` and `AGENTS.md`, and the Claude `settings.json`, in a private role home: `codex_hooks.py <install|check|install-claude> --private-role-home PATH`. It refuses a live account home. `check --private-role-home PATH --check-workspace` also proves native hook trust for the checkout through the shared Codex lookup and `member_launch.codex_command`.
- `scripts/hooks/hook_dispatch.py` and the session-start and compaction hooks dispatch role-qualified Codex and Claude events for private roles. Live `CLAUDE.md`, `settings.json`, `codex/AGENTS-messaging.md`, hook registrations and generated skills are unchanged.
- `scripts/herdr/worker_panes.py` launches private roles with native tool denials and a read-only reviewer sandbox, and refuses a launch without trusted role hooks.
- `scripts/claude_to_codex/sync.py` checks generated skill parity with the command sources. `scripts/message/install_codex_agents.py` installs per account home.
- `scripts/astra/design_role_test_support.py` replays designer and reviewer start and completion on both clients.

**Files:**
- `scripts/hooks/codex_hooks.py`, `scripts/hooks/hook_dispatch.py`, `scripts/hooks/session-start-direct-resume.py`, `scripts/hooks/session-start-pane-record.py`, `scripts/hooks/session-start-review-hold.py`, `scripts/hooks/showrunner-compaction.py` — private role events, installation and trust.
- `scripts/herdr/worker_panes.py` — private role launch policy.
- `scripts/claude_to_codex/sync.py`, `scripts/message/install_codex_agents.py` — skill parity and account-scoped installation.
- `scripts/astra/design_roles.py`, `scripts/astra/design_role_test_support.py` — design job replay.
- `scripts/hooks/test_codex_hooks.py`, `scripts/claude_to_codex/test_sync.py`, `scripts/astra/test_design_roles.py`, `scripts/message/test_install_codex_agents.py` — regression coverage.

**Binds later work:** Native completion and hook trust pass on Linux only; the Mac proof belongs to the six-role pilot.

**Gotchas:**
- Private Claude compaction treats any staff `OpenRun` as active; the live path still checks `active_run()`.
- The skill parity check misses "Run this as one Bash call" wording (`commands/screen_record.md:9`).
- An active first Stop leaves no receipt.
- The installer guard misses the login home when `HOME` points elsewhere.

### Phase 2 — Keep named profiles through rename and transfer  · status: done

**Depends on:** none
**Waits for:** wednesday phase 1 and pugsley phase 1 on `familyplan-worktree`.

wednesday phase 1 supplies the encoded row writer and public CLI. pugsley phase 1 supplies generation checks and owns the preceding changes to `staff.py`.

#### Work Order

**Goal:** Keep a member’s explicit profile when its name or parent changes.

**Test roles.** Two showrunners, namesake units, two retired units with different profiles, a producer and workers.

**Spec:**

1. Resolve old and new keys from staff IDs, parents and unencoded names. Use wednesday phase 1’s component encoder. Check destination ownership and row absence before either write. Preserve worker ID keys and inherited defaults.
2. Extend the existing rename transaction. Rename a showrunner row and its qualified child keys in the same registry publication. Use the normal `agents rename OLD NEW` command. Preserve existing rename eligibility and unrelated namesakes.
3. Protect local and peer reparenting in the authoritative `staff.move` transaction. Make `transfer_unit.py apply` and `verify` recover the same operation. In `staff.change_director`, enumerate the director and every child director that changes parent from one owner snapshot. Include retained units when the showrunner has no override. Preserve the existing demotion eligibility checks and worker parents.
4. Before either store changes, journal the operation ID and expected staff and registry revisions. For each affected ID, save its generation, old and new role, parent, encoded keys, and exact row values or absence. Validate every destination and the full child set before publication. Use the existing staff write alone when the full set requires no registry edit.
5. Fence profile reads and conflicting writes for all affected IDs and keys. Return pending for those reads. Publish all row moves in one conditional commit. Record that commit. Apply the saved staff changes in one conditional transaction. Release the fence only when both stores agree for every member. Keep network waits outside filesystem locks.
6. Recover an open receipt before name lookup, an already-moved check, a transfer notice or tab placement. Use the existing keyed notice once. On collision or conflicting edit, preserve the operator’s rows and report the affected IDs.
7. Link the demotion journal to the owner receipt before conversion. On restore, use the saved member set and exact inverse changes, including absent overrides. Complete or recover one inverse transaction before relaunch. Replace the separate per-child restore loop. Check the recorded post-demotion state before reversing it. Preserve later edits on conflict. For an older journal, recover only from proven staff IDs and row ownership.
8. Run `agents rename 'ops#1=on' 'ops=2#on'`. Verify the old encoded showrunner and child keys disappear on disk. Resolve the new keys in a fresh process. Keep a literal percent-escape namesake separate.
9. Interrupt `transfer_unit.py apply GIVING UNIT RECEIVING` after registry publication and after the parent write. Retry through `apply` and `verify`. Require the new parent key, original triple, one live unit and one notice. Prove the next launch follows the destination row. Test a destination collision, a foreign namesake and the existing parent-only case.
10. Demote a showrunner with no override and two eligible retired units with different qualified triples. Use the normal demotion command. In the restore case, fail the unit restart and run the printed restore command. In each direction, interrupt after registry publication and after the staff write, before receipt completion. Check pending reads before recovery. Retry twice. From a fresh process, resolve both children by staff ID. Require the expected parents, original triples and no stale keys. Preserve a foreign namesake and the workers’ parents. Reject a collision on the second child before moving either child.
11. Keep these refusals. Each protects a saved operation.
    - `run rename on <machine>`: a showrunner rename runs on the document host, for the document checks and log cleanup. A unit rename runs on the worktree host, for the folders and branch.
    - `restore is pending`: a demotion does not start while a restore journal is open.
    - `ambiguous profile`: a registry row stays in place until its owner is known.
    - `multiple pending renames`: recovery does not select one of two open receipts.
    A resume, restart or native session change is never refused during an open receipt.
12. Two races stay open after this phase. A launch during a rename publication can read the role default; wednesday phase 5 closes it with the launch read of the named row. A `set_model` write on the Mac during a rename can leave a second row; Phase 8 closes it when it rejects stale writes against earlier revisions.

**Files:**

- `scripts/agents/shutdown.py` — impl owns rename recovery and encoded name selection.
- `commands/agents.md` — impl owns rename usage.
- `scripts/agents/test_shutdown_cli.py` — impl owns public rename regressions.
- `scripts/production/staff.py` — test owns the owner-side parent transaction and its recovery receipt.
- `scripts/lib/models_registry.py` — test owns the profile-read fence during ownership changes.
- `scripts/production/transfer_unit.py` — test owns transfer retry, notice and tab reconciliation.
- `scripts/production/test_transfer_unit.py` — test owns interrupted transfer and next-launch regressions.
- `scripts/production/demote_showrunner.py` — test owns conversion and restoration through the saved group receipt.
- `scripts/production/test_demote_showrunner.py` — test owns interrupted demotion and restoration with retained children.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/shutdown.py`. Own the rename entry, documentation and CLI tests.
- `test` — opens as impl. Own the staff transaction, profile-read fence, transfer, demotion, restoration and their tests.

**Constraints from prior phases:** Use wednesday phase 1’s conditional encoded-row edit and pugsley phase 1’s verified owner generation. Preserve the existing keyed notice and running unit. These are on `familyplan-worktree` before this phase starts: wednesday phase 1 and pugsley phase 1.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.production.test_transfer_unit scripts.production.test_demote_showrunner` and the affected gate. Require each saved triple under its expected key after each retry. Verify both retained children after demotion and restoration. Check zero stale rows, unchanged neighbors and one transfer notice. Test named and inherited units, worker ID keys and a refused producer rename. A failed rename must preserve the original profile.

### Phase 3 — Read since the last compaction  · status: done

#### As-built

- `scripts/agents/catch_up.py NATIVE_ID --since-compaction` prints the last compaction and every later block. The first block is the Claude summary or the Codex compaction time line.
- When fewer than `blocks` (`config/catch_up.conf`) follow the last compaction, the earlier blocks fill the output up to `blocks`. Empty blocks do not print or count. The `--blocks` option has no effect with `--since-compaction`.
- The reader reads from the end in windows that double from `window_bytes`, and reads from the start only when the file holds no compaction. A 1.7 GB transcript reads in 0.13 s.
- `docs/as-built/shutdown-and-restart.md` documents the option.

**Files:**
- `scripts/agents/catch_up.py`, `scripts/agents/test_catch_up.py`, `docs/as-built/shutdown-and-restart.md`.

**Binds later work:** The switch (gomez phase 2) reads `catch_up.py --since-compaction` in each direction and sends no prompt to the old session.

**Gotchas:** The reader keeps the unshortened blocks in memory before it renders them.

### Phase 4 — Use one Accounts move form  · status: done

#### As-built

- `scripts/review_links/accounts_page.py` has one Accounts move form for account moves, profile moves, combined moves and `remove_override`. It uses one preview path and one Move action on desktop and mobile.
- The form talks to an injected private adapter. The live Accounts card and move dialog show no new controls.
- A long scrollable preview shows actual and desired values, counts, destinations, eligibility and reasons. A member stays pending until native proof matches the published target. Removal shows the inherited source.
- The Roles table labels the job rows `designer` and `reviewer` and counts ordinary workers separately.

**Files:**
- `scripts/review_links/accounts_page.py` — shared form, preview, member rows and pending state.
- `scripts/review_links/test_accounts_page.py` — rendering, request fixtures and browser checks.

**Binds later work:** The form seeds move receipts once at render and orders integer revisions. It reads the job rows from the legacy `assignments` and `design_roles` sections. It shows document job counts only when a caller supplies `DocumentJobSessions`.

**Ruled out:** A fourth design repair round; the seven open form defects belong to the endpoint work.

### Phase 5 — Connect the Accounts move endpoint  · status: done

**Depends on:** Phase 4
**Waits for:** gomez phase 2 on `familyplan-worktree`.

gomez phase 2 supplies the shared controller. Phase 4 supplies the form, its request fields and its tests.

#### Work Order

**Goal:** Submit all move actions through the normal Accounts HTTP endpoint.

**Test roles.** Unit director and worker with a member override in two private HTTP deployments.

**Spec:**

1. Wire preview and submit to the gomez phase 2 controller in `serve.py:4246,4296`. Accept account, profile, combined and explicit `remove_override` actions through the Phase 4 form. Preserve current account scheduling and clear-next-move fields.
   Serve the member, account and profile data through the normal Accounts GET in place of the private fixture adapter (`accounts_page.py:2800`; `serve.py:1899` serves cached HTML). Refresh the data after each submit. Add a selector for a named ad hoc profile such as `reviewer.layout`; the form renders only `designer` and `reviewer` now (`accounts_page.py:2156`).
2. Validate the action before mutation. For a continuing member, require its ID, preview ID and original request ID. For a named ad hoc profile, use its exact role key and the same request IDs. Allow an idle ad hoc profile to resolve without a staff row. Reject profile or account fields on removal. Return the inherited source, desired and actual values, revision and operation ID.
   The registry revision is an opaque digest (`ConfigurationSources.revision` is SHA-256), but the form orders integer revisions (`accounts_page.py:3256`). Give the published revision its own type and compare it for equality only. A newer server snapshot supersedes a saved receipt.
3. Use native proof to clear a continuing member’s pending move. A saved ad hoc profile applies to the next fresh job. Test a stale preview, delayed proof and retry through HTTP.
   Give the form three submit outcomes: a stale preview that the server did not admit (refuse and clear the preview; `accounts_page.py:3441` now keeps the draft), an admitted request whose reply was lost (retry with the same preview ID and request ID), and a saved result. After a reload, restore pending and earlier results from the authoritative record; `accounts_page.py:2813` seeds receipts once now. Test the two-host integration in isolated deployments. Use a private copy of the published schema for the HTTP proof.
4. Remove an override through HTTP. Restart the reader and verify the row is absent. Change the role default and verify the next launch inherits it. Confirm an account schedule and another member’s override survive.
7. Before Phase 6 starts, rename the private design fixture variable `HELD_DESIGN_TEST_ROOT` (`design_roles.py:48`, `codex_hooks.py:1369`) to a name that states its role, and update its tests.
8. Test that the Accounts page shows the anomaly when a test pin cleanup fails. gomez phase 2 owns the CLI and controller tests.

**Files:**

- `scripts/review_links/serve.py` — impl owns routing and field validation.
- `scripts/review_links/console.py` — impl owns actual and desired state.
- `scripts/review_links/accounts_page.py` — impl owns the form controls, styles and receipt words.
- `scripts/review_links/test_accounts_page.py` — test owns shared form and receipt assertions.
- `scripts/review_links/test_serve.py` — test owns HTTP integration regressions.
- `docs/as-built/accounts.md` — impl owns the as-built lines for the page options when the form goes live.
- `scripts/astra/design_roles.py`, `scripts/hooks/codex_hooks.py`, `scripts/hooks/test_codex_hooks.py` — test owns the fixture variable rename.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/serve.py`. Own endpoint and console integration.
- `test` — opens as impl. Own the browser checks, control table, and HTTP regression tests.

**Constraints from prior phases:** Use the controller from gomez phase 2 and the shared form from Phase 4. Their request and proof fields form the integration boundary. These are on `familyplan-worktree` before this phase starts: gomez phase 2.
Phase 4 renders the job rows from the legacy `assignments` and `design_roles` sections (`accounts_page.py:2159`); Phase 8 removes that read. `test_accounts_page.py` imports `assert_shared_switches` from `scripts/review_links/setting_controls_test_support.py`.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.review_links.test_serve scripts.review_links.test_accounts_page` and the affected gate. Exercise every target and the existing account-only submission through HTTP. Test the normal Accounts GET with and without the move controls. Test failed, unconfirmed and proved rows after a reload, including proof for the wrong account, profile or revision. Test an intervening registry edit after a next-job save and after override removal. Test an idle named profile through Accounts and the CLI, and verify that a running job keeps its original profile. Recheck the full control table on one revision through the private HTTP deployments, with evidence for every row. Before any form change, shoot the live Accounts card and move dialog on the phase start revision as the baseline for existing account controls. Name the location of the control table and shots in the checkpoint notice; Phase 6 uses that table.

### Phase 6 — Run the six-role acceptance pilot  · status: todo

**Depends on:** Phase 5
**Waits for:** wednesday phase 7, pugsley phase 5, and gomez phase 3 on `familyplan-worktree`.

gomez phase 3 restores reservations. pugsley phase 5 supplies fresh jobs, recovered dispatches and usage receipts. wednesday phase 7 supplies quota recovery, local job counts and the compatible decoder. Phase 5 connects Accounts. Use the compatible reader that passed the first unit pilot.

#### Work Order

**Goal:** Prove matched switches for four continuing roles and fresh document jobs for the designer and reviewer.

**Test roles.** New pilot producer, showrunner, unit director, ordinary worker, ad hoc designer and independent ad hoc reviewer on both hosts.

**Spec:**

1. Verify the integration revision includes the built List 2401 footer. Exercise its read-only status resource. Compare observed native model and effort separately. Cover both families and both hosts.
   Before either publisher emits new role keys, install wednesday phase 7’s compatible decoder on natedev and the Mac. Keep both publishers in legacy mode. Feed each installed decoder isolated old and extended documents through its normal fetch path. Verify fresh cache replacement and both job roles on each host. Record the host, executable revision and tested formats. Enable extended publication only with both matching receipts. Keep legacy publication if either proof is missing. Before downgrading a decoder, restore legacy output on both hosts and refresh both caches with that format. Verify one fresh extended exchange in each direction separately from the form.
2. Stage the accepted adapters in pilot launch paths on both hosts. Verify them against the installed registry revision. Restrict moves to the four continuing test roles. Give each ad hoc job a new test identity and an authorized caller. Use only new pilot staff rows and test work. Verify available capacity before any start. Keep group changes inside the private pilot configuration. Check each unit through console, roster and parent delivery. Check any existing bridge requirement for other pilot roles. Prove native completion and hook trust on the Mac for each role; the private role install passes on Linux only.
3. Run steps 1–9 of Pilot acceptance in Delegation Context. Record every matched pair, receipt, missing trial and failure. Require the median, p95 and every long trial to meet their matched controls.
4. For each continuing role, verify that the destination session receives the summary and the turns since the last compaction through the restart catch-up, and verify the owner, native permissions and receipt count. Through the CLI and Accounts, change each ad hoc role’s next-job profile. Start distinct jobs on both families. Record each job ID, document inputs, effective profile, allowed outputs and reply. Verify that the other job’s history never enters the new session.
5. Have the test parents schedule matched work for each of the two observation windows. Start the first window after functional acceptance and schedule readiness on both hosts. Reserve distinct request IDs for each window. Record the host, role, caller, input digest, expected output, profile and scheduled time for each pair. Use equivalent private inputs and separate output paths.
6. Measure local baselines on both hosts. Start a private designer, reviewer and ordinary `worker.review` on each host with opposite family assignments. Keep them active for the local view checks. Release the document jobs separately and keep the ordinary worker active. Record each observation with the job ID.
7. The installed Accounts form shows document job counts only when a caller supplies the `DocumentJobSessions` projection. Make the form read the wednesday verified local job counts. Keep the fixture regression.
8. Close the phase after functional acceptance, schedule verification and the receipt handoff. Phase 7 runs and observes the two windows.
9. Before step 2 stages the adapters, repair the Phase 1 hook minors. Remove `codex-stops/` receipts (`hook_dispatch.py:671`) when their session ends, so the folder does not grow. Write a receipt for an active first Stop (F023). Make private Claude compaction treat a stale staff run as inactive (F025). Make the hook stdin JSON read (`hook_dispatch.py:717`) report bad input on stderr and keep main's exit code. Add a test for each.
10. Install the role-tool hook only in design homes, not in the homes of the four continuing pilot roles. Test that a continuing role in a private home keeps its tools.

**Files:**

- `scripts/production/test_role_family_pilot.py` — impl owns the new cross-role regression suite.
- `scripts/review_links/accounts_page.py` — impl owns the installed document job counts.
- `docs/as-built/agent-registry.md` — test owns the observed identity, reach and receipt evidence.
- `scripts/hooks/hook_dispatch.py` and `scripts/hooks/test_hook_dispatch.py` — impl owns the receipt removal, the first Stop receipt and the stdin read.
- `scripts/hooks/session-start-pane-record.py` and `scripts/hooks/test_session_start_pane_record.py` — impl owns the stale staff run check.
- `scripts/hooks/codex_hooks.py` and `scripts/hooks/test_codex_hooks.py` — impl owns the design-home role-tool install.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/test_role_family_pilot.py`. Own the isolated regression suite and the Accounts job counts.
- `test` — opens as impl. Own decoder activation, the installed trials and the documented pilot evidence. Name the host receipt locations in the evidence.

**Constraints from prior phases:** Use the proved unit, recovery, ad hoc job, quota, console and HTTP contracts. Phase 5 integration alone cannot prove real transfers.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_role_family_pilot` and the affected gate. Complete at least 20 matched pairs per direction. Apply the speed and long-trial gates to the four continuing roles. Require the two document roles to pass the fresh-job and permission checks. Require both decoder receipts and fresh exchanges. Match each local display to its own active jobs and completion receipts with the peer unavailable. Verify both private schedules, their authorized callers and the observer’s read access before starting either window.

On each launch host, read installed Accounts status and Models. Render the installed form against those local results on the Mac without starting Studio. Require one increase per local role, account, model and effort. Match local session names. Count only the ordinary review worker under `workers`. Exclude a distinct peer-only job and its model. Disconnect the peer in the private transport and require identical displayed counts, models and names. After each document job finishes, require its local count to return to baseline.

### Phase 7 — Compare the two rollout observation windows  · status: todo

**Depends on:** Phase 6

Phase 6 supplies functional acceptance, the two private work schedules and the receipt handoff.

#### Work Order

**Goal:** Decide rollout eligibility from two measured 24-hour windows.

**Test roles.** Phase 6’s four continuing pilot roles and two fresh document roles on each host in each window. The Phase 6 test parents dispatch the work.

**Spec:**

1. Observe two consecutive 24-hour windows after functional acceptance. Record their exact boundaries and the two schedules. The observer reads the receipts and usage on natedev and the Mac. Only the test parents start the scheduled work.
   In each window, the test parents assign one task per continuing role on each host and one fresh job per document role on each host. Run the first window under the control profiles and the second under the comparison profiles. Match task, host, acceptance rule and time within the window. Each parent records the dispatch or job ID and supplies the acceptance receipt ID to the observer. Include the native usage reference for continuing roles and the usage receipt keyed by job ID for each fresh job. Keep earlier functional receipts separate.
2. Match each request to its caller, host and acceptance receipt. Verify the continuing staff ID or the fresh document job ID. Count only work started and accepted in its assigned window. Count each accepted request once. Record retries, extra work, failures, missing receipts and shared resource use separately. After job cleanup, join each job ID to its usage receipt and each continuing session to its dated role. Compare provider categories with the local and Mac ledger totals for all six roles. Deduplicate shared turns across sources.
3. Require at least one matched accepted pair for each of six roles on each host. This requires 12 accepted results per window, including four fresh document jobs. Require different job IDs across windows. Match the accepted outputs before comparing resource use. An incomplete pair makes rollout eligibility inconclusive. Report the shortfall and retain the pilot limit.

**Files:**

- `docs/as-built/accounts.md` — impl owns window measurements and measured resource changes.
- `docs/as-built/agent-registry.md` — test owns the cross-check of work receipts and resulting rollout limits.

**Workers:** 2 writers

- `impl` — hub: `docs/as-built/accounts.md`. Own the account and resource record.
- `test` — opens as impl. Own the independent receipt cross-check and rollout evidence.

**Constraints from prior phases:** Phase 6 owns the schedules and parent delivery. The observer has read-only access to receipts and usage. Both windows exclude production staff.

**Acceptance gate:** Reconcile both windows against the parents’ receipt IDs and installed usage totals. Require matching native and ledger counts for each token category, role, family and host. Treat missing, duplicate or incomplete usage as an inconclusive comparison. Publish the sample by role and host after the second window. Report rollout eligibility to Nate before wider use. Verify both as-built documents with `git diff --check`.

### Phase 8 — Remove the old role configuration  · status: todo

**Depends on:** Phase 7
**Waits for:** wednesday phase 5 on `familyplan-worktree`.

wednesday phase 5 supplies both installed publication receipts. Phase 7 finishes the two shared as-built guides and records both observation windows. Keep one compatible reader revision throughout those windows.

#### Work Order

**Goal:** All supported role commands, readers and fixtures use the approved `[roles]` form.

**Test roles.** New producer, showrunner, unit, workers, designer and reviewer in private copies on both hosts.

**Spec:**

1. Require wednesday phase 5 receipts for both migration blobs on natedev and the Mac. Verify that each installed revision descends from that migration. Check both current files against their published revisions, including any later authorized change or removal of wednesday phase 6’s pilot row. Finish open migrations and queued old-format edits before removing compatibility. At activation, reject stale writes against earlier revisions. Keep the compatible reader if either host lacks proof.
2. Remove the old reader, writer, family switches and migration-only code. Remove the `production`, `direct`, `director`, `design_roles` and `assignments` role sections, including family and options variants. Remove the old producer-default lookup. Keep `[role_service_tiers]` in `config/models.conf` and CLI tiers in `config/cli.conf`. Preserve catalogs, aliases, compact windows and creation records. Preserve recovery for ordinary publications.
3. Replace role syntax throughout command parsing, status, help, examples and maintained guides. Use `agents set-model` for role edits and the current CLI settings for CLI choices. Use the resolved worker key for new Claude pass records and missing-effort diagnostics. See `scripts/direct/assign_claude.py:224` and `scripts/direct/test_assign_claude_effort.py:25`. Keep catalog and tier operations. Regenerate installed skills from the command sources. Keep historical work receipts readable.
4. Delete fixtures and positive tests used only by the old reader. Convert fixtures shared with other tests to the new form. Use short invalid strings inside the refusal test. The shared loader and its old sample are at `scripts/lib/test_models_registry.py:30,107`. Retain coverage for the same launch, family, effort, tier and publication behaviors. Write `worker.implement` as `--called-task` in all three verification fixtures. Preserve the `impl` pass kind and existing wait and history checks.
5. Test an old-only file and a mixed file through the Python reader, shell resolver and public command. Require a nonzero exit naming the file, rejected section and required `[roles]` form. For example, report `models.conf: obsolete section [production.claude]. Use [roles]`. Verify zero writes, publication, launches and sends. Then test a valid new file through the same entries.
6. Remove completed profile operation receipts from the `staff.json-profiles` folder and the demotion journals they link. Keep open receipts. Test that recovery still finds an open receipt after the cleanup.
7. Reject a `set_model` write on the Mac whose base revision is earlier than a rename publication. Test a rename and a Mac `set_model` edit on the same row, and require one row.
8. Deploy only the reader, callers and generated instructions. Compare the live hashes immediately before and after deployment on each machine. Preserve the current profiles and any later valid publication. Use only test staff for live probes. If a probe fails, restore the compatible executable against the migrated configuration. Verify pugsley phase 5’s two cutover receipts before deployment. Preserve its completed job evidence. Repeat the edit and completion hook checks in private fixtures.
9. Refuse to start while the role configuration publication lists any host in `pending_hosts`. Today the 6b publication lists the Mac. Test the refusal with a pending host and the start with none.

**Files:**

- `commands/agents.md` — update the profile instructions.
- `commands/default_models.md` — update the profile instructions.
- `commands/history.md` — update the profile instructions.
- `commands/producer/produce.md` — update the profile instructions.
- `commands/set_model.md` — update the profile instructions.
- `commands/showrunner/add_showrunner.md` — update the profile instructions.
- `commands/showrunner/add_unit.md` — update the profile instructions.
- `commands/showrunner/effort.md` — update the profile instructions.
- `commands/showrunner/promote_unit.md` — update the profile instructions.
- `config/README.md` — update the profile instructions.
- `docs/accounts.md` — update the profile instructions.
- `docs/as-built/accounts.md` — update the profile instructions.
- `docs/as-built/agent-registry.md` — update the profile instructions.
- `docs/as-built/director-model-study.md` — update the profile instructions.
- `docs/as-built/herdr-adoption.md` — update the profile instructions.
- `docs/as-built/herdr-restore.md` — update the profile instructions.
- `docs/as-built/message-clarity.md` — update the profile instructions.
- `docs/as-built/showrunner-automation.md` — update the profile instructions.
- `docs/as-built/shutdown-and-restart.md` — update the profile instructions.
- `docs/plans/build-followups-worker-seats.md` — update the profile instructions.
- `docs/plans/sdlc-phases.md` — update the profile instructions.
- `scripts/accounts/accounts.py` — remove the old role lookup or edit.
- `scripts/accounts/test_accounts.py` — convert the test setup or assertion.
- `scripts/accounts/test_refusal_watch.py` — convert the test setup or assertion.
- `scripts/accounts/test_refusals.py` — convert the test setup or assertion.
- `scripts/agents/agent_exec.sh` — remove the old role lookup or edit.
- `scripts/agents/default_models.sh` — remove the old role lookup or edit.
- `scripts/agents/member_launch.py` — remove the old role lookup or edit.
- `scripts/agents/models_config.sh` — remove the old role lookup or edit.
- `scripts/agents/set_model.py` — remove the old role lookup or edit.
- `scripts/agents/stop_resume.py` — remove the old role lookup or edit.
- `scripts/agents/sync_codex_catalog.sh` — remove the legacy task reader after both publication receipts. Keep role pin warnings.
- `scripts/agents/test_account_move.py` — convert the test setup or assertion.
- `scripts/agents/test_agent_exec.py` — convert the test setup or assertion.
- `scripts/agents/test_agent_exec.sh` — convert the test setup or assertion.
- `scripts/agents/test_clone_session.py` — convert the test setup or assertion.
- `scripts/agents/test_codex_test_support.py` — convert the test setup or assertion.
- `scripts/agents/test_member_launch.py` — convert the test setup or assertion.
- `scripts/agents/test_models_cache.py` — convert the test setup or assertion.
- `scripts/agents/test_models_conf_publish.py` — convert the test setup or assertion.
- `scripts/agents/test_models_config.sh` — convert the test setup or assertion.
- `scripts/agents/test_pane_record_recovery.py` — convert the test setup or assertion.
- `scripts/agents/test_producer_lifecycle.py` — convert the test setup or assertion.
- `scripts/agents/test_producer_transfer.py` — convert the test setup or assertion.
- `scripts/agents/test_restart.py` — convert the test setup or assertion.
- `scripts/agents/test_set_model.py` — convert the test setup or assertion.
- `scripts/agents/test_stop_resume.py` — convert the test setup or assertion.
- `scripts/agents/test_sync_codex_catalog.sh` — remove the legacy positive fixture. Keep the named pin and catalog retention tests.
- `scripts/astra/test_astra_review.py` — convert the test setup or assertion.
- `scripts/cli_agent/cli_agent.sh` — remove the old role lookup or edit.
- `scripts/direct/assign.py` — remove the old role lookup or edit.
- `scripts/direct/assign_claude.py` — record the current worker key on a new pass.
- `scripts/direct/assign_claude_test_support.py` — convert the test setup or assertion.
- `scripts/direct/assign_launcher_test_support.py` — convert the test setup or assertion.
- `scripts/direct/progress_history.py` — remove the old role lookup or edit.
- `scripts/direct/review.sh` — remove the old role lookup or edit.
- `scripts/direct/review_launcher_test_support.py` — convert the test setup or assertion.
- `scripts/direct/test_assign_claude_door.py` — convert the test setup or assertion.
- `scripts/direct/test_assign_claude_effort.py` — check the new pass key and its missing-effort diagnostic.
- `scripts/direct/test_assign_launcher.py` — convert the test setup or assertion.
- `scripts/direct/test_assign_launcher_reuse.py` — convert the test setup or assertion.
- `scripts/direct/test_claude_worker.py` — convert the test setup or assertion.
- `scripts/direct/test_progress_history.py` — convert the test setup or assertion.
- `scripts/direct/test_review_launcher.py` — convert the test setup or assertion.
- `scripts/direct/test_verify_hold_history.py` — update the new pass at line 26.
- `scripts/direct/verify_hold_wait_test_support.py` — update the new pass at line 461.
- `scripts/direct/verify_token_wait_test_support.py` — update the new pass at line 361.
- `scripts/herdr/test_herdr.py` — convert the test setup or assertion.
- `scripts/herdr/test_herdr_sessions.py` — convert the test setup or assertion.
- `scripts/herdr/test_pane_launch.py` — convert the test setup or assertion.
- `scripts/herdr/test_turn_end.py` — convert the test setup or assertion.
- `scripts/herdr/test_worker_panes.py` — convert the test setup or assertion.
- `scripts/lib/conf_fixture.py` — convert the test setup or assertion.
- `scripts/lib/models_registry.py` — remove the compatibility reader and enforce the current schema.
- `scripts/lib/registry_rows.py` — remove the old role lookup or edit.
- `scripts/lib/test_models_registry.conf` — remove the old sample after moving its shared catalog into the current fixture.
- `scripts/lib/test_models_registry.py` — replace the legacy fixture loader and test explicit refusal.
- `scripts/lib/test_models_registry.sh` — convert the test setup or assertion.
- `scripts/lib/test_models_registry_fixture.py` — convert the test setup or assertion.
- `scripts/lib/test_waiting_rows.py` — convert the test setup or assertion.
- `scripts/lib/waiting_rows.py` — remove migration-only recovery after both hosts close their receipts.
- `scripts/maintenance/test_herdr_upkeep.py` — convert the test setup or assertion.
- `scripts/review_links/accounts_page.py` — remove the legacy `assignments` and `design_roles` read for the job rows.
- `scripts/review_links/test_accounts_page.py` — convert the legacy source assertion; exercise Accounts through the strict reader.
- `scripts/notify/review.py` — remove the old role lookup or edit.
- `scripts/production/add_showrunner.py` — remove the old role lookup or edit.
- `scripts/production/add_unit.py` — remove the old role lookup or edit.
- `scripts/production/add_unit_test_support.py` — convert the test setup or assertion.
- `scripts/production/demote_showrunner.py` — remove the demotion journals that completed receipts link.
- `scripts/production/staff.py` — remove completed profile operation receipts.
- `scripts/production/test_add_unit.py` — convert the test setup or assertion.
- `scripts/production/test_add_unit_accounts.py` — convert the test setup or assertion.
- `scripts/production/test_unit_effort.py` — convert the test setup or assertion.
- `scripts/production/test_worker.py` — convert the test setup or assertion.
- `scripts/production/unit_effort.py` — remove the old role lookup or edit.
- `scripts/settings/test_git_filters_retire.py` — convert the test setup or assertion.
- `scripts/style/test_add_style.py` — convert the test setup or assertion.
- `scripts/whoami/codex_pacer.py` — remove the old role lookup or edit.
- `scripts/whoami/notes_state_test_support.py` — convert the test setup or assertion.
- `scripts/whoami/quota_alert.py` — remove the old role lookup or edit.
- `scripts/whoami/quota_alert_test_support.py` — convert the test setup or assertion.
- `scripts/whoami/test_codex_alert_accounts.py` — convert the test setup or assertion.
- `scripts/whoami/test_codex_pacer.py` — convert the test setup or assertion.
- `scripts/whoami/test_quota_alert.py` — convert the test setup or assertion.
- `scripts/whoami/test_quota_alert_delivery.py` — convert the test setup or assertion.
- `scripts/whoami/test_quota_alert_refusals.py` — convert the test setup or assertion.
- `scripts/whoami/test_quota_alert_routing.py` — convert the test setup or assertion.
- `scripts/whoami/test_quota_alert_claude.py` — convert the old role configuration in quota fixtures.
- `scripts/whoami/test_quota_alert_recovery.py` — convert the old role configuration in quota fixtures.
- `scripts/whoami/test_quota_alert_recovery_failure.py` — convert the old role configuration in quota fixtures.
- `scripts/whoami/test_quota_alert_restore.py` — convert the old role configuration in quota fixtures.
- `scripts/whoami/test_quota_alert_routing_repeat.py` — convert the old role configuration in quota fixtures.
- `scripts/whoami/test_quota_zero_episode.py` — convert the old role configuration in quota fixtures.

**Workers:** 2 writers

- `impl` — hub: `scripts/lib/models_registry.py`. Own the readers, writers, runtime callers, commands and guides.
- `test` — opens as impl. Own the test files and fixture helpers, including `scripts/lib/conf_fixture.py`.

**Constraints from prior phases:** Keep both wednesday phase 5 receipts and the closed observation record from Phase 7. Preserve both live configuration files and the observed rollout results during strict-reader deployment. These are on `familyplan-worktree` before this phase starts: wednesday phase 5.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.lib.test_models_registry scripts.lib.test_models_registry_fixture scripts.agents.test_models_conf_publish scripts.direct.test_assign_claude_effort` and the affected gate. Run `bash scripts/agents/test_models_config.sh` with private homes. Repeat the wednesday phase 5 launch, pacer and named pin checks with the strict reader. Run the hold-history, hold-wait and token-wait tests. Verify newly recorded task keys through the public recorder. Exercise both CLI entry points and generated help. Run `git grep` across the entire tracked tree for retired sections, task literals, constructed prefixes and command examples. Classify each match, including matches outside this file list. Require zero active old-form writers, readers, instructions or positive fixtures. Keep refusal examples and historical evidence identifiable. Verify both host receipts and zero production member actions.

### Phase 9 — Write the pilot launch code  · status: done

The code of wednesday Phase 7, specs 2, 3, 4, 5, 8, 9 and 11 (part F, showrunner ruling Dec 7 10:09). The Work Order is in `docs/plans/item1716-plan-wednesday.md` Phase 7. It runs on branch `morticia-pf` from wednesday's Phase 5 join `c6b6802660`. wednesday keeps the live pilot.

### Phase 10 — Build the Accounts move form  · status: todo

**Depends on:** Phase 5
**Waits for:** nate's approval of the move form mockup (sent to brain).

Phase 5 connects the endpoint and its recovery. This phase changes the live page form. The mockup is `mockup/mockup_5c.png` in the phase 5 run folder.

#### Work Order

**Goal:** Build the approved move form on the Accounts page.

**Spec:**

1. Before any build, show Nate a mockup of the changed Accounts page and wait for his approval; this phase changes the live page. The form has one way to add an override and one way to remove one, and one submit label (Move, never Save and Move). Use simple words in place of Eligible, Ineligible, Source key, Revision and Operation. New buttons and selects use the existing page classes. Give `DocumentJobSessions`, `DocumentJobDisplay`, `NextJobProfileRevision`, `_document_role_row` and `_split_document_models` a caller through the Accounts GET, or remove them.
2. Fix the seven form defects moved from Phase 4 before other form work: Add override label 7 px (9 px floor); the mobile Change and Remove group 6 px right of its row; "The peer is stale" names no unit and no reason; "MOVE TO" in all caps; "Override for" without its colon; the Cancel outline at 1.38:1 (3:1 floor); a proved receipt calls the original account "Current" (use "Before move"; keep "Current" in the preview). First write one table row per control and state (Change, the open member picker and the combined move included). Check each row against every design rule at 1400 × 900 and 390 × 844 and record the measurement or exact words. Remove the process history that Phase 4 left: the adapter comment at `accounts_page.py:2799` and the finding-id prefixes in the `test_accounts_page.py` check messages.
3. Publish the request record on the family-switch path, as on the same-family path (`set_model.py:1420`, `stop_resume.py:1545`). A second listener replays an original Claude-to-Codex move and waits for native proof. Add a family switch case to `test_accounts_http_recovers_the_published_profile_on_a_second_listener`.

**Files:** `scripts/review_links/accounts_page.py`, `scripts/review_links/test_accounts_page.py`, `scripts/review_links/test_serve.py`, `scripts/agents/set_model.py`, `scripts/agents/stop_resume.py`, `docs/as-built/accounts.md`.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.review_links.test_serve scripts.review_links.test_accounts_page` and the affected gate. Recheck the full control table at 1400 × 900 against the approved mockup.

## Sequencing

**Split.** `/producer:to_production` split this plan on 2026-12-05 into the production `familyplan`. The sections Sequencing, Build resources and Daily effects use the source phase numbers from before the split. The table gives the unit and the new number of each source phase. The production doc `docs/plans/familyplan-production-live.md` records the start-order waits.

The table supplies the proposed List titles and predecessor items. Use 1716 as the parent. Reconcile existing 2399 with the configuration and first-launch work. Use 2400 for the Accounts baseline and revised mockup. Link the implementation item to that record. Keep 2401 as a completed input. Reuse an existing item for equivalent work. Give each remaining work order its own List record.

| Source phase | Unit and phase | Proposed List title | Depends on | Cost basis | Worker h | Phase elapsed h | Fixed wait h | Earliest start–finish h |
|---:|---|---|---|---|---:|---:|---:|---:|
| 1 | wednesday 1 | Read both registry formats through the normal CLI | — | M + 3.5F | 5.35 | 6.31 | 0 | 0.00–6.31 |
| 2 | morticia 1 | Load role instructions, hooks and permissions | — | 5H | 2.93 | 3.49 | 0 | 0.00–3.49 |
| 3 | pugsley 1 | Route results and notices by staff identity | — | 0.5R + 0.5T | 3.74 | 3.79 | 0 | 0.00–3.79 |
| 4 | wednesday 2 | Resolve native starts, clones and pane publication | 1, 2, 3 | 0.5R + 0.5T + 1.5F + 0.5G | 5.47 | 6.30 | 0 | 6.31–12.61 |
| 5 | morticia 2 | Keep named profiles through rename and transfer | 1, 3 | F + 2G | 3.93 | 5.19 | 0 | 6.31–11.51 |
| 7 | morticia 3 | Read since the last compaction | — | D | 1.06 | 1.11 | 0 | 0.00–1.11 |
| 8 | gomez 1 | Fence account moves and retain family pins | — | L | 8.94 | 31.70 | 0 | 0.00–31.70 |
| 9 | wednesday 3 | Publish the approved role configuration | 4, 5 | 4G + 4H | 9.00 | 11.24 | 0 | 12.61–23.85 |
| 10 | wednesday 4 | Prove the first live Codex unit | 9 | T + 2.5F | 2.47 | 3.72 | 0 | 23.85–27.57 |
| 11 | gomez 2 | Perform one recoverable live switch | 7, 8, 10 | G + D + 0.5T | 3.21 | 3.87 | 0 | 31.70–35.57 |
| 12 | pugsley 3 | Restore assignments and review artifacts | 11 | D | 1.06 | 1.11 | 0 | 35.57–36.68 |
| 13 | gomez 3 | Keep Berth reservations and parent operations | 11 | B | 8.23 | 8.08 | 0 | 35.57–43.65 |
| 14 | pugsley 4 | Resolve console owners and attribute usage | 3 | V + G + D | 9.97 | 10.20 | 0 | 3.79–13.98 |
| 15 | pugsley 5 | Replace persistent design sessions with ad hoc jobs | 12, 14 | 2M + 3T + 1.5H + D | 11.33 | 11.86 | 0 | 36.68–48.54 |
| 16 | wednesday 5 | Recover from quota and account stops | 11 | 3G | 4.99 | 6.33 | 0 | 35.57–41.90 |
| 17 | morticia 4 | Use one Accounts move form | — | M | 3.24 | 2.91 | 0 | 0.00–2.91 |
| 18 | morticia 5 | Connect the Accounts move endpoint | 11, 17 | T | 0.97 | 1.29 | 0 | 35.57–36.86 |
| 19 | morticia 6 | Run the six-role acceptance pilot | 13, 15, 16, 18 | 1.5T + 0.5H + 0.5F | 2.05 | 2.78 | 0 | 48.54–51.32 |
| 20 | morticia 7 | Compare the two rollout observation windows | 19 | T | 0.97 | 1.29 | 48 | 51.32–100.61 |
| 21 | morticia 8 | Remove the old role configuration | 9, 20 | 3M + G | 11.39 | 10.85 | 0 | 100.61–111.46 |

1. Start **1, 2, 3, 7, 8 and 17** together. Prioritize 1, 2 and 3 for the first unit.
2. Start **4, 5 and 14** as their inputs finish. Source phase 14 can start after 3.
3. Start **9** after 4 and 5. Verify named worker holds, all three quota notices, native tiers, pacer history, catalog warnings and director counts before publication. Start **10** after both hosts confirm publication.
4. Start **11** after 7, 8 and 10. Use the compatible reader for the live switch. Start **12, 13, 16 and 18** as their inputs finish.
5. Start **15** after 12 and 14. Start **19** after 13, 15, 16 and 18. Require both cutover receipts. Verify both installed decoders before enabling the new wire format.
6. Start **20** after pilot acceptance and schedule verification. Run **21** last, after 20 closes the windows and source phase 9 supplies both machine receipts.

**First live unit.** The first accepted result follows **1 → 4 → 9 → 10** at **27.57 hours**. Source phase 4 finishes at 12.61 hours. Source phase 9 finishes at 23.85 hours if both hosts confirm publication. The estimate assumes current pool authority and available capacity on the selected numbered account.

**Critical path.** Source phases **8 → 11 → 12 → 15 → 19 → 20 → 21** take **63.46 hours** of phase work. The account claim takes 31.70 hours and controls the start of the switch. The switch finishes at 35.57 hours. The two 24-hour windows bring observation completion to 100.61 hours. Final cleanup finishes at **111.46 hours**. Serial work takes **134.13 phase hours**, or **182.13 hours** with observation. Add native trial time and waits for capacity, admitted jobs, message disposition or host receipts.

**Shared files.** The registry follows 1 → 5 → 9 → 15 → 21. The pilot launcher follows 4 → 10 → 21. `scripts/agents/set_model.py` and `scripts/agents/stop_resume.py` take the live switch in 11 before cleanup in 21. The dispatcher follows 9 → 12 → 15 → 21. Source phase 12 also finishes the pass recorder and turn-end hook before 15. The staff writer follows 3 → 5 → 11 → 15. Source phase 14 reads source phase 3’s owner receipts and supplies usage to 15. The Accounts status reader follows 1 → 4 → 16 → 21. Its tests follow 4 → 16. Source phase 17 precedes 18 for the Accounts form. The pacer and catalog sync follow 9 → 21. Source phase 19 schedules the work measured in 20. Source phases 20 and 21 both edit `docs/as-built/accounts.md` and `docs/as-built/agent-registry.md`. Cleanup follows the measured results and preserves both windows’ reader revision.

**Before assignment.** Dwight closed plan review on December 5 at 15:19 EST. Dwight runs greenlight and creates or reconciles all List records. He records their IDs and dependencies and presents the complete sequence to Nate before assignment. See `~/rust/hanadocs/dwight/open-for-nate.md:5523–5527`.

## Build resources

The cost basis uses ten completed phase records. Round 12 replaced the old T + F design-role phase with 2M + T + H. Source phases 7, 8, 11 and 12 retain their allowances for continuing roles. Price live switch trials and fresh document jobs from the first native measurements.

Round 13 adds G + H to source phase 9 for quota and tier proofs. Source phase 15 adds T + D for cutover and native session cleanup. Source phases 19 and 20 each add 0.5T for scheduling and checking matched receipts. The encoder, mixed-group tests, strict reader cleanup and continuing-member quota tests fit their existing allowances. The additions total **5.25 worker-hours and 6.51 serial phase hours**. Use unrounded ledger seconds for all path totals.

Round 14 adds H to source phase 9 for the compatible pacer. Source phase 15 adds T for consultation retries, exact-store probes and usage capture. Source phase 16 adds 0.5G for producer counts. Source phase 14 adds G + D for durable usage and collection on both hosts. The fixture and observation checks fit their existing allowances. These additions total **5.11 worker-hours and 6.27 serial phase hours**.

Round 15 adds 0.5F to source phase 1 for the combined CLI and 0.5G to source phase 4 for director counts. Source phase 9 adds 0.5H for catalog warnings. Source phase 11 adds 0.5T for combined retries. Source phase 16 adds G for local and peer job counts. Source phase 19 adds 0.5H for installed count checks. These additions total **3.87 worker-hours and 5.00 serial phase hours**. The other revised steps fit their existing allowances.

Round 16 adds 0.5F to source phase 1 for stale-catalog previews. Source phase 9 adds H for quota notices. Source phase 15 adds 0.5H for the owner’s guide. Source phase 16 adds 0.5G for mixed decoder versions. Source phase 19 adds 0.5F for installed decoder checks. The source phase 17 local display test fits its existing allowance. These additions total **2.31 worker-hours and 3.08 serial phase hours**.

Round 17 adds 0.5F to source phase 1 and 0.5F to source phase 10 for authoritative Mac pool reads. Source phase 9 adds G for hold checks and 0.5H for credits-off notices. The restart fixture and live guide fit source phase 15’s allowance. The additions total **2.56 worker-hours and 3.43 serial phase hours**.

| Basis | Recorded phase | Ledger lines | Codex passes | Worker seconds | Elapsed seconds | Worker input M | Director input M |
|---|---|---|---:|---:|---:|---:|---:|
| G | Retry an account move | A:643–718 | 12 | 5,988 | 7,599 | 43.50 | 12.41 |
| F | Retry a pause notice | A:608–642 | 6 | 2,166 | 3,497 | 14.30 | 13.08 |
| T | Transfer director ownership | A:456–522 | 4 | 3,485 | 4,656 | 22.15 | 21.82 |
| R | Resolve a restart target | N:954–1240 | 27 | 23,440 | 22,602 | 100.61 | 88.51 |
| H | Restore instructions after compaction | J:954–975 | 4 | 2,112 | 2,516 | 19.94 | 14.11 |
| D | Retain transcript files | N:103–113 | 3 | 3,834 | 3,997 | 31.96 | 12.53 |
| B | Rebind with a receipt | K:2934–3081 | 5 | 29,637 | 29,102 | 62.31 | 23.89 |
| L | Lock concurrent account moves | N:1708–1917 | 21 | 32,179 | 114,114 | 86.33 | 63.82 |
| M | Change the Models table | N:825–938 | 33 | 11,673 | 10,487 | 76.08 | 32.68 |
| V | Change the Roles page | N:2389–2424 | 10 completed + 1 interrupted | 26,064 | 25,109 | 24.08 | 63.78 |

Ledger references use `~/.local/state/plan-delegate/runs/`. A is `21e184f7-e493-4580-b218-17ae74e731ef.jsonl`. N is `60a40851-7760-4e6c-93c7-e35feb2691e4.jsonl`. J is `cb0d1a76-2229-4106-b2a6-82f417bd7a47.jsonl`. K is `21ce2f3b-3c43-425b-96e4-b0c7fde57bd4.jsonl`. Match overlapping pass intervals once per worker thread. A director’s session can include other work. See `scripts/usage/rollouts.py:134–149`.

| Build resource | Estimate and basis |
|---|---|
| Time | 100.90 worker-hours and 63.46 hours of parallel phase work. Add 48 hours of observation, native pilot trials and external waits. |
| Tokens | The ledger gives about 2,076.8M worker input tokens, including 2,013.8M cached and 63.0M other input. Estimated worker output is 5.80M tokens. Claude implementation directors would use about 1,170.0M input and 3.35M output tokens. |
| Disk | Three tracked checkouts × 84.24 MiB, eight 64-MiB traces and 2 GiB of native logs total about 2.7 GiB. Each extra checkout adds about 84.24 MiB before artifacts. Add 16 GiB per host for Herdr inputs, temporary files and outputs. |
| CPU | 46 focused batches × 313.5 CPU-seconds = 4.01 core-hours. Nineteen gates × 16 cores × 10 minutes = 50.67 core-hours. Clients add (100.90 + 134.13) × 0.04 = 9.40 core-hours. Two package builds add 2.00 core-hours. The total is about 66.08 core-hours. |
| Memory | Four Codex clients × 148.1 MiB and one Claude client × 478.6 MiB use about 1.05 GiB. Eight 128-MiB test processes bring one focused group to 2.05 GiB. Add 2–8 GiB per concurrent 16-process gate. Reserve 10 GiB per host for a four-job Herdr build. Scale peak capacity with concurrent groups. |
| AWS | Local execution adds $0. Nineteen cloud gates at $0.483 per box-hour cost $1.53 for ten minutes each or $4.59 for thirty minutes each. The $76.21 monthly inventory floor has zero delta. Measure storage and network charges separately. |

Use `docs/as-built/verify-test-cost.md:29–45`, `config/aws_target.conf:29,33`, `scripts/aws_target/run_cost.py:236`, and `/etc/nixos/modules/linux/jobserver.nix:116–123` for cost assumptions. Measure peak memory and disk separately on Linux and Darwin. The 31.70-hour account claim estimate includes historical contention. Actual lock wait, available units and host windows can change the critical path.

**Pilot cost.** The catch-up read adds the turns since the last compaction as input tokens. Price continuing-role trials by measured switch-plus-control cost times the remaining pairs. Price ad hoc jobs by the measured fresh launches and document inputs. Measure long trials separately. Record actual native input, cache, output, CPU and time to first safe work.

## Daily effects

The 24-hour baseline ended December 4 at 09:20 EST. Claude used 6.912885B cache-read tokens, 100.405M cache writes, 0.145M other input and 21.843M output. Codex used 7.095B input, including 6.883B cached, and 18.6M output. The role shares estimate work from project folders. Provider quota conversion remains unmeasured. See `~/rust/hanadocs/dwight/token-split-2026-12-04.txt:1–66`.

| Migrated work | Claude cache reads released/day | Remaining/day | Codex input/day at 1:1 |
|---|---:|---:|---:|
| Quarter of unit work | 6.912885B × 65% × 25% = 1.123B | 5.790B | 8.218B |
| Half of unit work | 6.912885B × 65% × 50% = **2.247B** | 4.666B | 9.342B |
| All unit work | 4.493B | 2.420B | 11.588B |
| All showrunner work | 6.912885B × 21% = 1.452B | 5.461B | 8.547B |
| All producer work | 6.912885B × 14% = 0.968B | 5.945B | 8.063B |

For half the unit work, the Codex estimate ranges from 8.780B to 10.465B per day at conversion factors of 0.75–1.5. Add measured switch costs by family. The sample has no separate shares for workers, designers and reviewers.

| Resource | Daily effect at ten switches |
|---|---|
| Disk | Ten 16-KiB receipts use 160 KiB per copy or 320 KiB with one peer. |
| CPU | Ten catch-up reads, each limited to one context window. Measure their CPU. Add native client work and retries. |
| Memory | Median sampled RSS was 280.7 MiB for Claude and 61.6 MiB for Codex. Ten concurrent replacements could release 2.14 GiB, or 51.4 GiB-hours over 24 hours. Verify peak PSS on each host. |
| AWS | Equal builder use saves $0 per day. Each changed billed builder-hour changes cost by $0.483 at the repository rate. |
| Time | Subtract added switch and repair minutes from avoided quota-blocked minutes. Five extra seconds per switch would cost 50 aggregate seconds. The baseline gives no blocked duration. |

Compare equal accepted work over both windows. Report actual quota, credits, token categories, retries, physical disk growth, CPU, memory and AWS charges. Use `scripts/usage/weights.py:74–83` only for models with a coefficient.

## Open questions

None. Nate chose the keys `designer` and `reviewer` on Dec 5 14:20 EST.

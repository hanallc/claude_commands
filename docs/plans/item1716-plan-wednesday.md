# Item 1716. Switch the model family for any staff role — wednesday

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A producer, showrunner, unit director, worker, designer or reviewer can use either family.
> **As-built disposition: amend** — `docs/as-built/agent-registry.md` and `docs/as-built/accounts.md`.
> **Production: familyplan** — unit `wednesday`; production doc `docs/plans/familyplan-production-live.md`

## Delegation Context

- **Project:** Item 1716 adds one operation to choose a profile and reconcile its members. Keep the producer → showrunner → unit director → worker hierarchy.
- **Project started:** 2026-12-06T23:07:40.380+00:00
- **Stack:** Python and shell in the Claude commands repository, native Claude and Codex clients, Herdr 0.9.5, and Nix on Linux and Darwin.
- **Layout:** All phases of this plan use the Claude commands repository.
- **Key files:** The inventory below gives the source entry points for the phases of this unit. Each Work Order gives its exact write set. Installed hook and skill files come from their tracked source.
- **Test lanes:** The Python modules keep their tests beside the source. The repository has no separate test lane for these changes.
- **Build, test and lint:** Run the affected gate from the phase checkout after committing the candidate. It checks a separate copy. Run the named focused test in that copy. Use the repository interpreter. See `scripts/direct/verify.sh:1062`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Invariants:** Preserve the hierarchy, identity, checkout and authorized work of each continuing member. Keep immediate hand moves and restart unfinished work for those members. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family with history. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** These phases use installed services or files: Phases 3 and 4; pugsley phase 4; morticia phases 6, 7 and 8. pugsley phase 4 closes old admissions, retires drained roles and verifies the owner’s live guide. morticia phase 6 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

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

`designer` and `reviewer` are the final keys (Nate, Dec 5 14:20 EST). A call for a designer or a reviewer asks for a high end design or a high end review. The normal code review of a unit stays `worker.review`. A named profile such as `reviewer.layout` overrides its role default. The name selects settings for a new job. It does not identify a saved conversation. Encode each name with the component encoder from Phase 1. Ordinary worker exceptions continue to use staff IDs. Preserve catalogs, aliases, compact windows and CLI choices.

**Unit names.** Keep `unit.NAME` for a globally unique unit, including a first launch. For namesakes, use the existing `SHOWRUNNER/UNIT` address as the instance name. For example, `unit.east/duplicate` and `unit.west/duplicate` select different members. A member selector can use the qualified path or staff ID. Both resolve to the same owner and key. Use the immediate showrunner and unit names from the staff snapshot. Encode each name separately, then join parent and unit with one literal slash. See `scripts/production/staff.py:1039,1747–1752,2403`.

**Name encoding.** Phase 1 adds the shared component encoder in `scripts/lib/registry_rows.py`. Its existing `_indexed_records` parses section headers and rows at lines 35–46. Use the name’s UTF-8 bytes. Copy ASCII letters, digits, hyphens and underscores. Encode every other byte as `%HH` with uppercase hexadecimal digits. Preserve case and Unicode spelling. Split the role prefix and qualified path before decoding each component once. Reject malformed or noncanonical keys. Compare encoded keys for equality. Decode names for display. For example, `ops#1=on` gives `showrunner.ops%231%3Don` and `unit.ops%231%3Don/duplicate`. The literal name `ops%231` gives `ops%25231`.

Try the qualified key first, then a unique bare key, then the unit default. Before a second namesake enrolls, rekey the existing bare override to its proven owner. Use that owner’s staff ID, parent, row value and enrollment revision as preconditions. A pre-existing ambiguous bare row cannot identify its owner. Report both staff IDs and their qualified paths. Preserve the row until the operator assigns its value to the intended qualified key. Rename and transfer move the affected qualified keys under the same operation. Never collapse a qualified row just because a namesake leaves.

**Operator contract.** Use `agents set-model units sol high` for a group. Accept a unique name, qualified path or staff ID with `--member`. Resolve a continuing member’s name to its staff ID before preview. An ad hoc profile uses its exact registry key. Use `--dry-run` for the same preview as Accounts. Use `agents set-model units sol high --member STAFF_ID --account codex2 --request-id R` for a combined move. Here `codex2` is the selected numbered workers account. Append `--dry-run` to preview both changes. Append `--preview-id P` to submit or retry the preview with the same request ID. Keep `agents move` for account-only requests. Use `agents set-model units --member STAFF_ID --remove-override` for deletion. Both interfaces pass scope, target and request ID to `preview_move`. Both submit through `apply_move` with the preview ID and request ID. For `remove_override`, publish the selected key’s absence. Show the inherited source and triple, including after later default changes. Return each member’s actual profile, desired profile, account, eligibility, reason, revision and operation ID. Keep pending until the destination proves the selected state. For an ad hoc role, save the default or named profile for the next job. Report the profile source and revision. Leave current jobs on their original profile. Codex unit directors use the workers accounts pool. Verify its selected numbered account on the launch host.

**Inventory.** File references below use the Claude repository unless a host or package is named. The previous scan checked 2,960 files and found 1,493 candidates. Its line anchors use revision `6099578c78`. The inventory uses main at `be077818d3`. Local and remote main lacked the built footer at that revision. For release, enumerate all configured routes and follow resolver callers, including pages without family literals.

In the Phase column, a bare number is a phase of this plan. A unit name with a number is a phase of that unit.

| Phase | Source location and behavior |
|---|---|
| 1, 3, morticia 2 | Registry and publication. `scripts/lib/models_registry.py:199,264,587–645,700–749`, `scripts/lib/registry_rows.py:35–46,68,132`, `scripts/lib/conf_fixture.py:629`, `config/models.conf:10–116`, `config/cli.conf:1–23`. |
| 1, morticia 2, gomez 2 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 1, morticia 2 | Key encoding and parent changes. `scripts/production/staff.py:1318,1747–1752,2989–3032,3140–3150`, `scripts/agents/shutdown.py:4018–4024`, `scripts/production/transfer_unit.py:27–55`, `scripts/production/test_transfer_unit.py:92–139`. Demotion and restoration use `scripts/production/demote_showrunner.py:57–74,220–223,285–287,357–364`. |
| 1, 3 | Migration of both configuration files. `scripts/lib/models_registry.py:271–286,530–567`, `scripts/lib/waiting_rows.py:549–577,723–731,862–934`, `scripts/agents/test_models_conf_publish.py:243–273`, `scripts/cli_agent/cli_agent.sh:18–46`. |
| 2, 3, 4 | New unit selection. `scripts/production/add_unit.py:513–523,1129–1130,1390–1416` checks the account before resolving the profile. `scripts/accounts/accounts.py:2506–2516,2656–2659` requires the configured Claude account. `scripts/agents/member_launch.py:187–200` selects the routine Codex account. |
| 2, pugsley 1, gomez 2 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 2 | First launch, clone and restart. In `scripts/agents/`, inspect `member_launch.py:89–201`, `producer_lifecycle.py:105`, `producer_transfer.py:21,73`, and `pane_record.py:259,307`. See `scripts/production/add_unit.py:522,785,883,903,1048`, `add_showrunner.py:189,229,237`, `session_labels.py:30`, and `commands/agents.md:44–79,166–178`. |
| 1, morticia 2 | Normal CLI and ownership. `scripts/agents/shutdown.py:839–842,1062–1065,3899–3918`, `scripts/agents/set_model.py:493`, `scripts/agents/test_shutdown_cli.py:287,6185–6195`. |
| 2, 4 | Producer fork and publication. `scripts/agents/clone_session.py:226–231`, `scripts/herdr/pane_launch.py:880–899`, `scripts/agents/restart.py:964–1002`, `scripts/agents/stop_resume.py:674,2470,3942`. Unit reach uses `scripts/production/add_unit.py:435,879–884,1060–1096,1365–1367,1480–1483`. |
| 5, gomez 1 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |

**Pilot acceptance.** morticia phase 6 owns steps 1–9. Apply the timed switch trials in steps 1–8 to the four continuing roles. Test fresh document jobs separately in step 9. morticia phase 7 owns step 10.

1. Measure one native switch and one matched account move in each direction before pricing the remaining pilot.
2. Start both timers at the operator request. Stop each timer at the first verified action on the assigned work.
3. Include configuration publication, host confirmation, indexing, stop, start and ownership proof. Record pane readiness separately.
4. Run at least 20 matched pairs per direction. Match role, work, host, history length and starting state.
5. Cover both hosts, remote and local history, cold and warm indexes, and busy and idle members.
6. Require median and nearest-rank p95 times to equal or beat their matched account controls in each direction.
7. Test the p90 and largest histories per direction on each host, with cold and warm indexes. Include remote cases.
8. Require each long-history trial to meet its own matched control. For 20 trials, p95 uses result 19.
9. Record failed and unproved attempts. Verify ownership, permissions, receipt counts and native history reads for the four continuing roles. For each ad hoc role, verify a fresh session, the document inputs, the write limits and one reply under each family.
10. Compare matched work in two consecutive 24-hour windows after functional acceptance. morticia phase 6 test parents schedule fresh work for each window. morticia phase 7 reads their receipts.

The December 4 sample contained 37 Claude histories. Median size was 89.14 MiB, p90 was 238.69 MiB, and maximum was 1,626.66 MiB. The 33 historical account successes had a 31.9-second median and 116.1-second p95. Their timer ended at the move result. Use fresh controls with an actual work receipt. Sources include `~/.local/state/accounts/move-progress/` and `~/.claude/projects/` on natedev.

## Phases

### Phase 1 — Read both registry formats through the normal CLI  · status: done

**Depends on:** none

Existing configurations and temporary fixtures supply both formats.

#### Work Order

**Goal:** Resolve one member from either format. Preview the selection through the public CLI.

**Test roles.** Producer, two showrunners with same-named units, four worker pass types, designer and reviewer.

**Spec:**

1. Expose `resolve_profile(role, name, parent, staff_id, task, snapshot)`. Return the triple, selected key, expanded model and revision. Map `impl` to `worker.implement`. Try the selected worker’s staff ID before the pass default. Give both dispatch hold checks and the launcher the same resolved family and account. Resolve each ad hoc `role.name` before its role default. Use the final keys `designer` and `reviewer`. Resolve them before a job has a staff ID.
2. Add one shared component encoder to `scripts/lib/registry_rows.py` for reading, writing, lookup, removal and rename. Shell callers consume its encoded keys. Use the unit key rules in Delegation Context. Resolve the staff owner for a continuing member. For an ad hoc role, edit the exact profile key even before a job exists. Include the parent and enrollment revision for a new unit without a staff ID. Reject an ambiguous bare name without writing.
3. Read the installed format and the approved format in isolated fixtures. Adapt shell, CLI, launch, quota and Accounts readers. Bind both configuration files to one launch snapshot, including child processes. Read CLI family, model, effort and service tier from that snapshot. Read Codex role tiers from `[role_service_tiers]` in `config/models.conf`. Use canonical role and pass keys. Preserve aliases, native effort, CLI choices and compact windows. Keep the installed configuration intact during this phase.
4. Provide a conditional row-edit API for named settings and deletion. Accept a prospective unit address comprising its verified parent and unclaimed name before its staff ID exists. Bind it to the launch intent. Check expected value or absence, fallbacks, alias, catalog and ownership revision. Reuse the registry lock and publication receipts. Test it against temporary repositories.
5. Extend the `set-model` parser at `scripts/agents/shutdown.py:839–842`. Forward `--member`, `--account`, `--request-id`, `--preview-id`, `--dry-run` and `--remove-override` to `set_model.run` at lines 1062–1065. Preserve `ROLE MODEL [EFFORT]` and its defaults. Accept a qualified unit path or an ad hoc profile name with `--member`. Allow removal only for a member without a model, effort or account. Document the combined command in both command guides.
6. Run the combined command from the operator contract through the public parser. Return the owner, selected key, numbered account, profile, request ID and preview ID. Encode the scope, request ID, target and frozen revisions in a deterministic preview token. Use the token as the preview ID. A dry run performs zero writes, publications, native actions or sends. Without `--dry-run` or `--preview-id`, an authorized request previews and submits in one call. gomez phase 2 implements combined submission. Keep existing commands operational with the installed format. Verify private paths and test staff IDs before any fixture write.
7. Select the read-only snapshot before `set_model.run` reaches `edit_base` at `scripts/agents/set_model.py:499`. Reuse `_snapshot` with synchronization disabled at `scripts/lib/models_registry.py:81–89`. Pass the frozen catalog and configuration to every preview resolver, including shell children. Resolve aliases against that catalog. Report an unavailable model without refreshing. Use the published pair during a migration. Keep catalog refresh available on normal edits. Revalidate the frozen target before applying a preview.
8. Read the authoritative workers pool into memory for preview. On natedev, read the current local selection. On the Mac, decode the direct `role-map-read` reply from natedev. Pass that map to downstream account lookups. Bypass the cache write and cached fallback at `scripts/accounts/role_map.py:568–578`. If authority is unavailable, report the account as unverified and refuse submission. Preserve cached reads for existing informational commands.

**Files:**

- `scripts/lib/models_registry.py` — impl owns compatibility, read-only preview snapshots, owner selection and row preconditions.
- `scripts/lib/registry_rows.py` — impl owns typed role rows and the shared component encoder.
- `scripts/lib/conf_fixture.py` — impl owns shared legacy and current configuration fixtures.
- `scripts/agents/models_config.sh` — impl owns compatible shell resolver.
- `scripts/agents/test_models_config.sh` — impl owns regression coverage for models config.
- `scripts/lib/test_models_registry.py` — impl owns regression coverage for models registry.
- `scripts/agents/default_models.sh` — test owns default profile command.
- `scripts/agents/set_model.py` — test owns operator entry and native model evidence.
- `scripts/agents/test_set_model.py` — test owns regression coverage for set model.
- `scripts/cli_agent/cli_agent.sh` — test owns CLI-specific choices.
- `scripts/whoami/quota_alert.py` — test owns quota profile lookup.
- `scripts/accounts/accounts.py` — test owns the in-memory authoritative pool read for previews and new unit starts.
- `commands/default_models.md` — test owns default command examples.
- `commands/set_model.md` — test owns group and member usage.
- `scripts/agents/shutdown.py` — test owns the public parser and forwarding call.
- `scripts/agents/test_shutdown_cli.py` — test owns the normal CLI tests.
- `commands/agents.md` — test owns CLI usage and help.

**Workers:** 2 writers

- `impl` — hub: `scripts/lib/models_registry.py`. Own the files marked impl for the registry and shell reader.
- `test` — opens as impl. Own the files marked test for the CLI and its consumers.

**Constraints from prior phases:** None.

**Acceptance gate:** Exercise plain, member-only, dry-run-only and combined invocations through the normal parser. Check all forwarded fields, deletion syntax and existing command effects in private fixtures. Use the stale fixture at `scripts/agents/test_set_model.py:597–602` through the public CLI. Supply the newer cache and remove the `last_success` marker created at line 191. Run the combined dry run twice with publication enabled against a private Git remote. Require the saved catalog model and the same preview ID. Check both configuration files, local and remote refs, the index and the absent marker after each run. Fail on any sync call, publication, claim, native action or send. Repeat the public dry run from a Mac fixture with a conflicting `role_map_cache.json`. On success, require the current authority’s label. On transport failure, require an unverified account and zero effects. Compare cache bytes and modification time after both attempts. Repeat without a cache and require it to stay absent. Keep the existing edit test that refreshes the catalog. Set one of two same-named units by ID. Resolve both next-launch profiles from a fresh snapshot. Require the other unit to retain its prior effective profile. Compare old and new format resolution. Round-trip `#`, `=`, `%`, dots, spaces and Unicode through Python and shell. Verify distinct raw names yield distinct keys. Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.agents.test_set_model scripts.lib.test_models_registry` and the affected gate.

### Phase 2 — Resolve native starts, clones and pane publication  · status: todo

**Depends on:** Phase 1
**Waits for:** pugsley phase 1 and morticia phase 1 on `familyplan-worktree`.

Phase 1 supplies the named profile. morticia phase 1 supplies permissions. pugsley phase 1 supplies durable owner and result routing.

#### Work Order

**Goal:** Launch and publish the same named owner under one verified profile.

**Test roles.** Producer and clone, two showrunners, namesake units, standby, style and merge directors. Include simultaneous native Codex unit and showrunner sessions and a Claude control for each role.

**Spec:**

1. Resolve the prospective parent, name and target profile before selecting an account in `add_unit.py`. Accept a configured profile or an authorized candidate row in memory. Check the account family, numbered label, login, launch home and profile support without writes. Use the existing units account checks for Claude. For a Codex unit, use Phase 1’s in-memory read of the authoritative workers pool. An explicit label must match that selection. Use `numbered_account_label` and `check_codex_target(..., repair=False)`. Run `accounts.check(label)` before saving the intent. A numbered home can contain a login that differs from the account note. See `scripts/accounts/accounts.py:2656–2659,4551–4572`.
2. After validation, bind the member, parent, job, checkout, account, effective profile and registry revision in a durable launch intent. Reuse it on retry. Pass the prospective parent and name to `director_agent`. Before enrollment, match the published row to the intent. Read the current authority before enrollment and each retry. Recheck its selection, account login, enrollment and owner. Retain a pending intent when authority is unavailable. Refuse a changed binding. Make the native launcher and `member_launch.configured_launch` use the bound account for this start. Verify the actual account at the native process. See `scripts/accounts/accounts.py:1969–2000`.
3. Pass the source producer’s name and staff ID from `clone_session.py:226–231` to the resolver. Keep the native fork on the source account and family. Keep its original job separate. Bind the fork receipt to both owners. Never copy a source override into the clone’s configuration. Preserve the fresh clone’s own desired row or inherited default for later reconciliation.
4. Pass the bound owner, effective triple and frozen revision into `pane_launch.py:880–899`. Verify the native account, ID, process lifetime, pane, model and effort. For a native fork, use its verified fork receipt. Reject a stale owner or changed process before publishing. Use the correct member binding on resume, restart and transfer.
5. Before enrolling a second unit with the same bare name, preserve the existing owner’s bare override under its qualified key. Use the row transaction and enrollment revision. Recheck both under the claim. On conflict, keep the new enrollment pending. Never give the newcomer another member’s profile. Start both namesakes through the normal unit launcher and compare their actual profiles.
6. Test child showrunners, ordinary units, standby, style and merge units with fixture configurations. Preserve the existing Claude bridge and Code Mode behavior. Verify a failed bridge check prevents staff owner publication. Exercise the Codex pilot path without requesting Remote Control or waiting for a bridge.
7. Count a running unit or showrunner under its observed numbered account and native model in Accounts. Resolve the staff ID and generation across both native scans before using the stopped fallback at `scripts/accounts/accounts.py:8329–8345`. Deduplicate staff and pane evidence. Preserve verified paused and stopped states. Report incomplete reach as unknown.

**Files:**

- `scripts/agents/member_launch.py` — impl owns native launch intent and adapter.
- `scripts/agents/producer_lifecycle.py` — impl owns producer start and recovery.
- `scripts/agents/producer_transfer.py` — impl owns restore the original producer job.
- `scripts/agents/pane_record.py` — impl owns native owner evidence.
- `scripts/agents/test_member_launch.py` — impl owns regression coverage for member launch.
- `scripts/agents/test_producer_lifecycle.py` — impl owns regression coverage for producer lifecycle.
- `scripts/production/add_unit.py` — test owns first launch under its parent.
- `scripts/production/add_showrunner.py` — test owns child showrunner entry.
- `scripts/production/session_labels.py` — test owns family-qualified labels.
- `scripts/production/worker_admission.py` — test owns member admission and dispatch.
- `scripts/production/test_add_showrunner.py` — test owns regression coverage for add showrunner.
- `scripts/production/test_add_unit_staff_row.py` — test owns regression coverage for add unit staff row.
- `scripts/agents/clone_session.py` — impl owns the source profile and native fork.
- `scripts/agents/test_clone_session.py` — impl owns named fork and resume regressions.
- `scripts/agents/restart.py` — impl owns named producer restart.
- `scripts/agents/stop_resume.py` — impl owns producer admission and resume.
- `scripts/herdr/pane_launch.py` — test owns bound producer publication.
- `scripts/herdr/test_pane_launch.py` — test owns native publication proof.
- `scripts/production/test_add_unit.py` — test owns bridge and duplicate-enrollment regressions.
- `scripts/production/test_add_unit_accounts.py` — test owns profile selection before account validation and the existing Claude account checks.
- `scripts/accounts/accounts.py` — test owns native director discovery and account attribution.
- `scripts/accounts/test_status_board.py` — test owns both native director roles and their per-session model evidence.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/member_launch.py`. Own the launch intent, native fork and producer lifecycle files marked impl.
- `test` — opens as impl. Own the files marked test for parent launches, pane publication, admission and Accounts.

**Constraints from prior phases:** Use Phase 1’s owner key, morticia phase 1’s permission report and pugsley phase 1’s verified address. Phase 1 review routed one defect here: `scripts/agents/member_launch.py` emits `model_reasoning_effort=""` when an approved-format profile has an empty effort; pass no effort argument so the native default applies. These are on `familyplan-worktree` before this phase starts: pugsley phase 1 and morticia phase 1.

**Acceptance gate:** Set the default producer to Claude and a named producer to Codex. Launch, publish, clone and resume through their normal entries. Observe one Codex fork and its own staff ID. Verify the expected native owner and an unrelated producer’s default. Check a preconfigured clone and a clone that inherits its default. Repeat with the families reversed. In a launch fixture, keep the Claude units account configured. Launch a named Codex unit on the numbered Codex workers account. Verify its native home. Refuse a wrong-family account before any write or native start. Open the normal Accounts status and Models readers in a private fixture. Keep the configured Claude accounts and their live controls. Place the two Codex directors on observed numbered accounts with distinct native profiles. Require each director once under `units` or `showrunners`, with its live status, model and effort. Require zero stopped Claude entries for the two Codex owners. Use ordinary workers for the per-session worker controls at `scripts/accounts/test_status_board.py:221–233`. Run `./scripts/lib/py -m unittest scripts.accounts.test_status_board scripts.agents.test_clone_session scripts.herdr.test_pane_launch scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.agents.test_member_launch scripts.production.test_add_showrunner` and the affected gate.

### Phase 3 — Publish the approved role configuration  · status: todo

**Depends on:** Phase 2
**Waits for:** morticia phase 2 on `familyplan-worktree`.

Phase 2 supplies named launch and clone readers. morticia phase 2 protects named rows during rename and normal parent transfer. Both consume the compatibility reader from Phase 1.

#### Work Order

**Goal:** Publish the role and CLI configurations together in one recoverable revision.

**Test roles.** Producer, showrunner, unit, workers for all four pass types, designer and reviewer in two private checkouts.

**Spec:**

1. Exercise the quota refusal call and both registry writes at `scripts/whoami/quota_alert.py:3685,1240,1381`. Disable automatic family edits on refusal, credits-off exhaustion, scheduled fallback and recovery. Close pending legacy switches and restorations once. Record their original IDs or state identity and disposition. Suppress replay of their family edits. Preserve the currently saved family, including an operator edit since the fallback.
2. Before publication, deploy the compatible quota handler, notice catalog, Codex pacer, catalog sync, both dispatch entries and Phase 2 Accounts reader on both hosts. Verify each active entry uses that revision. Drain earlier quota and catalog writers before taking the base snapshot. Keep manual family selection active through recovery. Preserve same-family account recovery. Only an operator request can change the saved family.
3. Build `[roles]` with the four continuing role types and two ad hoc role defaults. Use the final keys `designer` and `reviewer` and retain `role.name` overrides. The config comment above the two rows says: A call for a designer or a reviewer asks for a high end design or a high end review. Preserve each effective family, model and effort during conversion. Keep catalogs, compact windows and unrelated settings. Move CLI-only choices into `config/cli.conf`. Use example overrides only in fixtures.
4. Map role Codex tiers into `[role_service_tiers]` in `config/models.conf`. Map each old function default to its corresponding role defaults. Map each task override to its canonical role key. For example, `[direct.options] codex_service_tier=flex` becomes `worker=flex`. Its `codex_service_tier.impl=fast` becomes `worker.implement=fast`. Try the worker pass tier, then the worker default, then the native setting. Preserve explicit `default`, `pace` and dormant Codex tiers on Claude roles. The old reader uses `scripts/agents/models_config.sh:610–641`.
5. Compare current and candidate settings offline for every installed profile, worker pass, exception and CLI task. Verify named launch, rename and transfer on both hosts. Preserve the ordinary unit default, unrelated drafts and staged files. Build both files against the same base. Move CLI family overrides and CLI tiers to `config/cli.conf`. Show both diffs and effective settings in the preview.
6. Before publishing, run the real quota entry points against each private configuration format. Repeat with a pending switch and with a pending restoration. Seed saved Codex and Claude families in separate tests. Reload state between exhaustion and recovery. Compare the saved rows after each event. Require zero family edits and zero cross-family starts. Launch the next authorized worker from a fresh process. Match its native family to the saved row for each case. Supply the frozen account selection to the refusal handler. Fail the test on a second account lookup. Verify the supplied selection and saved family survive refusal. Replace the switch assertion at `scripts/whoami/test_quota_alert_claude.py:788–796`. Record the handler revision and proofs for both hosts. Hold publication if either proof is missing.
7. Use a legacy fixture with different families for interactive and merge tasks. Interrupt before publication, after remote acceptance and between the two local file writes. From a fresh process, run `cli_agent.sh` and `cli_agent.sh merge_branch` with fixture native executables. Record the selected family and arguments before and after retry. Require the old or new complete pair and one migration commit. Test worker tier arguments against both formats before live publication.
   The pacer reads `direct.options` at `scripts/whoami/codex_pacer.py:445–451`. Read the worker default from the same configuration snapshot as the launcher. In each format, run a private pacer tick and read its status and saved history. Set the worker tier to `fast` and the native default to a different tier. Require status to show `fast` as the registry tier and history to record `fast` in that time slot. Test inheritance and a fixed `pace` decision. Verify a pass override changes that launch without replacing the recorded worker default. Keep per-pass launch tiers separate from the pacer’s worker default. Preserve native thread overrides and the existing history buckets for `flex` and `default`. Repeat after migration and restart. See `scripts/whoami/codex_pacer.py:299–310,489–499`.
8. Extend the private-index commit path at `scripts/lib/models_registry.py:557–567` for this migration. Stage only the intended changes in `config/models.conf` and `config/cli.conf`. Write one tree and one commit. Keep ordinary single-file saves on their existing path.
9. Journal the migration ID, parent, two before hashes, two candidate blob IDs and target commit. Publish one conditional branch update after both hosts confirm named worker holds, quota behavior, rendered notices, launch tier, pacer history, catalog warnings and native director counts. Check the remote tree after a lost acknowledgment. If the recorded migration commit is in the remote history, verify its two blobs and finish the same operation. If the tip advanced, check preconditions for both files before retrying. Preserve concurrent edits or return a conflict.
10. Reconcile both paths under the shared checkout lock and recovery marker. Readers use the last complete pair until the new pair is ready. Verify both blobs, the revision and effective CLI selections on each host. Record both host names, the deployed reader revision, configuration hashes and successful reads. Keep the compatible reader while any host lacks proof. On failure, recover the last complete pair under the journal.
11. Read active Codex assignments from the same configuration snapshot as the launcher. Support legacy task pairs and `[roles]` triples for defaults, worker passes and encoded member names. Test `scripts/agents/test_sync_codex_catalog.sh:424–437` with private homes and a cache missing a pinned slug. Run the sync entry once per format. In the new format, pin `worker.implement` and `reviewer.layout` to `codex:gpt-retired:high`. Require one warning per affected key and one retained `[codex.agents]` row with its previous efforts. For the named pin, require a valid correction such as `agents set-model reviewer astra xhigh --member layout`. Retain legacy warning guidance, alias resolution and failure when the previous catalog row is absent. Require zero pin warnings for current aliases and Claude assignments. Record the two format results and active sync revision on each host.
12. Update the paid-credit forecast and refusal notices for manual family selection. Correct the destination at `scripts/whoami/quota_alert.py:2091` and the refusal text at `scripts/notify/push_catalog.py:509`. Remove automatic Claude destinations from new and retried quota advice. Preserve valid same-family moves, queued moves and known reset times. Keep the phone forecast limited to balance and run-out information. Name the refusing account, actual work state and existing credit action in the refusal. Update the catalog examples and both quota guides. Keep `/quota_refresh` silent and report the observed account state.
13. Capture `quota.codex_credits_forecast` and `quota.codex_refused` from the quota entry points before publication. Use `push_texts.render_entry` with the registered catalog. Check each title, body and action. Test paid credits with no eligible destination, an actual refusal, and retry of a saved notice. Compare the forecast log and sender values with the manual policy as well. Require zero claims of an automatic Claude switch or a failed Claude attempt. Test same-family recovery separately. Use fixture delivery on both hosts.
14. Resolve the selected worker before the family and account hold checks in `scripts/direct/assign.py:1240` and `scripts/production/worker.py:4262`. Use the parent’s actual selection for named, automatic and retried dispatches. Keep a new worker’s pass default until it has a named override. Bind the selected staff ID, effective profile, account and revision through admission and native launch. Recheck live holds at admission. Preserve the global no-worker check and the `workers`, `codex` and account scopes at `scripts/production/hold_registry.py:90–95`.
15. Derive `quota.codex_workers_stay` from observed work on first delivery and retry. Replace the configured units account lookup at `scripts/whoami/quota_alert.py:2895–2908,2981`. Name a destination only when a receipt proves which work that unit accepted on that native account. Without proof, report the observed wait or no-worker state. Preserve queued-move advice.

**Files:**

- `config/models.conf` — impl owns the final role table.
- `config/cli.conf` — impl owns non-role CLI choices.
- `scripts/lib/models_registry.py` — impl owns migration and conditional publication.
- `scripts/lib/waiting_rows.py` — impl owns reconciliation and recovery for both paths.
- `scripts/whoami/quota_alert.py` — impl owns refusal, scheduled fallback and restart under manual family selection.
- `scripts/whoami/codex_pacer.py` — impl owns compatible tier resolution, status and history before publication.
- `scripts/agents/sync_codex_catalog.sh` — impl owns active pin discovery and warning guidance for both registry formats.
- `scripts/direct/assign.py` — impl owns the resolved target for the dispatch hold.
- `scripts/production/worker.py` — impl owns the same target at worker admission.
- `scripts/herdr/worker_panes.py` — impl owns hold and launch checks against the selected profile.
- `scripts/direct/test_assign_launcher.py` — test owns named dispatches through `assign.sh` in both formats.
- `scripts/production/test_worker.py` — test owns holds for the selected worker at the worker command.
- `scripts/notify/push_catalog.py` — impl owns forecast examples, refusal text and quota outcomes.
- `docs/quota_alerts.md` — test owns the manual quota policy and notice descriptions.
- `commands/quota_refresh.md` — test owns refresh reporting and the existing silent behavior.
- `scripts/notify/test_push_texts.py` — test owns the rendered quota examples.
- `scripts/notify/push_texts_reviewed.json` — test records the affected examples through the existing text review.
- `scripts/lib/test_waiting_rows.py` — test owns interrupted checkout regression cases.
- `scripts/lib/test_models_registry.py` — test owns migration equivalence and idempotence.
- `scripts/whoami/quota_alert_test_support.py` — test owns private fallback records and retained account controls.
- `scripts/agents/test_models_conf_publish.py` — test owns publication, conflict and peer fixtures.
- `scripts/whoami/test_codex_alert_accounts.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_claude.py` — test owns the supplied account selection and saved-family refusal case.
- `scripts/whoami/test_codex_pacer.py` — test owns tier status and history in both formats.
- `scripts/agents/test_sync_codex_catalog.sh` — test owns missing-pin warnings for both formats and named overrides.
- `scripts/whoami/test_quota_alert_delivery.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_recovery.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_recovery_failure.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_refusals.py` — test owns the rendered refusal at lines 175–176.
- `scripts/whoami/test_quota_alert_restore.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_routing.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_alert_routing_repeat.py` — test owns quota coverage under manual family selection.
- `scripts/whoami/test_quota_zero_episode.py` — test owns quota coverage under manual family selection.

**Workers:** 2 writers

- `impl` — hub: `config/models.conf`. Own the configuration and migration implementation.
- `test` — opens as impl. Own the reader, publication and checkout recovery suites.

**Constraints from prior phases:** Phases 1 and 2 and morticia phase 2 already consume the approved structure. Use Phase 1’s compare-and-swap API and morticia phase 2’s rename and transfer protection. These are on `familyplan-worktree` before this phase starts: morticia phase 2.

**Decision (Nate, Dec 5 14:20 EST):** the two ad hoc role keys are `designer` and `reviewer`.

**Acceptance gate:** Before publication, require both hosts’ quota, rendered notice, pacer, native tier, catalog and director count proofs. Run `scripts.notify.test_push_texts` with the quota delivery, refusal and zero-episode suites. Run `bash scripts/agents/test_sync_codex_catalog.sh` in private homes. Read both native director fixtures through each deployed Accounts revision. Require matching installed migration receipts. Run all launch and interruption trials in the private checkouts. Require one remote commit containing both blobs after two retries. Verify CLI family, model, effort and tier at each interruption. Capture native worker arguments before and after migration. Require `-c service_tier="fast"` for `worker.implement` and `-c service_tier="flex"` for a pass inheriting `worker`. Confirm an absent tier inherits the native setting and Claude receives no Codex tier argument. See `scripts/herdr/worker_panes.py:1542–1554`. Run the listed quota and pacer suites, `scripts.lib.test_models_registry`, `scripts.agents.test_models_conf_publish`, `scripts.lib.test_waiting_rows` and the affected gate.

Exercise `assign.sh --role implement --to NAME` and the direct worker entry on both hosts. Use the candidate `[roles]` file before publication. Under a Codex hold, admit a named Claude worker with a Codex pass default. Refuse a named Codex worker with a Claude pass default before any start or dispatch write. Repeat the supported pass-default and hold cases with the installed format. Match the admitted native family and account to the hold input. Require the matching account hold and the global workers hold to block their targets.

Render fresh and saved `quota.codex_workers_stay` notices with credits off. Keep `units=claude3` configured while a named test unit runs on Codex. Test a saved `work moves to Claude` outcome and a saved outcome naming `claude3`. Require the actual wait when no unit accepted work. With a verified acceptance, require its observed account. Repeat after restart and check the log and phone text before publication. Require zero automatic family changes in all cases.

### Phase 4 — Prove the first live Codex unit  · status: todo

**Depends on:** Phase 3

Phase 3 supplies the deployed role defaults and compatible reader. Its migration preserves the existing unit default. This phase publishes the pilot exception.

#### Work Order

**Goal:** Return one test worker’s result to the test parent from a new native Codex pilot.

**Test roles.** New native Codex standby unit, Claude control unit, test showrunner and ordinary test worker.

**Spec:**

1. Create a new test production for this pilot. Reserve fresh names for its parent, pilot, worker and Claude control. Record each test ID before targeting it. Give the control its own row under the inherited Claude profile.
2. Add `--profile FAMILY:MODEL:EFFORT` to `add_unit.py` for a new unit. Keep `--model` scoped to resume. With no `--profile`, use ordinary configured selection. Reject a conflicting member or override before writing.
3. Run `add_unit.py --production PARENT UNIT --standby --profile codex:astra:xhigh --account ACCOUNT`. Resolve the prospective named profile from the candidate row in memory. Read ACCOUNT from the current workers-pool authority on natedev. Check its label, family, login and launch host before saving the intent. Use Phase 2’s read-only account checks. Require the account to support the selected model and effort.
4. Reserve the parent and name in the validated launch intent. Save the encoded key, target triple and expected absence. Publish only that row with Phase 1’s conditional writer. Check the live diff contains only the new test key. Freeze existing defaults and production rows as write preconditions.
5. Require the host’s receipt for the published revision. Resolve the published row in `director_agent` before enrollment. Match parent, name, key, expanded profile and account to the intent. At enrollment and on retry, fetch the authoritative selection again. Require the bound label even if another numbered home still passes its login check. Reuse the intent and its publication on retry. A stale host or competing enrollment prevents the staff write.
6. Match the pilot identity to its test parent and reserved name. Start this Codex test unit without requesting Remote Control or waiting for a bridge. Verify its console entry, roster address and two-way parent delivery. Record the observed native owner, numbered account, model and effort. Record the checkout. Keep the existing Claude and Code Mode launch rules.
7. After standby is ready, have its parent send one authorized task with a stable assignment ID to the verified unit. Have the director dispatch one ordinary worker through `scripts/direct/assign.sh`. Record the parent assignment ID with the worker dispatch ID. Include the parent assignment ID in the task and the worker’s result. Match both IDs before the parent accepts the result. See `scripts/production/add_unit.py:788–795` and `commands/unit/direct.md:122–142`.
8. In the fixture, keep the Claude units account configured. Give the test workers pool a valid Codex account. Use normal capacity admission. Defer a pilot start when it would displace production work. Start both units and verify their native accounts and profiles. From a clean fixture, try a Claude account, a Codex label outside the selected pool, and the selected label with a different stored login, separately. Require zero writes to configuration, launch intent, staff, worktree or account state. Require zero native starts on refusal.
9. Interrupt after configuration publication and before enrollment. Separately, interrupt after worker acceptance and before parent acknowledgment. Retry using the saved IDs and receipts. Reject a result with either ID changed. Require one pilot row, one owner, one parent assignment, one worker dispatch and one matching result at the parent.
10. Use the installed launcher and shared configuration only for the live pilot. Restrict publication and staff writes to its new test rows. Keep its checkout, queue, messages and assignments separate. Remove its profile by exact key and expected revision when the pilot retires.
**Files:**

- `scripts/production/add_unit.py` — impl owns the pilot account check, profile publication, enrollment and approved reach checks.
- `config/models.conf` — impl owns only the authorized pilot row during the live setup.
- `commands/showrunner/add_unit.md` — impl owns the optional new-unit profile argument and its forwarding instructions.
- `scripts/production/test_add_unit.py` — test owns the reach and refusal regressions.
- `scripts/production/test_add_unit_accounts.py` — test owns the pilot account and zero-write refusal cases.
- `scripts/production/test_add_unit_rerun.py` — test owns publication retry and the matching parent and worker receipts.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/add_unit.py`. Own the normal launcher and the conditional pilot configuration write.
- `test` — opens as impl. Own the launch, account and retry tests.

**Constraints from prior phases:** Use Phase 3’s installed baseline, Phase 1’s conditional writer and Phase 2’s validated launch intent.

**Decisions from Nate, December 5.** Pilot units can run without Remote Control. Codex unit directors use the workers accounts pool. Use the same pool lookup for pilot and routine units. See `scripts/agents/member_launch.py:187–200`.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.production.test_add_unit_rerun` and the affected gate. Before enrollment, verify the published pilot key and the control unit’s inherited Claude setting. Require a real Codex launch receipt for the selected workers account. Check the installed Accounts and Models views. Require one live `units` entry with the observed account, model and effort. Require zero Claude stopped entries for the pilot. Verify the console, roster and parent reach. Match the parent assignment ID and worker dispatch ID to one accepted result after retry. Time the run from pilot setup to parent acceptance.

From a Mac fixture, keep a previously selected account logged in and cached. Change the authoritative selection or disconnect the authority before enrollment. Repeat after publication at retry. Require zero additional writes, enrollments or launches in either case. Restore the original selection and retry the same intent. Require one owner and one result.

### Phase 5 — Recover from quota and account stops  · status: todo

**Depends on:** none
**Waits for:** gomez phase 2 on `familyplan-worktree`.

gomez phase 2 supplies the controller shared with the watchdog. Its ancestors publish account and staff state.

#### Work Order

**Goal:** Recover an exhausted member through the existing account policy and one move claim.

**Test roles.** Unit director and workers with simulated quota exhaustion and account capacity. Include two active test producers on separate native Claude and Codex accounts. Include a designer, a reviewer and an ordinary `worker.review` on local and peer fixtures.

**Spec:**

1. For continuing members, keep account selection, scheduled moves, numbered pins, credits-off stops and same-family worker fallback. Try an eligible same-family move before stopping. Recheck credits, capacity and the admitted claim immediately before stop. Keep the existing authorized no-worker behavior. Record unfinished work and restart it after an admitted hand move.
2. Resolve mixed pools and role eligibility from the registry and current owner. Nate selected manual family changes on December 5. After same-family recovery fails, retain the family until an operator selects another. Resume a continuing member’s pending claim after host loss. Show pending, failed and completed members separately.
3. Count each producer under its observed native account on the Accounts status board. Match the verified session and host to the current staff owner. Use the Claude process configuration or the Codex process home. Remove the shared family filters at `scripts/accounts/accounts.py:8303–8306,8378–8380`. Deduplicate by current owner and native session. Report missing native account evidence separately. Preserve the existing lifecycle status for inactive members.
4. Read pugsley phase 1’s verified job binding for Claude and Codex sessions. Count active jobs under `designer` or `reviewer`. Count an ordinary `worker.review` under `workers`. Attribute each session once to its observed numbered account, model and effort. Ignore saved profiles and finished job bindings.
5. Follow Nate’s item 248 rule at `docs/accounts.md:222–224` and `65d542baf8`. Use local evidence for every displayed assigned role count, model count and session name. Peer failure never changes those values. Keep peer data only as optional metadata for an existing `spare` row. Preserve the blank spare display and existing Problems and local-read error rules.
6. Extend the peer decoder to accept both job roles and the four earlier roles. Validate native model data, account labels and count totals. Preserve rejection of unknown roles. Default `session-counts-read` to the legacy format. Enable extended output only with a rollout record for both verified decoder revisions. A missing or mismatched record selects the legacy format after restart. Omit new job roles from legacy count, model and name fields. Preserve existing worker and spare data. Keep local job counts independent of this setting.
7. Test a rolling upgrade in both host orders through `session-counts-read` and the normal fetch path. Give each emission a distinguishable count or timestamp. Upgrade one decoder and keep both publishers in the legacy format. Require both fetches to replace their old caches with the fresh payload. After both decoder proofs, permit both publishers to emit the new roles. Verify each decoder accepts each role separately and together. Check that an invalid document retains the previous cache at `scripts/accounts/accounts.py:8658–8664`.

**Files:**

- `scripts/accounts/accounts.py` — impl owns account selection, native role counts and peer count exchange.
- `scripts/accounts/next_moves.py` — impl owns policy and next account selection.
- `scripts/accounts/test_accounts.py` — impl owns mixed-version publication, decoder validation and fresh cache replacement.
- `scripts/accounts/test_next_moves.py` — impl owns regression coverage for next moves.
- `scripts/accounts/test_status_board.py` — impl owns simultaneous Claude and Codex producer counts and models, plus both document roles and an ordinary review worker.
- `scripts/accounts/unit_watchdog.py` — test owns director recovery by verified ownership.
- `scripts/production/codex_hard_stop.py` — test owns verify ownership before stop.
- `scripts/production/worker_capacity.py` — test owns prove eligible capacity.
- `scripts/accounts/test_unit_watchdog.py` — test owns regression coverage for unit watchdog.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/accounts.py`. Own the files marked impl for account policy, projections and moves.
- `test` — opens as impl. Own the files marked test for watchdog and stop recovery.

**Constraints from prior phases:** Use gomez phase 1’s family-scoped pins and gomez phase 2’s admitted claim. A watchdog observes pugsley phase 1’s generation before acting. These are on `familyplan-worktree` before this phase starts: pugsley phase 1; gomez phases 1 and 2.

**Acceptance gate:** Compare preview with actual recipients. Test zero weekly allowance, credits off, no capacity, a hand move, a stop race, quota refusal and unknown peer reach. Verify the saved family through exhaustion, recovery and the next authorized launch under the Phase 3 policy. Keep both live producers in the expected counts and models at `scripts/accounts/test_status_board.py:288–292`. Change the default from Claude to Codex with both producers active. Require each producer once under its observed account before and after the change. Read the status and Models tables on each fixture job’s launch host. Swap hosts and families. Check local counts, models and names with a fresh, stale, unreadable or absent peer. A peer-only job adds zero displayed roles, counts or names. Test peer payloads through the decoder separately. Read twice and require stable totals. End one job and require only its count to fall. Run `./scripts/lib/py -m unittest scripts.accounts.test_next_moves scripts.accounts.test_unit_watchdog scripts.accounts.test_accounts scripts.accounts.test_status_board` and the affected gate.

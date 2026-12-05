# Item 1716. Switch the model family for any staff role

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A producer, showrunner, unit director, worker, designer or reviewer can use either family.
> **As-built disposition: amend** — `docs/as-built/agent-registry.md` and `docs/as-built/accounts.md`.

## Delegation Context

- **Project:** Item 1716 adds one operation to choose a profile and reconcile its members. Keep the producer → showrunner → unit director → worker hierarchy.
- **Stack:** Python and shell in the Claude commands repository, native Claude and Codex clients, Herdr 0.9.5, and Nix on Linux and Darwin.
- **Layout:** Most items use the Claude commands repository. Only Phase 6 uses the Nix repository at `/etc/nixos`. Its two file paths are relative to that root.
- **Key files:** The inventory below gives the source entry points. Each Work Order gives its exact write set. Installed hook and skill files come from their tracked source.
- **Test lanes:** The Python modules keep their tests beside the source. The Nix package keeps upstream Rust tests in its patch. Neither repository has a separate test lane for these changes.
- **Build, test and lint:** Run the affected gate from the phase checkout after committing the candidate. It checks a separate copy. Run the named focused test in that copy. Use the repository interpreter. See `scripts/direct/verify.sh:1062`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Nix checks:** From the Phase 6 checkout, run `nix eval --raw .#nixosConfigurations.natedev.config.system.build.toplevel.drvPath` and `nix eval --raw .#darwinConfigurations.MacBook-Pro.config.system.build.toplevel.drvPath`. Build and probe each target on its host. See `/etc/nixos/README.md:56–90`.
- **Invariants:** Keep the staff ID, hierarchy, job, checkout, authorized work, holder and reviewer independence. Preserve the existing immediate hand move and restart of unfinished work. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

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
design_reviewer=codex:astra:xhigh
```

The last two keys use the provisional names in the approved example. Confirm their spelling before publication. Role defaults and named exceptions use the same triple. A worker exception uses its stable staff ID. Preserve model catalogs, aliases, compact windows and CLI choices. Use the named member’s row before its default.

**Unit names.** Keep `unit.NAME` for a globally unique unit, including a first launch. For namesakes, use the existing `SHOWRUNNER/UNIT` address as the instance name. For example, `unit.east/duplicate` and `unit.west/duplicate` select different members. A member selector can use the qualified path or staff ID. Both resolve to the same owner and key. Use the immediate showrunner and unit names from the staff snapshot. Encode each name separately, then join parent and unit with one literal slash. See `scripts/production/staff.py:1039,1747–1752,2403` and `scripts/lib/registry_rows.py:35–46`.

**Name encoding.** Use the name’s UTF-8 bytes. Copy ASCII letters, digits, hyphens and underscores. Encode every other byte as `%HH` with uppercase hexadecimal digits. Preserve case and Unicode spelling. Split the role prefix and qualified path before decoding each component once. Reject malformed or noncanonical keys. Compare encoded keys for equality. Decode names for display. For example, `ops#1=on` gives `showrunner.ops%231%3Don` and `unit.ops%231%3Don/duplicate`. The literal name `ops%231` gives `ops%25231`.

Try the qualified key first, then a unique bare key, then the unit default. Before a second namesake enrolls, rekey the existing bare override to its proven owner. Use that owner’s staff ID, parent, row value and enrollment revision as preconditions. A pre-existing ambiguous bare row cannot identify its owner. Report both staff IDs and their qualified paths. Preserve the row until the operator assigns its value to the intended qualified key. Rename and transfer move the affected qualified keys under the same operation. Never collapse a qualified row just because a namesake leaves.

**Operator contract.** Use `agents set-model units sol high` for a group. Accept a unique name, qualified path or staff ID with `--member`. Resolve the name to its staff ID before preview. Use `--dry-run` for the same preview as Accounts. The target selects an account, sets a profile, does both, or deletes one member override. Use `agents set-model units --member STAFF_ID --remove-override` for deletion. Both interfaces pass scope, target and request ID to `preview_move`. Both submit through `apply_move` with the preview ID and request ID. For `remove_override`, publish the selected key’s absence. Show the inherited source and triple, including after later default changes. Return each member’s actual profile, desired profile, account, eligibility, reason, revision and operation ID. Keep pending until the destination proves the selected state. A held member waits for its holder’s next authorized assignment.

**Inventory.** File references below use the Claude repository unless a host or package is named. The previous scan checked 2,960 files and found 1,493 candidates. Its line anchors use revision `6099578c78`. The inventory uses main at `be077818d3`. Local and remote main lacked the built footer at that revision. For release, enumerate all configured routes and follow resolver callers, including pages without family literals.

| Phase | Source location and behavior |
|---|---|
| 1, 5, 9 | Registry and publication. `scripts/lib/models_registry.py:199,264,587–645,700–749`, `scripts/lib/registry_rows.py:35–46,68,132`, `scripts/lib/conf_fixture.py:629`, `config/models.conf:10–116`, `config/cli.conf:1–23`. |
| 1, 5, 11 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 1, 5 | Key encoding and parent changes. `scripts/production/staff.py:1318,1747–1752,2989–3032,3140–3150`, `scripts/agents/shutdown.py:4018–4024`, `scripts/production/transfer_unit.py:27–55`, `scripts/production/test_transfer_unit.py:92–139`. Demotion and restoration use `scripts/production/demote_showrunner.py:57–74,220–223,285–287,357–364`. |
| 1, 9 | Migration of both configuration files. `scripts/lib/models_registry.py:271–286,530–567`, `scripts/lib/waiting_rows.py:549–577,723–731,862–934`, `scripts/agents/test_models_conf_publish.py:243–273`, `scripts/cli_agent/cli_agent.sh:18–46`. |
| 4, 9, 10 | New unit selection. `scripts/production/add_unit.py:513–523,1129–1130,1390–1416` checks the account before resolving the profile. `scripts/accounts/accounts.py:2506–2516,2656–2659` requires the configured Claude account. `scripts/agents/member_launch.py:187–200` selects the routine Codex account. |
| 2 | Role instructions. `CLAUDE.md:1,12,34`, `codex/AGENTS-messaging.md:1`, `scripts/message/install_codex_agents.py:97`, `scripts/claude_to_codex/sync.py:126,132,242`, `commands/producer/produce.md:15,215`, `commands/unit/direct.md:112,632`, `commands/unit/worker.md:66`. |
| 2 | Native events. `settings.json:111,332,403,415,448,482,509`. In `scripts/hooks/`, inspect `hook_dispatch.py:133–155`, `codex_hooks.py:118–145`, `session-start-direct-resume.py:49–66`, `session-start-pane-record.py:34`, `session-start-review-hold.py:19`, `showrunner-compaction.py:35`, and `stop-direct-continue.py:59`. |
| 2, 14 | Runtime policy. `scripts/herdr/worker_panes.py:56–60,1456,1544–1560,1752,1942`. Under the active Codex home, inspect `AGENTS.md:60`, `config.toml:3,491`, `hooks.json:3,71,138,150`, and `rules/default.rules:1`. Check the installed Herdr state hook at `hooks/herdr-agent-state.sh:3–5`. |
| 3 | Showrunner registration and timers. In `scripts/production/`, inspect `update_registration.py:906,929`, `showrunners.py:134,236,298,307,425`, and `broadcast.py:334,355`. Check `commands/showrunner/produce.md:502` and its generated `showrunner-produce/SKILL.md:515`. |
| 3, 4, 11 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 4 | First launch, clone and restart. In `scripts/agents/`, inspect `member_launch.py:89–201`, `producer_lifecycle.py:105`, `producer_transfer.py:21,73`, and `pane_record.py:259,307`. See `scripts/production/add_unit.py:522,785,883,903,1048`, `add_showrunner.py:189,229,237`, `session_labels.py:30`, and `commands/agents.md:44–79,166–178`. |
| 1, 5 | Normal CLI and ownership. `scripts/agents/shutdown.py:839–842,1062–1065,3899–3918`, `scripts/agents/set_model.py:493`, `scripts/agents/test_shutdown_cli.py:287,6185–6195`. |
| 4, 10 | Producer fork and publication. `scripts/agents/clone_session.py:226–231`, `scripts/herdr/pane_launch.py:880–899`, `scripts/agents/restart.py:964–1002`, `scripts/agents/stop_resume.py:674,2470,3942`. Unit reach uses `scripts/production/add_unit.py:435,879–884,1060–1096,1365–1367,1480–1483`. |
| 6, 11 | Herdr v0.9.5 input and protocol. `src/client/input.rs:38`, `src/client/shell.rs:70–90`, `src/protocol/wire.rs:476,580`, `src/server/client_transport.rs:1043,1196`, `src/server/pane_input.rs:187–229`, `src/app/api/panes.rs:1912,1959,2035`. The adapter uses `scripts/herdr/herdr.py:3307,3690`. |
| 6 | Deployment. In the Nix repository, inspect `modules/common/pkgs/herdr.nix:19–45`, `modules/linux/herdr.nix:14`, `modules/darwin/herdr.nix:11`, and `modules/common/herdr-skill-local.md:6–9`. Shared server procedures appear in `docs/as-built/herdr-adoption.md:12,442–445,480` in the Claude repository. |
| 7, 11 | History, retention and restart. `scripts/lib/transcripts.py:70–92`, `scripts/usage/transcript_retention.py:92–129,160`, `config/transcript_retention.conf:3–7`, `scripts/agents/catch_up.py:62,149,170,213`, `scripts/agents/stop_resume.py:164,2264`, `scripts/agents/restart.py:1368`. |
| 8, 15 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |
| 12 | Restore and replay. `config/state_backup.conf:3–16`, `scripts/backup/state_backup.py:162–175,206,384–432`, `scripts/direct/assign.sh:5`, `assign.py:806–809,832–834,1290`, `pass_record.py:1000–1046,1274–1296`, `progress_history.py:2091–2117,2185–2204`, `scripts/production/worker.py:1861–1864,1909–1924,1941–1954,4242–4249`. |
| 12 | Review artifacts. `scripts/herdr/turn_end.py:1849–1862`, `scripts/herdr/test_turn_end.py:1781,4036`, `scripts/herdr/worker_panes.py:2374–2377`, `scripts/direct/claude_worker.py:367`, `docs/direct/early_review.md:28,42–53`. |
| 13 | Berth and hierarchy. `scripts/direct/prepare_session.sh:19–33`, `scripts/direct/phase_reservation.py:253–299,322–328,352–365,409–421,675–703,985–1019,1237`, `scripts/production/merge_checkpoint.py:754,2144`, `unit_move.py:280`, `promote_showrunner.py:163`, `demote_showrunner.py:116`, `unit_effort.py:196`, `scripts/agents/reboot.py:301`. |
| 14 | Held roles and explicit review. `scripts/astra/design_roles.py:312,361,869–891,917,935–940,1041,1172,1304–1346`, `scripts/astra/astra_roles.py:135,200`, `scripts/astra/astra_review.py:38–39,130–135,189,242`, `commands/astra_review.md:7,25–33`, `config/design_roles.conf:4,9`. |
| 16, 18 | Accounts, Models, Tokens, Moves, Faults and quota. `scripts/review_links/accounts_page.py:316,374,909,1084,1262,1403,1468,1546,1884,2570,3197`, `scripts/review_links/serve.py:4246,4296`, `scripts/review_links/console.py:444,474`, `scripts/accounts/accounts.py:6502,8057`. |
| 17 | Studio, List, Org Chart, Review, questions, Changes and For you. In `scripts/review_links/`, inspect `studio_page.py:78`, `list_page.py:454,4602`, `org_chart.py:84,150`, `review_page.py:133`, `change_page.py:908,913,2556–2568`, `investigations_page.py:68`, `for_you.py:563–595`, `new_item.py:855–861,875–880`, and `serve.py:1908,3378`. |
| 17, 18 | Branches, Rebuilds, Alerts, Mockups, Placement disk, Settings and shared controls. In `scripts/review_links/`, inspect `branch_page.py:137`, `change_browser.py:203`, `alerts_page.py:226`, `images.py:356,457`, `placement_disk.py:26`, `settings_page.py:385`, `page_frame.py:67,98`, `review_submissions.py:1646,1856`, and `serve.py:184,2055,2070`. |
| 17 | AWS, Machines, Builds, Disks and usage. `config/console.conf:13–116`, `scripts/review_links/console.py:95,457–470`, `scripts/aws_target/aws_page.py:814`, `scripts/aws_target/machines_page.py:15`, `scripts/build_queue/memory_feed.py:88,363`, `scripts/disks/disks_page.py:101`, `scripts/usage/rollouts.py:134–149`, `scripts/usage/usage_report.py:40,128`, `scripts/statusline/adhoc_items.py:52`. |
| 19 | Built footer, List 2401. Implementation `d9ec590d33:scripts/statusline/codex_footer.py:75,145–175,193` reads local assignment state and renders `statusline.jq` for its MCP resource. Gate revision `5e9a6c5f43` contains that implementation. Native model proof uses `scripts/lib/session_footer.py:27,63` and `scripts/agents/set_model.py:236`. |

**Pilot acceptance.** Phase 19 owns steps 1–9. Phase 20 owns step 10.

1. Measure one native switch and one matched account move in each direction before pricing the remaining pilot.
2. Start both timers at the operator request. Stop each timer at the first verified action on the assigned work.
3. Include configuration publication, host confirmation, indexing, guarded stop, start and ownership proof. Record pane readiness separately.
4. Run at least 20 matched pairs per direction. Match role, work, host, history length and starting state.
5. Cover both hosts, remote and local history, cold and warm indexes, and busy and idle members.
6. Require median and nearest-rank p95 times to equal or beat their matched account controls in each direction.
7. Test the p90 and largest histories per direction on each host, with cold and warm indexes. Include remote cases.
8. Require each long-history trial to meet its own matched control. For 20 trials, p95 uses result 19.
9. Record failed and unproved attempts. Require ownership, permissions, receipt counts and native history reads for all six roles.
10. Compare two 24-hour windows after the functional pilot. Keep rollout limited until the acceptance gates pass.

The December 4 sample contained 37 Claude histories. Median size was 89.14 MiB, p90 was 238.69 MiB, and maximum was 1,626.66 MiB. The 33 historical account successes had a 31.9-second median and 116.1-second p95. Their timer ended at the move result. Use fresh controls with an actual work receipt. Sources include `~/.local/state/accounts/move-progress/` and `~/.claude/projects/` on natedev.

## Phases

### Phase 1 — Read both registry formats through the normal CLI  · status: todo

**Depends on:** none

Existing configurations and temporary fixtures supply both formats.

#### Work Order

**Goal:** Resolve one member from either format. Preview the selection through the public CLI.

**Spec:**

1. Expose `resolve_profile(role, name, parent, staff_id, task, snapshot)`. Return the triple, selected key, expanded model and revision. Map `impl` to `worker.implement`. Try the worker ID before the pass type. Keep held-role labels as mapping parameters.
2. Use one component encoder in `registry_rows.py` for reading, writing, lookup, removal and rename. Shell callers consume its encoded keys. Use the unit key rules in Delegation Context. Resolve one staff owner before creating the row change. Include the parent and enrollment revision for a new unit without a staff ID. Reject an ambiguous bare name without writing.
3. Read the installed format and the approved format in isolated fixtures. Adapt shell, CLI, launch, quota and Accounts readers. Bind both configuration files to one launch snapshot, including child processes. Read CLI family, model, effort and service tier from that snapshot. Preserve alias, native effort, CLI choice, compact window and service-tier behavior. Keep the installed configuration intact during this phase.
4. Provide a conditional row-edit API for named settings and deletion. Accept a prospective unit address comprising its verified parent and unclaimed name before its staff ID exists. Bind it to the launch intent. Check expected value or absence, fallbacks, alias, catalog and ownership revision. Reuse the registry lock and publication receipts. Test it against temporary repositories.
5. Add `--member NAME_OR_ID` and `--dry-run` to the `set-model` subparser in `shutdown.py:839–842`. Forward both to `set_model.run` at `shutdown.py:1062–1065`. Preserve `ROLE MODEL [EFFORT]` and its existing defaults. Accept a qualified unit path as a member reference. Parse `--remove-override` only with a member and without a model or effort. Forward the explicit removal action.
6. Run `agents set-model units sol high --member STAFF_ID --dry-run` through the actual command. Report the owner, selected key and proposed change. Dry-run performs zero writes, publications, native actions or sends. Keep the existing command operational while the installed registry uses the old format.

**Files:**

- `scripts/lib/models_registry.py` — impl owns compatibility, owner selection and row preconditions.
- `scripts/lib/registry_rows.py` — impl owns typed role rows.
- `scripts/lib/conf_fixture.py` — impl owns shared legacy and current configuration fixtures.
- `scripts/agents/models_config.sh` — impl owns compatible shell resolver.
- `scripts/agents/test_models_config.sh` — impl owns regression coverage for models config.
- `scripts/lib/test_models_registry.py` — impl owns regression coverage for models registry.
- `scripts/agents/default_models.sh` — test owns default profile command.
- `scripts/agents/set_model.py` — test owns operator entry and native model evidence.
- `scripts/agents/test_set_model.py` — test owns regression coverage for set model.
- `scripts/cli_agent/cli_agent.sh` — test owns CLI-specific choices.
- `scripts/whoami/quota_alert.py` — test owns quota profile lookup.
- `scripts/accounts/accounts.py` — test owns account and profile selection.
- `commands/default_models.md` — test owns default command examples.
- `commands/set_model.md` — test owns group and member usage.
- `scripts/agents/shutdown.py` — test owns the public parser and forwarding call.
- `scripts/agents/test_shutdown_cli.py` — test owns the normal CLI tests.
- `commands/agents.md` — test owns CLI usage and help.

**Workers:** 2 writers

- `impl` — hub: `scripts/lib/models_registry.py`. Own the files marked impl for the registry and shell reader.
- `test` — opens as impl. Own the files marked test for the CLI and its consumers.

**Constraints from prior phases:** None.

**Acceptance gate:** Exercise plain, member-only, dry-run-only and combined invocations through the normal parser. Check forwarded values, deletion syntax and persisted effects in isolated environments. Set one of two same-named units by ID. Resolve both next-launch profiles from a fresh snapshot. Require the other unit to retain its prior effective profile. Compare old and new format resolution. Round-trip `#`, `=`, `%`, dots, spaces and Unicode through Python and shell. Verify distinct raw names yield distinct keys. Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.agents.test_set_model scripts.lib.test_models_registry` and the affected gate.

### Phase 2 — Load role instructions, hooks and permissions  · status: todo

**Depends on:** none

Recorded native events exercise role rules without a launcher or registry change.

#### Work Order

**Goal:** Give each family the required instructions and permissions at start, resume and compaction.

**Spec:**

1. Generate installed skills from their command sources. Enumerate all maintained commands and generated skills. Compare required imports, arguments, tool names and opening instructions. Build each environment from the selected account home. Preserve producer jobs and director, style and merge instructions.
2. Replay start, compact, prompt and stop events from each native client. Restore role instructions, pane evidence, pause, hold, keep-workers and stop behavior. Verify hook trust on both hosts. Enforce existing shell, edit, Git, push, build, checkpoint and scratch policies. A reviewer can only read. A designer can edit only its bound outputs. Missing native enforcement prevents admission.
3. Use the existing installer and account-scoped generation for deployed copies. Include inherited configuration and tool access in the capability report used at launch.

**Files:**

- `CLAUDE.md` — impl owns shared role instructions.
- `codex/AGENTS-messaging.md` — impl owns source for installed Codex instructions.
- `settings.json` — impl owns native hook registration.
- `scripts/hooks/hook_dispatch.py` — impl owns role-qualified event dispatch.
- `scripts/hooks/codex_hooks.py` — impl owns Codex event installation and trust.
- `scripts/hooks/session-start-direct-resume.py` — impl owns native events and hook trust.
- `scripts/hooks/session-start-pane-record.py` — impl owns native events and hook trust.
- `scripts/hooks/session-start-review-hold.py` — impl owns native events and hook trust.
- `scripts/hooks/showrunner-compaction.py` — impl owns native events and hook trust.
- `scripts/hooks/stop-direct-continue.py` — impl owns native events and hook trust.
- `scripts/hooks/test_codex_hooks.py` — impl owns regression coverage for codex hooks.
- `scripts/claude_to_codex/sync.py` — test owns generated skill parity.
- `scripts/message/install_codex_agents.py` — test owns account-scoped installation.
- `scripts/herdr/worker_panes.py` — test owns native tool and role policies.
- `commands/producer/produce.md` — test owns role openings, skill generation and worker permissions.
- `commands/unit/direct.md` — test owns role openings, skill generation and worker permissions.
- `commands/unit/worker.md` — test owns role openings, skill generation and worker permissions.

**Workers:** 2 writers

- `impl` — hub: `CLAUDE.md`. Own the files marked impl for native events and hook trust.
- `test` — opens as impl. Own the files marked test for role openings, skill generation and worker permissions.

**Constraints from prior phases:** None.

**Acceptance gate:** Verify each required reload, allowed action and denied action with native events for each family. Compare generated instructions with their sources. Run `./scripts/lib/py -m unittest scripts.hooks.test_codex_hooks` and the affected gate.

### Phase 3 — Route results and notices by staff identity  · status: todo

**Depends on:** none

Existing staff rows and native event fixtures supply identities for both families.

#### Work Order

**Goal:** Deliver worker results and parent notices exactly once to the current director.

**Spec:**

1. Resolve staff ID, family, native address, owner generation, host and parent from the durable staff record. Native addresses stay bound to their original sessions. Use conditional owner updates. Record delivery IDs before acknowledgment. A late result retains its dispatch and reaches the current parent once.
2. Register a Codex showrunner without a Claude environment variable. Route legacy scheduled notices through the staff ID. Make local and peer rosters, broadcast, watchdog and stall checks follow the current owner. Distinguish a fence, missing proof and a stopped session. A missing host cannot authorize a second owner.

**Files:**

- `scripts/production/staff.py` — impl owns staff identity and conditional owner publication.
- `scripts/production/session_staff.py` — impl owns resolve an active staff owner.
- `scripts/production/showrunners.py` — impl owns showrunner reach.
- `scripts/production/update_registration.py` — impl owns native staff registration.
- `scripts/production/live_units.py` — impl owns director discovery.
- `scripts/production/session_pane.py` — impl owns owner-to-pane resolution.
- `scripts/production/test_session_staff.py` — impl owns regression coverage for session staff.
- `scripts/production/test_update_registration.py` — impl owns regression coverage for update registration.
- `commands/showrunner/produce.md` — impl owns staff registration and local identity.
- `scripts/message/roster.py` — test owns visible owner addresses.
- `scripts/message/send.py` — test owns generation-qualified delivery.
- `scripts/production/broadcast.py` — test owns role-group delivery.
- `scripts/production/stall_watch.py` — test owns stall detection during transfer.
- `scripts/accounts/unit_watchdog.py` — test owns director recovery by verified ownership.
- `scripts/herdr/turn_end.py` — test owns result and stage delivery evidence.
- `scripts/accounts/test_unit_watchdog.py` — test owns regression coverage for unit watchdog.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/staff.py`. Own the files marked impl for staff registration and local identity.
- `test` — opens as impl. Own the files marked test for routing, delivery and recovery.

**Constraints from prior phases:** None.

**Acceptance gate:** Deliver one worker result, one scheduled notice and one broadcast across both hosts. Repeat delivery after an owner change. Check missing reach and stale addresses. Run `./scripts/lib/py -m unittest scripts.production.test_session_staff scripts.production.test_update_registration scripts.accounts.test_unit_watchdog` and the affected gate.

### Phase 4 — Resolve native starts, clones and pane publication  · status: todo

**Depends on:** Phase 1, Phase 2, Phase 3

1 supplies the named profile. 2 supplies permissions. 3 supplies durable owner and result routing.

#### Work Order

**Goal:** Launch and publish the same named owner under one verified profile.

**Spec:**

1. Resolve the prospective parent, name and target profile before selecting an account in `add_unit.py`. Accept a configured profile or an authorized candidate row in memory. Check the account family, numbered label, login, launch home and profile support without writes. Use the existing units account checks for Claude. For the pilot, require its authorized Codex label and check its native home. Use `numbered_account_label` and `check_codex_target(..., repair=False)`. Keep the existing `accounts.check(label)` call before saving the intent, because `check_codex_target` can return the numbered home when its stored login differs from the account note. See `scripts/accounts/accounts.py:2656–2659,4551–4572`.
2. After validation, bind the member, parent, job, checkout, account, effective profile and registry revision in a durable launch intent. Reuse it on retry. Pass the prospective parent and name to `director_agent`. Before enrollment, match the published row to the intent. Reject a changed account, enrollment or owner. Make the native launcher and `member_launch.configured_launch` use the bound account for this start. Verify the actual account at the native process. See `scripts/accounts/accounts.py:1969–2000`.
3. Pass the source producer’s name and staff ID from `clone_session.py:226–231` to the resolver. Keep the native fork on the source account and family. Keep its original job separate. Bind the fork receipt to both owners. Never copy a source override into the clone’s configuration. Preserve the fresh clone’s own desired row or inherited default for later reconciliation.
4. Pass the bound owner, effective triple and frozen revision into `pane_launch.py:880–899`. Verify the native account, ID, process lifetime, pane, model and effort. For a native fork, use its verified fork receipt. Reject a stale owner or changed process before publishing. Use the correct member binding on resume, restart and transfer.
5. Before enrolling a second unit with the same bare name, preserve the existing owner’s bare override under its qualified key. Use the row transaction and enrollment revision. Recheck both under the claim. On conflict, keep the new enrollment pending. Never give the newcomer another member’s profile. Start both namesakes through the normal unit launcher and compare their actual profiles.
6. Test child showrunners, ordinary units, standby, style and merge units with fixture configurations. Preserve the existing Claude bridge and Code Mode behavior. Verify a failed bridge check prevents staff owner publication. Phase 10 handles a live pilot after Nate chooses its reach requirement.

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

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/member_launch.py`. Own the launch intent, native fork and producer lifecycle files marked impl.
- `test` — opens as impl. Own the parent launch, pane publication and admission files marked test.

**Constraints from prior phases:** Use Phase 1’s owner key, Phase 2’s permission report and Phase 3’s verified address.

**Acceptance gate:** Set the default producer to Claude and a named producer to Codex. Launch, publish, clone and resume through their normal entries. Observe one Codex fork and its own staff ID. Verify the expected native owner and an unrelated producer’s default. Check a preconfigured clone and a clone that inherits its default. Repeat with the families reversed. In a launch fixture, keep the Claude units account configured. Launch a named Codex unit on a different numbered Codex account. Verify its native home. Refuse a wrong-family account before any write or native start. Run `./scripts/lib/py -m unittest scripts.agents.test_clone_session scripts.herdr.test_pane_launch scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.agents.test_member_launch scripts.production.test_add_showrunner` and the affected gate.

### Phase 5 — Keep named profiles through rename and transfer  · status: todo

**Depends on:** Phase 1, Phase 3

1 supplies the encoded row writer and public CLI. 3 supplies generation checks and owns the preceding changes to `staff.py`.

#### Work Order

**Goal:** Keep a member’s explicit profile when its name or parent changes.

**Spec:**

1. Resolve old and new keys from staff IDs, parents and unencoded names. Use Phase 1’s component encoder. Check destination ownership and row absence before either write. Preserve worker ID keys and inherited defaults.
2. Extend the existing rename transaction. Rename a showrunner row and its qualified child keys in the same registry publication. Use the normal `agents rename OLD NEW` command. Preserve existing rename eligibility and unrelated namesakes.
3. Protect local and peer reparenting in the authoritative `staff.move` transaction. Make `transfer_unit.py apply` and `verify` recover the same operation. In `staff.change_director`, enumerate the director and every child director that changes parent from one owner snapshot. Include retained units when the showrunner has no override. Preserve the existing demotion eligibility checks and worker parents.
4. Before either store changes, journal the operation ID and expected staff and registry revisions. For each affected ID, save its generation, old and new role, parent, encoded keys, and exact row values or absence. Validate every destination and the full child set before publication. Use the existing staff write alone when the full set requires no registry edit.
5. Fence profile reads and conflicting writes for all affected IDs and keys. Return pending for those reads. Publish all row moves in one conditional commit. Record that commit. Apply the saved staff changes in one conditional transaction. Release the fence only when both stores agree for every member. Keep network waits outside filesystem locks.
6. Recover an open receipt before name lookup, an already-moved check, a transfer notice or tab placement. Use the existing keyed notice once. On collision or conflicting edit, preserve the operator’s rows and report the affected IDs.
7. Link the demotion journal to the owner receipt before conversion. On restore, use the saved member set and exact inverse changes, including absent overrides. Complete or recover one inverse transaction before relaunch. Replace the separate per-child restore loop. Check the recorded post-demotion state before reversing it. Preserve later edits on conflict. For an older journal, recover only from proven staff IDs and row ownership.
8. Run `agents rename 'ops#1=on' 'ops=2#on'`. Verify the old encoded showrunner and child keys disappear on disk. Resolve the new keys in a fresh process. Keep a literal percent-escape namesake separate.
9. Interrupt `transfer_unit.py apply GIVING UNIT RECEIVING` after registry publication and after the parent write. Retry through `apply` and `verify`. Require the new parent key, original triple, one live unit and one notice. Prove the next launch follows the destination row. Test a destination collision, a foreign namesake and the existing parent-only case.
10. Demote a showrunner with no override and two eligible retired units with different qualified triples. Use the normal demotion command. In the restore case, fail the unit restart and run the printed restore command. In each direction, interrupt after registry publication and after the staff write, before receipt completion. Check pending reads before recovery. Retry twice. From a fresh process, resolve both children by staff ID. Require the expected parents, original triples and no stale keys. Preserve a foreign namesake and the workers’ parents. Reject a collision on the second child before moving either child.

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

**Constraints from prior phases:** Use Phase 1’s conditional encoded-row edit and Phase 3’s verified owner generation. Preserve the existing keyed notice and running unit.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.production.test_transfer_unit scripts.production.test_demote_showrunner` and the affected gate. Require each saved triple under its expected key after each retry. Verify both retained children after demotion and restoration. Check zero stale rows, unchanged neighbors and one transfer notice. Test named and inherited units, worker ID keys and a refused producer rename. A failed rename must preserve the original profile.

### Phase 6 — Guard terminal input in Herdr  · status: todo

**Depends on:** none

The native protocol and its package have a separate repository and test entry.

#### Work Order

**Goal:** Stop a live native session only when every writer can preserve the user’s input.

**Spec:**

1. Use the Nix repository for this item. Patch Herdr v0.9.5 client input, wire protocol and server pane writes. Acknowledge client ID, terminal, generation and last input sequence. Drain prior input before acknowledgment. Include new attachments, paste, keys, remote APIs and raw writes. Serialize the stop at the pane writer.
2. Bind the stop to the terminal, process lifetime and settled composer. A draft, menu, unknown client, missing acknowledgment or bypass keeps the source running. If input wins, preserve the source draft. If stop wins, retain later input privately across reconnects. Return an unsent draft. Never submit retained Enter or paste.
3. Evaluate the Linux and Darwin outputs. Check each revision with rebuild-ready. Obtain Nate’s upgrade window before changing either shared server. Use its documented rebuild procedure. Installation alone cannot prove the running protocol. Use the package allowances under Build resources.

**Files:**

- `modules/common/pkgs/herdr-switch-input.patch` — impl owns new upstream patch and guard tests.
- `modules/common/pkgs/herdr.nix` — test owns apply the patch on both targets.

**Workers:** 2 writers

- `impl` — hub: `modules/common/pkgs/herdr-switch-input.patch`. Own the files marked impl for client, wire, server and upstream regression tests in the new patch.
- `test` — opens as impl. Own the files marked test for package integration, target evaluation and attached-client checks.

**Constraints from prior phases:** None.

**Acceptance gate:** Run both Nix evaluations in Delegation Context. On each upgraded host, attach with herdr session attach agents. Use a disposable tab. Type before and after stop commitment. Repeat with paste, Enter, a second attachment and an old client. Verify one owner, intact input and zero unintended submissions. Obtain the same approval for any shared-server rollback.

### Phase 7 — Read and retain full cross-family history  · status: todo

**Depends on:** none

Native transcript formats and retention locks already exist.

#### Work Order

**Goal:** Read any prior transcript page through either native client after a restart or reverse switch.

**Spec:**

1. Index immutable extents by host, family, native ID, offset and digest. Link predecessor manifests. Index a growing prefix while the source runs. Seal the tail after stop. Cover tool bodies, long lines, attachments or references, compaction and unknown records. Record torn or missing required bytes and block success.
2. Expose an immutable file view with page paths and original byte offsets. Stage remote pages on the destination through the existing host transport. Scope reuse by access and digest. Complete remote staging before a restricted reviewer starts. Verify first, middle and final pages with native Read. Save reader offsets outside its files. Distinguish pages staged from pages requested.
3. Supply a takeover packet with verified work, receipts and relevant passages. Work can resume after ownership and readability proof. Keep the whole transcript available without requiring one full model read. Keep ordinary catch-up and dispatch behavior.
4. Retain all predecessors while any recoverable switch, member or held role refers to them. Save the reference before replacement. Recheck the final reference under the cleanup lock. Support compressed history and explicit user deletion. Report a gap when deletion removes required bytes.

**Files:**

- `scripts/lib/transcripts.py` — impl owns history index, pages and immutable view.
- `scripts/agents/catch_up.py` — impl owns resume packet and native read access.
- `scripts/lib/test_transcripts.py` — impl owns regression coverage for transcripts.
- `scripts/usage/transcript_retention.py` — test owns lineage references under cleanup lock.
- `config/transcript_retention.conf` — test owns lineage retention settings.
- `scripts/usage/test_transcript_retention.py` — test owns regression coverage for transcript retention.

**Workers:** 2 writers

- `impl` — hub: `scripts/lib/transcripts.py`. Own the files marked impl for manifest, indexing and native read view.
- `test` — opens as impl. Own the files marked test for retention references and cleanup.

**Constraints from prior phases:** None.

**Acceptance gate:** Read the oldest, middle and final records with Read, Grep and Glob after compaction and restart. Reverse on day 61. Test shared ancestry, retirement, compression, torn bytes and remote access. Run `./scripts/lib/py -m unittest scripts.usage.test_transcript_retention scripts.lib.test_transcripts` and the affected gate.

### Phase 8 — Fence account moves and retain family pins  · status: todo

**Depends on:** none

Existing native account identities support standalone claim and pin tests.

#### Work Order

**Goal:** Give each member one recoverable move claim and one account pin per family.

**Spec:**

1. Rekey member_pins[staff_id][family] under the existing group lock. Save group, selection revision and numbered account. Parse legacy flat pins by account family. Validate the saved group and revision. Migrate on the next locked write. Update peer readers before enabling writers.
2. Clearing the default Codex pool clears only its pin. Preserve a Claude pin during a Codex move. Invalidate only the pin whose selection changed. Recheck capacity on admission.
3. Store one admitted operation, frozen revision, generation and latest pending revision per member. Supersede only an unadmitted request. Admit with compare-and-swap. Preserve the claim after a crash. Release filesystem locks during remote waits. Compare operation and generation on return. Test against the existing account flow and a fixture destination adapter.

**Files:**

- `scripts/accounts/moves.py` — impl owns family pins and admitted claims.
- `scripts/accounts/test_moves.py` — impl owns regression coverage for moves.
- `scripts/accounts/role_map.py` — test owns compatible role placement.
- `scripts/agents/member_account.py` — test owns member-scoped selection.
- `scripts/accounts/test_role_map.py` — test owns regression coverage for role map.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/moves.py`. Own the files marked impl for move claims and pin persistence.
- `test` — opens as impl. Own the files marked test for family routing and account lookup.

**Constraints from prior phases:** None.

**Acceptance gate:** Race two requests with a group edit. Restart at each claim boundary. Round-trip Claude through the default Codex pool. Verify at most one admitted owner and the correct numbered account. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map` and the affected gate.

### Phase 9 — Publish the approved role configuration  · status: todo

**Depends on:** Phase 4, Phase 5

4 supplies named launch and clone readers. 5 protects named rows during rename and normal parent transfer. Both consume the compatibility reader from 1.

#### Work Order

**Goal:** Publish the role and CLI configurations together in one recoverable revision.

**Spec:**

1. Use the two held-role keys Nate selects. Write all six roles under the single approved section. Keep catalogs, compact windows and unrelated settings. Move CLI-only choices into `config/cli.conf`. Preserve existing effective values. Do not install example members.
2. Verify compatible readers, named launch, rename and transfer protection on both hosts. Compare effective values for all roles, worker passes, existing exceptions and CLI tasks. Keep the ordinary unit default. Phase 10 publishes only its authorized pilot exception.
3. Build both candidate files against the same base commit. Move CLI family choices, including task overrides, before removing the old assignments. Preserve CLI models, efforts, service tiers, unrelated drafts and staged files. Dry-run reports both diffs and effective selections.
4. Extend the private-index commit path at `models_registry.py:557–567` for this migration. Stage only the intended changes in `config/models.conf` and `config/cli.conf`. Write one tree and one commit. Publish one conditional branch update. Keep ordinary single-file saves on their existing path.
5. Journal the migration ID, parent, two before hashes, two candidate blob IDs and target commit. A lost push acknowledgment triggers a remote tree check. If the recorded migration commit is in the remote history, verify its two blobs and finish the same operation. If the tip advanced, check preconditions for both files before retrying. Preserve concurrent edits or return a conflict.
6. Reconcile both paths under the shared checkout lock and recovery marker. Readers use the last complete pair until the new pair is ready. Verify both blobs, the revision and effective CLI selections on each host. An incomplete peer keeps cross-host admission pending.
7. Use a legacy fixture with different families for interactive and merge tasks. Interrupt before publication, after remote acceptance and between the two local file writes. From a fresh process, run `cli_agent.sh` and `cli_agent.sh merge_branch` with fixture native executables. Record the selected family and arguments before and after retry. Require the old or new complete pair and one migration commit.

**Files:**

- `config/models.conf` — impl owns the final role table.
- `config/cli.conf` — impl owns non-role CLI choices.
- `scripts/lib/models_registry.py` — impl owns migration and conditional publication.
- `scripts/lib/waiting_rows.py` — impl owns reconciliation and recovery for both paths.
- `scripts/lib/test_waiting_rows.py` — test owns interrupted checkout regression cases.
- `scripts/lib/test_models_registry.py` — test owns migration equivalence and idempotence.
- `scripts/agents/test_models_conf_publish.py` — test owns publication, conflict and peer fixtures.

**Workers:** 2 writers

- `impl` — hub: `config/models.conf`. Own the configuration and migration implementation.
- `test` — opens as impl. Own the reader, publication and checkout recovery suites.

**Constraints from prior phases:** Phases 1, 4 and 5 already consume the approved structure. Use Phase 1’s compare-and-swap API and Phase 5’s rename and transfer protection.

**Pending decision: Which two keys identify the held designer and reviewer?**

Actual problem:
The registry migration must publish durable key names. The approved List 2399 example labels both names provisional.

What exists now:
- The example uses `designer` and `design_reviewer`. Phase 1 can test either spelling through its mapping.

What should change:
- Publish the selected pair in one mapping and one role section.

Recommendation:
Use `designer` and `design_reviewer` from the approved example. Wait for Nate’s choice before dispatching this publication item.

**Acceptance gate:** Prove the remote tree contains both changed blobs in the same commit. Retry twice without another migration commit. Require the normal CLI to select the expected family, model, effort and tier at each interruption. Run `./scripts/lib/py -m unittest scripts.lib.test_models_registry scripts.agents.test_models_conf_publish scripts.lib.test_waiting_rows` and the affected gate.

### Phase 10 — Prove the first live Codex unit  · status: todo

**Depends on:** Phase 9

9 supplies the deployed role defaults and compatible reader. Its migration preserves the existing unit default. This phase publishes the pilot exception.

#### Work Order

**Goal:** Return one ordinary worker result to its parent from a real, newly started Codex unit.

**Spec:**

1. Use Nate’s approved pilot name, parent, reach mode and explicit Codex account. Confirm the parent’s staff ID, name availability and baseline unit default. Record a separate control unit that inherits Claude.
2. Add `--profile FAMILY:MODEL:EFFORT` to `add_unit.py` for a new unit. Keep `--model` scoped to resume. With no `--profile`, use ordinary configured selection. Reject a conflicting member or override before writing.
3. Run `add_unit.py --production PARENT UNIT --standby --profile codex:astra:xhigh --account ACCOUNT`. Resolve the prospective named profile from the candidate row in memory. Validate the explicit account against that family, the approved label and the launch host before saving the intent. Use Phase 4’s read-only account checks. Require the account to support the selected model and effort.
4. Reserve the parent and name in the validated launch intent. Save the encoded key, target triple and expected absence. Publish only that row with Phase 1’s conditional writer. For example, parent `east` and name `rolecfg-pilot` give `unit.east/rolecfg-pilot=codex:astra:xhigh`.
5. Require the host’s receipt for the published revision. Resolve the published row in `director_agent` before enrollment. Match parent, name, key, expanded profile and account to the intent. Reuse the intent and its publication on retry. A stale host or competing enrollment prevents the staff write.
6. Prove the native Codex owner, account, model, effort and checkout. Check the approved reach. Save that reach for retries. Require bridge evidence when the pilot needs it. Preserve ordinary standby and Code Mode behavior.
7. After standby is ready, have its parent send one authorized task with a stable assignment ID to the verified unit. Have the director dispatch one ordinary worker through `scripts/direct/assign.sh`. Record the parent assignment ID with the worker dispatch ID. Include the parent assignment ID in the task and the worker’s result. Match both IDs before the parent accepts the result. See `scripts/production/add_unit.py:788–795` and `commands/unit/direct.md:122–142`.
8. In the fixture, keep the Claude units account configured. Select a valid Codex pilot account distinct from the routine pool. Start both units and verify their native accounts and profiles. From a clean fixture, try a Claude account, an unauthorized Codex label, and the approved label with a different stored login, separately. Require zero writes to configuration, launch intent, staff, worktree or account state. Require zero native starts on refusal.
9. Interrupt after configuration publication and before enrollment. Separately, interrupt after worker acceptance and before parent acknowledgment. Retry using the saved IDs and receipts. Reject a result with either ID changed. Require one pilot row, one owner, one parent assignment, one worker dispatch and one matching result at the parent.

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

**Constraints from prior phases:** Use Phase 9’s effective baseline, Phase 1’s conditional writer and Phase 4’s prospective launch intent. The pilot uses an explicit account independently of the routine director pool decision. Existing bridge checks are at `add_unit.py:879–884,1060–1096,1480–1483`.

**Pending decision: What reach must the first live Codex unit prove?**

Actual problem:
The ordinary standby launch requests Claude Remote Control and waits for its bridge. An available Codex account cannot satisfy this requirement.

What exists now:
- Code Mode explicitly suppresses Remote Control and changes restart behavior. The standard standby path requires a bridge.

What should change:
- Record the permitted reach for one named Codex pilot. Preserve the ordinary standby requirement for other units.

Recommendation:
Authorize console, roster and parent reach for this pilot only. Otherwise retain the bridge prerequisite until the destination can prove it.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.production.test_add_unit_rerun` and the affected gate. Before enrollment, verify the published pilot key and the control unit’s inherited Claude setting. Require a real Codex launch receipt for the approved account and reach. Match the parent assignment ID and worker dispatch ID to one accepted result after retry. Time the run from pilot setup to parent acceptance.

### Phase 11 — Perform one recoverable live switch  · status: todo

**Depends on:** Phase 4, Phase 5, Phase 6, Phase 7, Phase 8

4 supplies the native launch adapter. 5 supplies the parent-change fence and owns the preceding `staff.py` change. 6 guards the stop. 7 supplies complete history. 8 supplies the exclusive claim.

#### Work Order

**Goal:** Change a busy or idle member’s family through one recoverable operator action.

**Spec:**

1. Expose preview_move(scope, target, request_id) and apply_move(preview_id, request_id) for the CLI and console. Support an account move, a profile change, both together, or `remove_override` for one named member. Return each member’s before, desired, observed, eligibility, reason, revision and operation ID. Validate the preview against current staff and account state. Preserve existing same-family account and live model changes.
2. Confirm the published profile at the destination. Recheck the profile, member generation and claim immediately before stopping the source. Verify capacity, history access, role permissions and protected input before source stop. Journal the work, receipts, holds, notices, original owner and phase mappings under the admitted claim. Fence source authority at the guarded stop. Seal history and start or locate exactly one destination.
3. Prove its owner, permissions, history access, actual model and effort. Restore registered role-specific state before releasing work. Publish the owner with a conditional staff transaction. Reconcile work and the latest pending request. Preserve dispatch and message IDs. Consult existing build, push and acceptance receipts before issuing work.
4. After stop, finish under the admitted revision. On failure, recover the original session under a new verified generation. Prove each superseded process stopped or lost authority. Uncertain reach retains the claim. A paused or held member records a desired profile for its next authorized start. An admitted hand move interrupts immediately and restarts the last unfinished work. Enable live role classes as their recovery contracts pass.
5. Use the same preflight, export, restore and receipt checks for each role adapter. Refuse an unsupported role state before stopping its owner. Register recovery extensions before enabling their role class.
6. Preview `remove_override` by excluding the selected exact row. Return the deleted key, inherited key and effective triple. Bind the override and fallback revisions to the preview. An absent row is an idempotent result. Refuse default-row deletion and conflicting target fields.
7. Apply the conditional deletion through `RowChange` with an empty replacement. Publish the row’s absence. Preserve any account pin. Verify the destination against the inherited profile. Report pending on incomplete native proof. A changed fallback invalidates the preview. Retry without restoring the deleted row.
8. Test removal by changing the default after successful deletion. Resolve the next launch from the new default. Verify an unrelated member’s override survives. Use the same controller from the public CLI and Accounts.

**Files:**

- `scripts/agents/set_model.py` — impl owns operator entry and native model evidence.
- `scripts/agents/stop_resume.py` — impl owns fenced stop and recovery.
- `scripts/agents/restart.py` — impl owns restart the admitted work.
- `scripts/herdr/herdr.py` — impl owns one native guarded stop.
- `scripts/agents/test_set_model.py` — impl owns regression coverage for set model.
- `scripts/production/worker_admission.py` — test owns member admission and dispatch.
- `scripts/production/staff.py` — test owns staff identity and conditional owner publication.
- `scripts/production/test_worker_admission.py` — test owns regression coverage for worker admission.
- `scripts/production/test_staff_operation.py` — test owns regression coverage for staff operation.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/set_model.py`. Own the files marked impl for operator entry, native adapters and guarded stop.
- `test` — opens as impl. Own the files marked test for owner publication, admission and receipts.

**Constraints from prior phases:** Use Phase 4’s native adapter in committed, isolated host fixtures. Consult Phase 5’s ownership receipt before resolving a moving member. Require the negotiated Phase 6 stop, sealed Phase 7 manifest and Phase 8 claim. Phase 1 supplies the conditional writer. Test publication in paired fixture repositories. Phase 19 checks the installed revision. This item can complete against actual clients in an isolated deployment.

**Acceptance gate:** Switch an ordinary worker each way. Interrupt each journal step. Test concurrent edits, peer loss, unknown terminal, stale owner, queued revision and rollback. Require one accepted result. Run `./scripts/lib/py -m unittest scripts.agents.test_set_model scripts.production.test_worker_admission scripts.production.test_staff_operation` and the affected gate.

### Phase 12 — Restore assignments and review artifacts  · status: todo

**Depends on:** Phase 11

11 supplies the admitted operation, frozen profile and ownership fence.

#### Work Order

**Goal:** Resume an accepted or pending assignment from a verified peer backup.

**Spec:**

1. Add a switch backup profile beside the AWS selection. Export the claim, pending request, owners, frozen profiles, work order, recorder pass, stage, prompts, receipts, messages, bindings and phase mappings. Include history references and extent digests. Exclude account homes, credentials and private drafts. Copy revisions to the peer in order. Report verified recoverable revision and lag.
2. Restore outside the source tree. Fence both hosts under the claim. Compare staged records with live processes, receipts and later revisions. Import without overwriting newer evidence. Missing proof keeps dispatch fenced.
3. Key recovery by run, phase instance, staff ID, slot, pass instance_id and delivery.completion_id. Preserve original launcher arguments, delivery line, artifact paths, prompt digests and confirmed sends. Keep legacy launcher keys. Resolve retained passes under the recorder lock before starting a pane.
4. Rebind prompt_file and its launcher arguments together. Map the stage-two prompt, reply, ready, status, completion action and final diff separately. Regenerate the pending delivery.line with the saved completion marker. Preserve original bytes and original delivery evidence. Pass the saved UUID through assign.sh and --dispatch-id through worker.py assign. Require MatchedDispatch or its stage-two form before native startup.
5. When ready, archive the exact final diff with SHA-256, stage-one reply and ready state. Bind them to the pass and its <instance>-2 ID. Verify the relocated diff before publishing the relocated sentinel. A premature snapshot or damaged diff keeps stage two pending. An accepted stage sends zero times. A proven unsent stage sends once. Uncertain delivery stays fenced.

**Files:**

- `scripts/direct/assign.py` — impl owns resume the original recorder pass.
- `scripts/direct/pass_record.py` — impl owns validate saved pass and stage identity.
- `scripts/direct/progress_history.py` — impl owns transactional recorder path relocation.
- `scripts/production/worker.py` — impl owns restore the saved dispatch ID.
- `scripts/herdr/turn_end.py` — impl owns result and stage delivery evidence.
- `scripts/herdr/test_turn_end.py` — impl owns regression coverage for turn end.
- `config/state_backup.conf` — test owns distinct peer backup profile.
- `scripts/backup/state_backup.py` — test owns consistent export, restore and verification.
- `scripts/backup/test_state_backup.py` — test owns regression coverage for state backup.

**Workers:** 2 writers

- `impl` — hub: `scripts/direct/assign.py`. Own the files marked impl for recorder, hook and Herdr dispatch.
- `test` — opens as impl. Own the files marked test for backup, restore and integration fixtures.

**Constraints from prior phases:** Phase 11 fences watchers and supplies one operation and owner generation. Phase 7 requires readable predecessor extents on a surviving host.

**Acceptance gate:** Restore both native families through assign.sh after removing the original phase directory from the fixture. Use distinct partial and final diffs. Have the restricted reviewer read the delivered path. Verify the final bytes, digest and unique line. Repeat import with the watchdog active. Require original IDs, one pending send, zero accepted-stage sends and zero sends for missing or changed bytes. Run `./scripts/lib/py -m unittest scripts.backup.test_state_backup scripts.herdr.test_turn_end` and the affected gate.

### Phase 13 — Keep Berth reservations and parent operations  · status: todo

**Depends on:** Phase 11

11 supplies the transfer claim and verified destination. It already includes Phase 5’s parent and rename transactions.

#### Work Order

**Goal:** Keep each open phase’s reservation and parent authority after a live switch.

**Spec:**

1. Before source stop, enumerate recorder-open and held phases. Save phase instance, repository, checkout, original Berth key, reservation, coordination run, baseline and lifecycle. Include bare-session fallbacks and pending releases. Distinguish absent enrollment from a missing required mapping.
2. Verify all pairs. Bind the new native generation to each original key under the claim. Pass that key through CARGO_BERTH_SESSION_ID for edits, sibling checks, repair, checkpoint, merge and release. Keep the source native ID out of destination agent variables. Derive each new phase key once. Never reacquire an existing reservation. A conflict keeps all work fenced.
3. Use the Phase 5 owner transaction for transfer, promotion and demotion while reservations are open. Verify both parents’ namesakes resolve their saved profiles after recovery. Exercise rename, pause, reboot and restoration through the existing entry points. Preserve parent authority and detached work.

**Files:**

- `scripts/direct/prepare_session.sh` — impl owns export the bound Berth session key.
- `scripts/direct/phase_reservation.py` — impl owns restore all original phase reservations.
- `scripts/direct/test_phase_reservation.py` — impl owns regression coverage for phase reservation.
- `scripts/production/merge_checkpoint.py` — impl owns original reservation release.
- `scripts/production/unit_move.py` — test owns transfer parent authority.
- `scripts/production/promote_showrunner.py` — test owns promotion after transfer.
- `scripts/production/demote_showrunner.py` — test owns demotion after transfer.
- `scripts/production/unit_effort.py` — test owns apply effort to the verified owner.
- `scripts/agents/shutdown.py` — test owns member rename and lifecycle recovery.
- `scripts/agents/reboot.py` — test owns restore the original job and parent.
- `scripts/production/test_unit_move.py` — test owns regression coverage for unit move.

**Workers:** 2 writers

- `impl` — hub: `scripts/direct/prepare_session.sh`. Own the files marked impl for reservation binding and merge release.
- `test` — opens as impl. Own the files marked test for parent and lifecycle operations.

**Constraints from prior phases:** Use Phase 11’s claim and generation. Reuse Phase 5’s named-row and parent receipts during lifecycle recovery.

**Acceptance gate:** Switch with two open phases. Edit and checkpoint each. Merge and release in reverse order. Retry release. Repeat after one binding and with one pending release. Verify both original run IDs and exactly one release each. Run `./scripts/lib/py -m unittest scripts.direct.test_phase_reservation scripts.production.test_unit_move` and the affected gate.

### Phase 14 — Preserve held designer and reviewer authority  · status: todo

**Depends on:** Phase 11

11 supplies the fenced move and destination proof for the same held member.

#### Work Order

**Goal:** Move a held role with its binding, holder authority and pending messages intact.

**Spec:**

1. Preserve the document, allowed paths, reviewer restrictions, saved prompt and reply, holder, adoption fence and pending message IDs. Resolve the current holder after adoption. A peer message can queue only. Clear its ID after acceptance of the next authorized turn. A family move cannot start an idle member.
2. Generic reviews follow the selected profile. Explicit /astra_review requires codex, literal gpt-6-astra and xhigh. Pass those values through standalone launch, held resume and assignment. Under the holder claim, observe all three immediately before dispatch. The current astra alias expands to gpt-6.2-astra. Reject that mismatch.
3. Report required and observed values before delivering a prompt, creating a worker or consuming a pending ID. Let the holder correct the same member and retry. Stage the sealed transcript for the native restricted reviewer before it starts.
4. Use the selected native adapter for held starts, resume and tool restrictions. Preserve the holder’s requested output paths on both clients.

**Files:**

- `scripts/astra/design_roles.py` — impl owns held identity, adoption and authorization.
- `scripts/astra/astra_roles.py` — impl owns resolve the durable holder.
- `scripts/astra/test_design_roles.py` — impl owns regression coverage for design roles.
- `config/design_roles.conf` — impl owns held role ownership settings.
- `scripts/herdr/worker_panes.py` — impl owns native tool and role policies.
- `scripts/astra/astra_review.py` — test owns literal profile and sole reviewer.
- `scripts/astra/test_astra_review.py` — test owns regression coverage for astra review.
- `commands/astra_review.md` — test owns explicit review contract.

**Workers:** 2 writers

- `impl` — hub: `scripts/astra/design_roles.py`. Own the files marked impl for held identity, binding and adoption.
- `test` — opens as impl. Own the files marked test for exact command profile and dispatch proof.

**Constraints from prior phases:** Phase 2 enforces bound writes and read-only review. Phase 7 supplies staged pages. Phase 11 supplies the claim and native proof.

**Acceptance gate:** Try Claude, the Codex alias, wrong effort, missing evidence and a generation change. Require one reviewer and zero new turns on refusal. After correction, verify one authorized read-only turn and one acknowledgment. Run `./scripts/lib/py -m unittest scripts.astra.test_design_roles scripts.astra.test_astra_review` and the affected gate.

### Phase 15 — Recover from quota and account stops  · status: todo

**Depends on:** Phase 11

11 supplies the controller shared with the watchdog. Its ancestors publish account and staff state.

#### Work Order

**Goal:** Recover an exhausted member through the existing account policy and one move claim.

**Spec:**

1. Keep account selection, scheduled moves, numbered pins, credits-off stops and worker fallback. Try an eligible same-family move before stopping. Recheck credits, capacity and the admitted claim immediately before stop. Keep the existing authorized no-worker behavior. Record unfinished work and restart it after an admitted hand move.
2. Resolve mixed pools and role eligibility from the registry and current owner. Keep family selection manual pending Nate’s decision. A quota event cannot silently select another family. Resume a pending claim after host loss. Show pending, failed and completed members separately.

**Files:**

- `scripts/accounts/accounts.py` — impl owns account and profile selection.
- `scripts/accounts/next_moves.py` — impl owns policy and next account selection.
- `scripts/accounts/test_accounts.py` — impl owns regression coverage for accounts.
- `scripts/accounts/test_next_moves.py` — impl owns regression coverage for next moves.
- `scripts/accounts/unit_watchdog.py` — test owns director recovery by verified ownership.
- `scripts/production/codex_hard_stop.py` — test owns verify ownership before stop.
- `scripts/production/worker_capacity.py` — test owns prove eligible capacity.
- `scripts/accounts/test_unit_watchdog.py` — test owns regression coverage for unit watchdog.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/accounts.py`. Own the files marked impl for account policy, projections and moves.
- `test` — opens as impl. Own the files marked test for watchdog and stop recovery.

**Constraints from prior phases:** Use Phase 8’s family-scoped pins and Phase 11’s admitted claim. A watchdog observes Phase 3’s generation before acting.

**Acceptance gate:** Compare preview with actual recipients. Test zero weekly allowance, credits off, no capacity, a hand move, a stop race, quota refusal and unknown peer reach. Run `./scripts/lib/py -m unittest scripts.accounts.test_next_moves scripts.accounts.test_unit_watchdog scripts.accounts.test_accounts` and the affected gate.

### Phase 16 — Use one Accounts move form  · status: todo

**Depends on:** none

The fixed request contract in Delegation Context and a fixture adapter allow an independent start.

#### Work Order

**Goal:** Use the same Accounts form to preview and submit account moves and profile moves.

**Spec:**

1. Use the existing move entry and member selection on desktop and mobile. Accept an account, a family:model:effort profile, or both where valid. Use a scrollable preview for long member lists. Show actual and desired values, counts, destinations, eligibility and reasons. Show Add, Change and Remove through the same preview. Remove submits `remove_override` with the selected member. Show the inherited source and effective result. Preserve same-family destinations and accumulated move results.
2. Use one preview path and one submit action for both target types. Send scope, target and request ID through the contract in Delegation Context. Keep one operation ID per member across retries. Display the approved pending mark until native proof matches the published target. Count pending members on the role row. A saved setting, stale peer or stopped role cannot clear it.
3. Use fixture adapters for profile previews until Phase 18 connects the server. Keep the existing account submission working through the same form. Use the existing HTTP route for both target types after integration. Verify Models, Tokens, Moves, Faults, quota badges and held role counts. Use List 2400’s account baseline and revised mockup. See `~/rust/hanadocs/dwight/open-for-nate.md:5508–5515`.

**Files:**

- `scripts/review_links/accounts_page.py` — impl owns shared form, preview and pending state.
- `scripts/review_links/test_accounts_page.py` — test owns regression coverage for accounts page.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/accounts_page.py`. Own the files marked impl for shared form, preview and member rows.
- `test` — opens as impl. Own the files marked test for rendering and request fixtures.

**Constraints from prior phases:** None. Use the common request contract with fixture data.

**Acceptance gate:** Exercise both move types through the same form and submit control. Test selected, stale, pending, failed and proved members. Verify a removal changes the source to the inherited row. Change the fixture default and verify the next preview follows it. Check request IDs on retry. Run `./scripts/lib/py -m unittest scripts.review_links.test_accounts_page` and the affected gate.

### Phase 17 — Resolve console owners and attribute usage  · status: todo

**Depends on:** Phase 3

3 supplies current staff reach, delivery identity and owner generations.

#### Work Order

**Goal:** Display the correct member and deliver each console action to its current owner.

**Spec:**

1. Read owner and reach through the common staff resolver on every route in the inventory. Resolve native family and host at action time. Carry the action ID through retry. Preserve List redirects, question ownership and the deciding user.
2. Replace the Change page’s constructed Claude address. Preserve the Codex thread ID on a Mac New item submission. Forward the family-qualified caller and generation. Reject stale caller proof. Preserve author, assignee and return route. Resolve open cards again after transfer.
3. Attribute historical usage to the role at event time. Deduplicate shared transcript files. Keep host totals and provider token categories separate. Enumerate configured and server-only routes, including pages with no role keywords. Exercise common controls and the desktop and mobile layouts.

**Files:**

- `scripts/review_links/change_page.py` — impl owns deliver staff actions.
- `scripts/review_links/new_item.py` — impl owns preserve caller identity on forwarding.
- `scripts/review_links/list_page.py` — impl owns List owner actions.
- `scripts/review_links/review_submissions.py` — impl owns deliver question and review actions.
- `scripts/review_links/test_new_item.py` — impl owns regression coverage for new item.
- `scripts/review_links/test_change_page.py` — impl owns regression coverage for change page.
- `scripts/review_links/studio_page.py` — test owns resolve studio owners.
- `scripts/review_links/org_chart.py` — test owns resolve hierarchy and role labels.
- `scripts/review_links/review_page.py` — test owns resolve review owners.
- `scripts/review_links/test_org_chart.py` — test owns regression coverage for org chart.
- `scripts/usage/usage_report.py` — test owns attribute usage at event time.
- `scripts/usage/test_usage_report.py` — test owns regression coverage for usage report.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/change_page.py`. Own the files marked impl for staff actions, filing and question delivery.
- `test` — opens as impl. Own the files marked test for owner displays and historical usage.

**Constraints from prior phases:** Phase 3 resolves family, host, native reach and owner generation by staff ID. Keep native addresses scoped to their sessions.

**Acceptance gate:** Deliver and retry one staff action after a switch. File once from a Codex thread on the Mac. Verify one item, original author and current assignee. Check each inventory route and historical totals. Run `./scripts/lib/py -m unittest scripts.review_links.test_change_page scripts.review_links.test_new_item scripts.review_links.test_org_chart scripts.usage.test_usage_report` and the affected gate.

### Phase 18 — Connect the Accounts move endpoint  · status: todo

**Depends on:** Phase 11, Phase 16

11 supplies the shared controller. 16 supplies the form, its request fields and its tests.

#### Work Order

**Goal:** Submit all move actions through the normal Accounts HTTP endpoint.

**Spec:**

1. Wire preview and submit to the Phase 11 controller in `serve.py:4246,4296`. Accept account, profile, combined and explicit `remove_override` actions through the Phase 16 form. Preserve current account scheduling and clear-next-move fields.
2. Validate the action before mutation. Require a member, preview ID and original request ID for removal. Reject profile or account fields on that action. Return the inherited source, desired and actual values, revision and operation ID.
3. Use native proof to clear pending. Test a stale preview, delayed proof and retry through HTTP. Test the two-host integration in isolated deployments. Deployment to the fleet uses the published Phase 9 configuration.
4. Remove an override through HTTP. Restart the reader and verify the row is absent. Change the role default and verify the next launch inherits it. Confirm an account schedule and another member’s override survive.

**Files:**

- `scripts/review_links/serve.py` — impl owns routing and field validation.
- `scripts/review_links/console.py` — impl owns actual and desired state.
- `scripts/review_links/test_accounts_page.py` — test owns shared form and receipt assertions.
- `scripts/review_links/test_serve.py` — test owns HTTP integration regressions.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/serve.py`. Own endpoint and console integration.
- `test` — opens as impl. Own the form and HTTP regression suites.

**Constraints from prior phases:** Use the controller from Phase 11 and the shared form from Phase 16. Their request and proof fields form the integration boundary.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.review_links.test_serve scripts.review_links.test_accounts_page` and the affected gate. Exercise every target and the existing account-only submission through HTTP.

### Phase 19 — Run the six-role acceptance pilot  · status: todo

**Depends on:** Phase 10, Phase 12, Phase 13, Phase 14, Phase 15, Phase 17, Phase 18

10 proves live unit reach. 12 restores work. 13 restores reservations. 14 proves held authority. 15 handles quota. 17 proves console reach. 18 connects Accounts.

#### Work Order

**Goal:** Prove switch correctness and speed against matched account moves for all six roles.

**Spec:**

1. Verify the integration revision includes the built List 2401 footer. Exercise its read-only status resource. Compare observed native model and effort separately. Cover both families and both hosts.
2. Use the published fleet revision and Phase 10’s approved reach scope. Require independent evidence for other roles that require a bridge. Keep the pilot limited if any required reach is unavailable.
3. Run steps 1–9 of Pilot acceptance in Delegation Context. Record every matched pair, receipt, missing trial and failure. Require the median, p95 and every long-history trial to meet their matched controls.
4. Record the role, host, account, elapsed time and history size for each result. Verify the owner, full transcript, receipt count and native permissions through both the CLI and Accounts. Record the pilot result before observation starts.

**Files:**

- `scripts/production/test_role_family_pilot.py` — impl owns the new cross-role regression suite.
- `docs/as-built/agent-registry.md` — test owns the observed identity, reach and receipt evidence.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/test_role_family_pilot.py`. Own the executable regression suite.
- `test` — opens as impl. Own the documented pilot evidence and verify the live observations.

**Constraints from prior phases:** Use the proved unit, recovery, held-role, quota, console and HTTP contracts. Phase 18 integration alone cannot prove real transfers.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_role_family_pilot` and the affected gate. Complete at least 20 matched pairs per direction. Apply the six-role, speed and long-history gates in Delegation Context.

### Phase 20 — Compare the two rollout observation windows  · status: todo

**Depends on:** Phase 19

19 supplies functional acceptance and matched native measurements.

#### Work Order

**Goal:** Decide rollout eligibility from two measured 24-hour windows.

**Spec:**

1. Start observation after the functional pilot passes. Record each window’s start and end. Keep the same accepted-work basis for both windows.
2. Collect accepted work, retries, failures, quota, token categories, disk, CPU, memory and AWS charges by family and host. Use the cost sources under Daily effects.
3. Compare the two windows and publish actual results with sample sizes and gaps. Keep the rollout limited until every acceptance gate passes.

**Files:**

- `docs/as-built/accounts.md` — impl owns window measurements and measured resource changes.
- `docs/as-built/agent-registry.md` — test owns the cross-check of work receipts and resulting rollout limits.

**Workers:** 2 writers

- `impl` — hub: `docs/as-built/accounts.md`. Own the account and resource record.
- `test` — opens as impl. Own the independent receipt cross-check and rollout evidence.

**Constraints from prior phases:** Use Phase 19’s accepted native trials and receipt definitions. The two consecutive windows supply 48 elapsed hours. Report both after the second window closes.

**Acceptance gate:** Reconcile both 24-hour windows against the pilot receipts and usage totals. Record the result for each gate. Verify both as-built documents with `git diff --check`.

## Sequencing

The table supplies the proposed List titles and predecessor items. Use 1716 as the parent. Reconcile existing 2399 with the configuration and first-launch work. Use 2400 for the Accounts baseline and revised mockup. Link the implementation item to that record. Keep 2401 as a completed input. Reuse an existing item for equivalent work. Give each remaining work order its own List record. Use the Nix repository as the base for the Herdr item.

| Phase | Proposed List title | Depends on | Cost basis | Worker h | Phase elapsed h | Fixed wait h | Earliest start–finish h |
|---:|---|---|---|---:|---:|---:|---:|
| 1 | Read both registry formats through the normal CLI | — | M + 1.5F | 4.14 | 4.37 | 0 | 0.00–4.37 |
| 2 | Load role instructions, hooks and permissions | — | 5H | 2.93 | 3.49 | 0 | 0.00–3.49 |
| 3 | Route results and notices by staff identity | — | 0.5R + 0.5T | 3.74 | 3.79 | 0 | 0.00–3.79 |
| 4 | Resolve native starts, clones and pane publication | 1, 2, 3 | 0.5R + 0.5T + 1.5F | 4.64 | 5.24 | 0 | 4.37–9.61 |
| 5 | Keep named profiles through rename and transfer | 1, 3 | F + 2G | 3.93 | 5.19 | 0 | 4.37–9.56 |
| 6 | Guard terminal input in Herdr | — | H | 0.59 | 0.70 | 0 | 0.00–0.70 |
| 7 | Read and retain full cross-family history | — | D | 1.06 | 1.11 | 0 | 0.00–1.11 |
| 8 | Fence account moves and retain family pins | — | L | 8.94 | 31.70 | 0 | 0.00–31.70 |
| 9 | Publish the approved role configuration | 4, 5 | 2G | 3.33 | 4.22 | 0 | 9.61–13.83 |
| 10 | Prove the first live Codex unit | 9 | T + 1.5F | 1.87 | 2.75 | 0 | 13.83–16.59 |
| 11 | Perform one recoverable live switch | 4, 5, 6, 7, 8 | G + D | 2.73 | 3.22 | 0 | 31.70–34.92 |
| 12 | Restore assignments and review artifacts | 11 | D | 1.06 | 1.11 | 0 | 34.92–36.03 |
| 13 | Keep Berth reservations and parent operations | 11 | B | 8.23 | 8.08 | 0 | 34.92–43.00 |
| 14 | Preserve held designer and reviewer authority | 11 | T + F | 1.57 | 2.26 | 0 | 34.92–37.18 |
| 15 | Recover from quota and account stops | 11 | G | 1.66 | 2.11 | 0 | 34.92–37.03 |
| 16 | Use one Accounts move form | — | M | 3.24 | 2.91 | 0 | 0.00–2.91 |
| 17 | Resolve console owners and attribute usage | 3 | V | 7.24 | 6.97 | 0 | 3.79–10.76 |
| 18 | Connect the Accounts move endpoint | 11, 16 | T | 0.97 | 1.29 | 0 | 34.92–36.21 |
| 19 | Run the six-role acceptance pilot | 10, 12, 13, 14, 15, 17, 18 | T | 0.97 | 1.29 | 0 | 43.00–44.30 |
| 20 | Compare the two rollout observation windows | 19 | 0.5T | 0.48 | 0.65 | 48 | 44.30–92.94 |

1. Start **1, 2, 3, 6, 7, 8 and 16** together. Prioritize 1, 2 and 3 for the first unit.
2. Start **4, 5 and 17** when their own inputs finish. They write disjoint files.
3. Start **9** after 4 and 5. It needs Nate’s held-role key decision. Start **10** after 9 and Nate’s pilot reach decision.
4. Start **11** after 4, 5, 6, 7 and 8. Its isolated deployment can run while the fleet decisions are pending.
5. Start **12, 13, 14, 15 and 18** together when their inputs finish. Accounts integration needs only 11 and 16.
6. Run **19** when the live unit, recovery, console and HTTP proofs exist. Start **20** after the pilot passes.

**First unit.** The earliest path is **1 → 4 → 9 → 10**, or **16.59 elapsed hours** through the parent’s first accepted worker result. Phase 5 finishes at hour 9.56. Phase 9 can start when Phase 4 finishes at hour 9.61. The estimate assumes timely decisions, a validated explicit account and approved native reach. If Nate requires a bridge, the live pilot waits for that bridge.

**Critical path.** The path **8 → 11 → 13 → 19 → 20** takes **44.94 hours** of estimated phase time. Add **48 hours** of observation for **92.94 hours**, plus actual native trials, approval waits and host windows. Phase 18 can finish at hour **36.21**. One unit takes **92.48 phase hours**, or **140.48 hours** with observation, before adding native trial time. Phase 8 still governs the rollout estimate. The added work finishes before its 31.70-hour claim gate. The parallel times assume enough units, separate checkouts and available accounts. The fixed wait starts after the live trials pass.

**Shared files.** Phase 1 precedes 5 for `shutdown.py`, its CLI suite and `commands/agents.md`. The registry writer follows 1 → 5 → 9. The registry tests follow 1 → 9. Phases 1 and 4 precede 11 for `set_model.py`, its tests, `restart.py` and `stop_resume.py`. Phase 4 precedes 10 for `add_unit.py`, `test_add_unit.py` and `test_add_unit_accounts.py`. Phase 9 precedes 10 for `config/models.conf`. The `staff.py` ownership order is 3 → 5 → 11. Phase 3 precedes 12 and 15 for turn-end and watchdog files. Phase 4 precedes 11 for worker admission. Phase 5 precedes 13 for `shutdown.py` and `demote_showrunner.py`. Phase 2 precedes 14 for `worker_panes.py`. Phase 1 precedes 15 for `accounts.py`. Phase 16 precedes 18 for `test_accounts_page.py`. Phase 19 precedes 20 for the agent registry record. Every listed edge requires a named file or behavior.

**Before assignment.** The existing held Astra reviewer reviews this revision and its sequence. The holder retains the review binding. Dwight then runs greenlight and creates or reconciles all List records. He records their actual IDs and dependencies before presenting the complete sequence to Nate. Assignment follows Nate’s review. See `~/rust/hanadocs/dwight/open-for-nate.md:5523–5527`.

## Build resources

The cost basis uses ten completed phase records. Worker time sums recorded work. Elapsed time includes waits and repairs. Compared with round 9, allow half an F in Phase 4 for account validation before publication. Allow one G in Phase 5 for recovery of the full child set in both directions. Allow half an F in Phase 10 for the parent dispatch and result checks.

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
| Time | 63.34 worker-hours. The parallel phase work takes 44.94 hours. Add 48 hours of observation, native trial time and external waits. |
| Tokens | Round 9 allowed 1059.02M worker input. Adding 14.30M and 43.50M gives **1116.82M worker input**. At the previous mix, about 1082.91M is cached and 33.91M is other input. Estimated output is 3.12M. For Claude implementation directors, 681.60M + 13.08M + 12.41M gives **707.09M input**. Estimated director output is 2.03M. |
| Disk | Three tracked checkouts × 84.24 MiB, eight 64-MiB traces, two 1,626.66-MiB history copies and 2 GiB of native logs total about 5.9 GiB. Each extra checkout adds about 84.24 MiB before artifacts. Add 16 GiB per host for Herdr inputs, temporary files and outputs. |
| CPU | 36 focused batches × 313.5 CPU-seconds = 3.14 core-hours. Eighteen code gates × 16 cores × 10 minutes = 48 core-hours. Clients add (63.34 + 92.48) × 0.04 = 6.23 core-hours. Two package builds × 4 cores × 15 minutes add 2.00 core-hours. Total ≈ 59.37 core-hours. |
| Memory | Four Codex clients × 148.1 MiB and one Claude client × 478.6 MiB use about 1.05 GiB. Eight 128-MiB test processes bring one focused group to 2.05 GiB. Add 2–8 GiB per concurrent 16-process gate. Reserve 10 GiB per host for a four-job Herdr build. Scale peak capacity with concurrent groups. |
| AWS | Local execution adds $0. Eighteen 10-minute cloud gates at $0.483/box-hour cost $1.45. Thirty minutes each costs $4.35. The existing $76.21 monthly inventory floor has zero delta. Measure storage and network charges separately. |

Use `docs/as-built/verify-test-cost.md:29–45`, `config/aws_target.conf:29,33`, `scripts/aws_target/run_cost.py:236`, and `/etc/nixos/modules/linux/jobserver.nix:116–123` for cost assumptions. Measure peak memory and disk separately on Linux and Darwin. The 31.70-hour account claim estimate includes historical contention. Actual lock wait, available units and host windows can change the critical path.

**Pilot cost.** Warm local replay measured transport only. The Claude source had 93,472,092 bytes across 1,427 pages. It took 0.4758 wall seconds and 0.4537 CPU-seconds. The Codex source had 1,003,820 bytes across 16 pages. It took 0.0053 wall seconds and 0.0049 CPU-seconds. Both reconstructed digests matched. Sources were Claude `c1608874-f0b6-4c9e-a8bd-db6a365c7b81.jsonl:1` and Codex rollout `01a23f72-0843-70b2-a5f6-f17b485c604b:1`. A 16-KiB packet at four bytes per token adds about 4,096 input tokens before requested pages or instructions. Price each remaining class by its measured switch-plus-control cost times the remaining pairs. Measure cold, remote and long-history trials separately. Record actual native input, cache, output, bytes, pages, CPU and time to first safe work.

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
| Disk | Ten 16-KiB receipts use 160 KiB per copy or 320 KiB with one peer. Ten distinct median-size remote histories can add 891.4 MiB. Retention can defer another 891.4 MiB of cleanup per cohort. Deduplicate shared extents. |
| CPU | Ten warm local reads of the measured 89.14-MiB history use about 4.54 CPU-seconds. Add indexing, remote transfer, native client work and retries. |
| Memory | Median sampled RSS was 280.7 MiB for Claude and 61.6 MiB for Codex. Ten concurrent replacements could release 2.14 GiB, or 51.4 GiB-hours over 24 hours. Verify peak PSS on each host. |
| AWS | Equal builder use saves $0 per day. Each changed billed builder-hour changes cost by $0.483 at the repository rate. |
| Time | Subtract added switch and repair minutes from avoided quota-blocked minutes. Five extra seconds per switch would cost 50 aggregate seconds. The baseline gives no blocked duration. |

Compare equal accepted work over both windows. Report actual quota, credits, token categories, retries, physical disk growth, CPU, memory and AWS charges. Use `scripts/usage/weights.py:74–83` only for models with a coefficient.

## Open questions for Nate

1. Which held-role keys should Phase 9 publish? The recommendation is `designer` and `design_reviewer`.
2. May one named Codex pilot use console, roster and parent reach? Phase 10 recommends this limited exception. Other bridge-required roles retain their existing requirement.
3. Which pool should routine Codex directors use? Start with the existing workers pool. The current launcher already selects it for Codex. The pilot uses its explicitly selected account independently. See `scripts/agents/member_launch.py:187–200`.
4. May an exhausted director switch families automatically? Keep manual selection initially, as specified in Phase 15.

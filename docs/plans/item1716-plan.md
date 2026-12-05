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
- **Invariants:** Preserve the hierarchy, identity, checkout and authorized work of each continuing member. Keep immediate hand moves and restart unfinished work for those members. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family with history. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** Phases 6, 9, 10, 15, 19, 20 and 21 use installed services or files. Phase 15 closes old admissions, retires drained roles and verifies the owner’s live guide. Phase 19 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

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

| Phase | Source location and behavior |
|---|---|
| 1, 5, 9 | Registry and publication. `scripts/lib/models_registry.py:199,264,587–645,700–749`, `scripts/lib/registry_rows.py:35–46,68,132`, `scripts/lib/conf_fixture.py:629`, `config/models.conf:10–116`, `config/cli.conf:1–23`. |
| 1, 5, 11 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 1, 5 | Key encoding and parent changes. `scripts/production/staff.py:1318,1747–1752,2989–3032,3140–3150`, `scripts/agents/shutdown.py:4018–4024`, `scripts/production/transfer_unit.py:27–55`, `scripts/production/test_transfer_unit.py:92–139`. Demotion and restoration use `scripts/production/demote_showrunner.py:57–74,220–223,285–287,357–364`. |
| 1, 9 | Migration of both configuration files. `scripts/lib/models_registry.py:271–286,530–567`, `scripts/lib/waiting_rows.py:549–577,723–731,862–934`, `scripts/agents/test_models_conf_publish.py:243–273`, `scripts/cli_agent/cli_agent.sh:18–46`. |
| 4, 9, 10 | New unit selection. `scripts/production/add_unit.py:513–523,1129–1130,1390–1416` checks the account before resolving the profile. `scripts/accounts/accounts.py:2506–2516,2656–2659` requires the configured Claude account. `scripts/agents/member_launch.py:187–200` selects the routine Codex account. |
| 2 | Role instructions. `CLAUDE.md:1,12,34`, `codex/AGENTS-messaging.md:1`, `scripts/message/install_codex_agents.py:97`, `scripts/claude_to_codex/sync.py:126,132,242`, `commands/producer/produce.md:15,215`, `commands/unit/direct.md:112,632`, `commands/unit/worker.md:66`. |
| 2 | Native events. `settings.json:111,332,403,415,448,482,509`. In `scripts/hooks/`, inspect `hook_dispatch.py:133–155`, `codex_hooks.py:118–145`, `session-start-direct-resume.py:49–66`, `session-start-pane-record.py:34`, `session-start-review-hold.py:19`, `showrunner-compaction.py:35`, and `stop-direct-continue.py:59`. |
| 2, 15 | Runtime policy. `scripts/herdr/worker_panes.py:56–60,1456,1544–1560,1752,1942`. Under the active Codex home, inspect `AGENTS.md:60`, `config.toml:3,491`, `hooks.json:3,71,138,150`, and `rules/default.rules:1`. Check the installed Herdr state hook at `hooks/herdr-agent-state.sh:3–5`. |
| 3 | Showrunner registration and timers. In `scripts/production/`, inspect `update_registration.py:906,929`, `showrunners.py:134,236,298,307,425`, and `broadcast.py:334,355`. Check `commands/showrunner/produce.md:502` and its generated `showrunner-produce/SKILL.md:515`. |
| 3, 4, 11 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 4 | First launch, clone and restart. In `scripts/agents/`, inspect `member_launch.py:89–201`, `producer_lifecycle.py:105`, `producer_transfer.py:21,73`, and `pane_record.py:259,307`. See `scripts/production/add_unit.py:522,785,883,903,1048`, `add_showrunner.py:189,229,237`, `session_labels.py:30`, and `commands/agents.md:44–79,166–178`. |
| 1, 5 | Normal CLI and ownership. `scripts/agents/shutdown.py:839–842,1062–1065,3899–3918`, `scripts/agents/set_model.py:493`, `scripts/agents/test_shutdown_cli.py:287,6185–6195`. |
| 4, 10 | Producer fork and publication. `scripts/agents/clone_session.py:226–231`, `scripts/herdr/pane_launch.py:880–899`, `scripts/agents/restart.py:964–1002`, `scripts/agents/stop_resume.py:674,2470,3942`. Unit reach uses `scripts/production/add_unit.py:435,879–884,1060–1096,1365–1367,1480–1483`. |
| 6, 11 | Herdr v0.9.5 input and protocol. `src/client/input.rs:38`, `src/client/shell.rs:70–90`, `src/protocol/wire.rs:476,580`, `src/server/client_transport.rs:1043,1196`, `src/server/pane_input.rs:187–229`, `src/app/api/panes.rs:1912,1959,2035`. The adapter uses `scripts/herdr/herdr.py:3307,3690`. |
| 6 | Deployment. In the Nix repository, inspect `modules/common/pkgs/herdr.nix:19–45`, `modules/linux/herdr.nix:14`, `modules/darwin/herdr.nix:11`, and `modules/common/herdr-skill-local.md:6–9`. Shared server procedures appear in `docs/as-built/herdr-adoption.md:12,442–445,480` in the Claude repository. |
| 7, 11 | History, retention and restart. `scripts/lib/transcripts.py:70–92`, `scripts/usage/transcript_retention.py:92–129,160`, `config/transcript_retention.conf:3–7`, `scripts/agents/catch_up.py:62,149,170,213`, `scripts/agents/stop_resume.py:164,2264`, `scripts/agents/restart.py:1368`. |
| 8, 16 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |
| 12 | Restore and replay. `config/state_backup.conf:3–16`, `scripts/backup/state_backup.py:162–175,206,384–432`, `scripts/direct/assign.sh:5`, `assign.py:806–809,832–834,1290`, `pass_record.py:1000–1046,1274–1296`, `progress_history.py:2091–2117,2185–2204`, `scripts/production/worker.py:1861–1864,1909–1924,1941–1954,4242–4249`. |
| 12 | Review artifacts. `scripts/herdr/turn_end.py:1849–1862`, `scripts/herdr/test_turn_end.py:1781,4036`, `scripts/herdr/worker_panes.py:2374–2377`, `scripts/direct/claude_worker.py:367`, `docs/direct/early_review.md:28,42–53`. |
| 13 | Berth and hierarchy. `scripts/direct/prepare_session.sh:19–33`, `scripts/direct/phase_reservation.py:253–299,322–328,352–365,409–421,675–703,985–1019,1237`, `scripts/production/merge_checkpoint.py:754,2144`, `unit_move.py:280`, `promote_showrunner.py:163`, `demote_showrunner.py:116`, `unit_effort.py:196`, `scripts/agents/reboot.py:301`. |
| 15 | Ad hoc jobs and explicit review. `scripts/astra/astra_review.py:118–155,172–196,238–258`, `scripts/direct/assign.py:137–172,1075–1124`, `scripts/production/staff.py:1743–1744,2820–2852`, `scripts/herdr/worker_panes.py:85–109,1456–1463,1912–1954`. The current edit check is in `scripts/hooks/pre-tool-use-berth.py:89–100`. |
| 17, 18 | Accounts, Models, Tokens, Moves, Faults and quota. `scripts/review_links/accounts_page.py:316,374,909,1084,1262,1403,1468,1546,1884,2570,3197`, `scripts/review_links/serve.py:4246,4296`, `scripts/review_links/console.py:444,474`, `scripts/accounts/accounts.py:6502,8057`. |
| 14 | Studio, List, Org Chart, Review, questions, Changes and For you. In `scripts/review_links/`, inspect `studio_page.py:78`, `list_page.py:454,4602`, `org_chart.py:84,150`, `review_page.py:133`, `change_page.py:908,913,2556–2568`, `investigations_page.py:68`, `for_you.py:563–595`, `new_item.py:855–861,875–880`, and `serve.py:1908,3378`. |
| 14, 18 | Branches, Rebuilds, Alerts, Mockups, Placement disk, Settings and shared controls. In `scripts/review_links/`, inspect `branch_page.py:137`, `change_browser.py:203`, `alerts_page.py:226`, `images.py:356,457`, `placement_disk.py:26`, `settings_page.py:385`, `page_frame.py:67,98`, `review_submissions.py:1646,1856`, and `serve.py:184,2055,2070`. |
| 14 | AWS, Machines, Builds, Disks and usage. `config/console.conf:13–116`, `scripts/review_links/console.py:95,457–470`, `scripts/aws_target/aws_page.py:814`, `scripts/aws_target/machines_page.py:15`, `scripts/build_queue/memory_feed.py:88,363`, `scripts/disks/disks_page.py:101`, `scripts/usage/rollouts.py:134–149`, `scripts/usage/usage_report.py:40,128`, `scripts/statusline/adhoc_items.py:52`. |
| 19 | Built footer, List 2401. Implementation `d9ec590d33:scripts/statusline/codex_footer.py:75,145–175,193` reads local assignment state and renders `statusline.jq` for its MCP resource. Gate revision `5e9a6c5f43` contains that implementation. Native model proof uses `scripts/lib/session_footer.py:27,63` and `scripts/agents/set_model.py:236`. |

**Pilot acceptance.** Phase 19 owns steps 1–9. Apply the timed switch trials in steps 1–8 to the four continuing roles. Test fresh document jobs separately in step 9. Phase 20 owns step 10.

1. Measure one native switch and one matched account move in each direction before pricing the remaining pilot.
2. Start both timers at the operator request. Stop each timer at the first verified action on the assigned work.
3. Include configuration publication, host confirmation, indexing, guarded stop, start and ownership proof. Record pane readiness separately.
4. Run at least 20 matched pairs per direction. Match role, work, host, history length and starting state.
5. Cover both hosts, remote and local history, cold and warm indexes, and busy and idle members.
6. Require median and nearest-rank p95 times to equal or beat their matched account controls in each direction.
7. Test the p90 and largest histories per direction on each host, with cold and warm indexes. Include remote cases.
8. Require each long-history trial to meet its own matched control. For 20 trials, p95 uses result 19.
9. Record failed and unproved attempts. Verify ownership, permissions, receipt counts and native history reads for the four continuing roles. For each ad hoc role, verify a fresh session, the document inputs, the write limits and one reply under each family.
10. Compare matched work in two consecutive 24-hour windows after functional acceptance. Phase 19 test parents schedule fresh work for each window. Phase 20 reads their receipts.

The December 4 sample contained 37 Claude histories. Median size was 89.14 MiB, p90 was 238.69 MiB, and maximum was 1,626.66 MiB. The 33 historical account successes had a 31.9-second median and 116.1-second p95. Their timer ended at the move result. Use fresh controls with an actual work receipt. Sources include `~/.local/state/accounts/move-progress/` and `~/.claude/projects/` on natedev.

## Phases

### Phase 1 — Read both registry formats through the normal CLI  · status: todo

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
6. Run the combined command from the operator contract through the public parser. Return the owner, selected key, numbered account, profile, request ID and preview ID. Encode the scope, request ID, target and frozen revisions in a deterministic preview token. Use the token as the preview ID. A dry run performs zero writes, publications, native actions or sends. Without `--dry-run` or `--preview-id`, an authorized request previews and submits in one call. Phase 11 implements combined submission. Keep existing commands operational with the installed format. Verify private paths and test staff IDs before any fixture write.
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

### Phase 2 — Load role instructions, hooks and permissions  · status: todo

**Depends on:** none

Recorded native events exercise role rules without a launcher or registry change.

#### Work Order

**Goal:** Give each family the required instructions and permissions at start, resume and compaction.

**Test roles.** Producer, showrunner, unit director, worker, designer and read-only reviewer on each client.

**Spec:**

1. Generate installed skills from their command sources. Enumerate all maintained commands and generated skills. Compare required imports, arguments, tool names and opening instructions. Build each environment from the selected account home. Preserve producer jobs and director, style and merge instructions.
2. Replay native events in test roles. Test start, compact, prompt and stop for continuing workers. Test fresh start and completion for design jobs. Restore role instructions, pane evidence, pause, hold, keep-workers and stop behavior. Verify hook trust on both hosts. Enforce existing shell, edit, Git, push, build, checkpoint and scratch policies. Test reviewer read-only access and designer edits to named plan files on both clients. Missing native enforcement prevents admission.
3. Use the existing installer and account-scoped generation for private test installations. Include inherited configuration and tool access in the capability report used at launch.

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

**Test roles.** Producer, parent showrunner, unit director, worker and successor director on the peer host. Include fixture owners for a designer and a reviewer.

**Spec:**

1. Resolve staff ID, family, native address, owner generation, host and parent from the durable staff record. Native addresses stay bound to their original sessions. Use conditional owner updates. Record delivery IDs before acknowledgment. A late result retains its dispatch and reaches the current parent once. An ad hoc result uses its job ID and verified caller.
   For an active document job, expose its job ID and canonical role with its verified host, native session and owner generation. Preserve ordinary worker records that lack a job binding. Reject a binding from a previous generation.
2. Register a Codex showrunner without a Claude environment variable. Route legacy scheduled notices through the staff ID. Make local and peer rosters, broadcast, watchdog and stall checks follow the current owner. Distinguish a fence, missing proof and a stopped session. A missing host cannot authorize a second owner. For each producer start or owner change, keep a dated owner receipt with staff ID, native session ID, family and host. Test both families. Phase 14 uses these receipts for usage at the time of work.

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

**Acceptance gate:** Deliver one worker result, one scheduled notice and one broadcast across both hosts. Repeat delivery after an owner change. Check missing reach and stale addresses. Read a current job binding by native identity. Reject it after an owner change. Run `./scripts/lib/py -m unittest scripts.production.test_session_staff scripts.production.test_update_registration scripts.accounts.test_unit_watchdog` and the affected gate.

### Phase 4 — Resolve native starts, clones and pane publication  · status: todo

**Depends on:** Phase 1, Phase 2, Phase 3

1 supplies the named profile. 2 supplies permissions. 3 supplies durable owner and result routing.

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

**Constraints from prior phases:** Use Phase 1’s owner key, Phase 2’s permission report and Phase 3’s verified address.

**Acceptance gate:** Set the default producer to Claude and a named producer to Codex. Launch, publish, clone and resume through their normal entries. Observe one Codex fork and its own staff ID. Verify the expected native owner and an unrelated producer’s default. Check a preconfigured clone and a clone that inherits its default. Repeat with the families reversed. In a launch fixture, keep the Claude units account configured. Launch a named Codex unit on the numbered Codex workers account. Verify its native home. Refuse a wrong-family account before any write or native start. Open the normal Accounts status and Models readers in a private fixture. Keep the configured Claude accounts and their live controls. Place the two Codex directors on observed numbered accounts with distinct native profiles. Require each director once under `units` or `showrunners`, with its live status, model and effort. Require zero stopped Claude entries for the two Codex owners. Use ordinary workers for the per-session worker controls at `scripts/accounts/test_status_board.py:221–233`. Run `./scripts/lib/py -m unittest scripts.accounts.test_status_board scripts.agents.test_clone_session scripts.herdr.test_pane_launch scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.agents.test_member_launch scripts.production.test_add_showrunner` and the affected gate.

### Phase 5 — Keep named profiles through rename and transfer  · status: todo

**Depends on:** Phase 1, Phase 3

1 supplies the encoded row writer and public CLI. 3 supplies generation checks and owns the preceding changes to `staff.py`.

#### Work Order

**Goal:** Keep a member’s explicit profile when its name or parent changes.

**Test roles.** Two showrunners, namesake units, two retired units with different profiles, a producer and workers.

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

**Test roles.** One worker in a disposable pane with two test clients on each host.

**Spec:**

1. Use the Nix repository for this item. Patch Herdr v0.9.5 client input, wire protocol and server pane writes. Acknowledge client ID, terminal, generation and last input sequence. Drain prior input before acknowledgment. Include new attachments, paste, keys, remote APIs and raw writes. Serialize the stop at the pane writer.
2. Bind the stop to the terminal, process lifetime and settled composer. A draft, menu, unknown client, missing acknowledgment or bypass keeps the source running. If input wins, preserve the source draft. If stop wins, retain later input privately across reconnects. Return an unsent draft. Never submit retained Enter or paste.
3. Evaluate the Linux and Darwin outputs. Check each revision with rebuild-ready. Obtain Nate’s upgrade window before changing either shared server. Rehearse on private Herdr sockets with test panes first. Use the documented rebuild procedure during the approved window. Defer a shared restart if it would interrupt production work. Installation alone cannot prove the running protocol. Use the package allowances under Build resources.

**Files:**

- `modules/common/pkgs/herdr-switch-input.patch` — impl owns new upstream patch and guard tests.
- `modules/common/pkgs/herdr.nix` — test owns apply the patch on both targets.

**Workers:** 2 writers

- `impl` — hub: `modules/common/pkgs/herdr-switch-input.patch`. Own the files marked impl for client, wire, server and upstream regression tests in the new patch.
- `test` — opens as impl. Own the files marked test for package integration, target evaluation and attached-client checks.

**Constraints from prior phases:** None.

**Acceptance gate:** Run both Nix evaluations in Delegation Context. On each upgraded host, attach with herdr session attach agents. Target only the test worker’s disposable tab by its recorded pane ID. Stop the probe if another owner appears. Type before and after stop commitment. Repeat with paste, Enter, a second attachment and an old client. Verify one owner, intact input and zero unintended submissions. Obtain the same approval for any shared-server rollback.

### Phase 7 — Read and retain full cross-family history  · status: todo

**Depends on:** none

Native transcript formats and retention locks already exist.

#### Work Order

**Goal:** Read any prior transcript page after a continuing member restarts or changes family.

**Test roles.** Claude and Codex ordinary workers with generated transcript histories, including an ordinary read-only `worker.review` pass.

**Spec:**

1. Index immutable extents by host, family, native ID, offset and digest. Link predecessor manifests. Index a growing prefix while the source runs. Seal the tail after stop. Cover tool bodies, long lines, attachments or references, compaction and unknown records. Record torn or missing required bytes and block success.
2. Expose an immutable file view with page paths and original byte offsets. Stage remote pages on the destination through the existing host transport. Scope reuse by access and digest. Complete remote staging before a read-only ordinary worker resumes. Verify first, middle and final pages with native Read. Save reader offsets outside its files. Distinguish pages staged from pages requested.
3. Supply a takeover packet with verified work, receipts and relevant passages. Work can resume after ownership and readability proof. Keep the whole transcript available without requiring one full model read. Keep ordinary catch-up and dispatch behavior.
4. Retain all predecessors while a continuing member or its recoverable switch refers to them. Save the reference before replacement. Recheck the final reference under the cleanup lock. Support compressed history and explicit user deletion. Report a gap when deletion removes required bytes.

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

**Goal:** Give each continuing member one recoverable move claim and one account pin per family.

**Test roles.** Use a private unit director and an ordinary worker with separate Claude and Codex pins. Include active designer and reviewer jobs in the worker’s test group. Use private active-job fixtures before the Phase 15 launcher exists.

**Spec:**

1. Rekey member_pins[staff_id][family] under the existing group lock for continuing members. Ad hoc jobs use their launch account without acquiring a move claim or a saved family pin. Save group, selection revision and numbered account. Parse legacy flat pins by account family. Validate the saved group and revision. Migrate on the next locked write. Update peer readers before enabling writers.
2. Clearing the default Codex pool clears only its pin. Preserve a Claude pin during a Codex move. Invalidate only the pin whose selection changed. Recheck capacity on admission.
3. Store one admitted operation, frozen revision, generation and latest pending revision per continuing member. Filter ad hoc jobs from group moves before claiming or stopping any member. Supersede only an unadmitted request. Admit with compare-and-swap. Preserve the claim after a crash. Release filesystem locks during remote waits. Compare operation and generation on return. Test against the existing account flow and a fixture destination adapter.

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

**Acceptance gate:** Race two requests with a group edit. Restart at each claim boundary. Round-trip Claude through the default Codex pool. Verify at most one admitted owner and the correct numbered account. Move the private group with both document jobs active. Require one claim for the ordinary worker. Require zero claims, pins, stops or relaunches for either job. Verify both retain their original families and native IDs. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map` and the affected gate.

### Phase 9 — Publish the approved role configuration  · status: todo

**Depends on:** Phase 4, Phase 5

4 supplies named launch and clone readers. 5 protects named rows during rename and normal parent transfer. Both consume the compatibility reader from 1.

#### Work Order

**Goal:** Publish the role and CLI configurations together in one recoverable revision.

**Test roles.** Producer, showrunner, unit, workers for all four pass types, designer and reviewer in two private checkouts.

**Spec:**

1. Exercise the quota refusal call and both registry writes at `scripts/whoami/quota_alert.py:3685,1240,1381`. Disable automatic family edits on refusal, credits-off exhaustion, scheduled fallback and recovery. Close pending legacy switches and restorations once. Record their original IDs or state identity and disposition. Suppress replay of their family edits. Preserve the currently saved family, including an operator edit since the fallback.
2. Before publication, deploy the compatible quota handler, notice catalog, Codex pacer, catalog sync, both dispatch entries and Phase 4 Accounts reader on both hosts. Verify each active entry uses that revision. Drain earlier quota and catalog writers before taking the base snapshot. Keep manual family selection active through recovery. Preserve same-family account recovery. Only an operator request can change the saved family.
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

**Constraints from prior phases:** Phases 1, 4 and 5 already consume the approved structure. Use Phase 1’s compare-and-swap API and Phase 5’s rename and transfer protection.

**Decision (Nate, Dec 5 14:20 EST):** the two ad hoc role keys are `designer` and `reviewer`.

**Acceptance gate:** Before publication, require both hosts’ quota, rendered notice, pacer, native tier, catalog and director count proofs. Run `scripts.notify.test_push_texts` with the quota delivery, refusal and zero-episode suites. Run `bash scripts/agents/test_sync_codex_catalog.sh` in private homes. Read both native director fixtures through each deployed Accounts revision. Require matching installed migration receipts. Run all launch and interruption trials in the private checkouts. Require one remote commit containing both blobs after two retries. Verify CLI family, model, effort and tier at each interruption. Capture native worker arguments before and after migration. Require `-c service_tier="fast"` for `worker.implement` and `-c service_tier="flex"` for a pass inheriting `worker`. Confirm an absent tier inherits the native setting and Claude receives no Codex tier argument. See `scripts/herdr/worker_panes.py:1542–1554`. Run the listed quota and pacer suites, `scripts.lib.test_models_registry`, `scripts.agents.test_models_conf_publish`, `scripts.lib.test_waiting_rows` and the affected gate.

Exercise `assign.sh --role implement --to NAME` and the direct worker entry on both hosts. Use the candidate `[roles]` file before publication. Under a Codex hold, admit a named Claude worker with a Codex pass default. Refuse a named Codex worker with a Claude pass default before any start or dispatch write. Repeat the supported pass-default and hold cases with the installed format. Match the admitted native family and account to the hold input. Require the matching account hold and the global workers hold to block their targets.

Render fresh and saved `quota.codex_workers_stay` notices with credits off. Keep `units=claude3` configured while a named test unit runs on Codex. Test a saved `work moves to Claude` outcome and a saved outcome naming `claude3`. Require the actual wait when no unit accepted work. With a verified acceptance, require its observed account. Repeat after restart and check the log and phone text before publication. Require zero automatic family changes in all cases.

### Phase 10 — Prove the first live Codex unit  · status: todo

**Depends on:** Phase 9

9 supplies the deployed role defaults and compatible reader. Its migration preserves the existing unit default. This phase publishes the pilot exception.

#### Work Order

**Goal:** Return one test worker’s result to the test parent from a new native Codex pilot.

**Test roles.** New native Codex standby unit, Claude control unit, test showrunner and ordinary test worker.

**Spec:**

1. Create a new test production for this pilot. Reserve fresh names for its parent, pilot, worker and Claude control. Record each test ID before targeting it. Give the control its own row under the inherited Claude profile.
2. Add `--profile FAMILY:MODEL:EFFORT` to `add_unit.py` for a new unit. Keep `--model` scoped to resume. With no `--profile`, use ordinary configured selection. Reject a conflicting member or override before writing.
3. Run `add_unit.py --production PARENT UNIT --standby --profile codex:astra:xhigh --account ACCOUNT`. Resolve the prospective named profile from the candidate row in memory. Read ACCOUNT from the current workers-pool authority on natedev. Check its label, family, login and launch host before saving the intent. Use Phase 4’s read-only account checks. Require the account to support the selected model and effort.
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

**Constraints from prior phases:** Use Phase 9’s installed baseline, Phase 1’s conditional writer and Phase 4’s validated launch intent.

**Decisions from Nate, December 5.** Pilot units can run without Remote Control. Codex unit directors use the workers accounts pool. Use the same pool lookup for pilot and routine units. See `scripts/agents/member_launch.py:187–200`.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.production.test_add_unit_rerun` and the affected gate. Before enrollment, verify the published pilot key and the control unit’s inherited Claude setting. Require a real Codex launch receipt for the selected workers account. Check the installed Accounts and Models views. Require one live `units` entry with the observed account, model and effort. Require zero Claude stopped entries for the pilot. Verify the console, roster and parent reach. Match the parent assignment ID and worker dispatch ID to one accepted result after retry. Time the run from pilot setup to parent acceptance.

From a Mac fixture, keep a previously selected account logged in and cached. Change the authoritative selection or disconnect the authority before enrollment. Repeat after publication at retry. Require zero additional writes, enrollments or launches in either case. Restore the original selection and retry the same intent. Require one owner and one result.

### Phase 11 — Perform one recoverable live switch  · status: todo

**Depends on:** Phase 6, Phase 7, Phase 8, Phase 10

Phase 6 guards input. Phase 7 supplies history. Phase 8 supplies the move claim. Phase 10 proves the compatible launcher on the published configuration. The switch uses that reader.

#### Work Order

**Goal:** Change a busy or idle continuing member’s family through one recoverable operator action.

**Test roles.** Use busy, idle and paused ordinary workers and a unit director. Include an active designer and reviewer in a private group with one ordinary worker. Use Phase 8’s active-job fixtures.

**Spec:**

1. Expose preview_move(scope, target, request_id) and apply_move(preview_id, request_id) for the CLI and console. Support an account move, a profile change, both together, or `remove_override` for one named member. Return each member’s before, desired, observed, eligibility, reason, revision and operation ID. Validate the preview against current staff and account state. Keep the existing same-family changes. Route an ad hoc profile edit to configuration for the next job. The edit creates no move claim and cannot stop or launch a job.
2. Confirm the published profile at the destination. Recheck the profile, member generation and claim immediately before stopping the source. Verify capacity, history access, role permissions and protected input before source stop. Journal the work, receipts, holds, notices, original owner and phase mappings under the admitted claim. Fence source authority at the guarded stop. Seal history and start or locate exactly one destination.
3. Prove its owner, permissions, history access, actual model and effort. Restore registered role-specific state before releasing work. Publish the owner with a conditional staff transaction. Reconcile work and the latest pending request. Preserve dispatch and message IDs. Consult existing build, push and acceptance receipts before issuing work.
4. After stop, finish under the admitted revision. On failure, recover the original session under a new verified generation. Prove each superseded process stopped or lost authority. Uncertain reach retains the claim. A paused continuing member records a desired profile for its next authorized start. An admitted hand move interrupts immediately and restarts the last unfinished work. Enable each adapter only for test IDs after its recovery checks pass.
5. Use the same preflight, export, restore and receipt checks for the four continuing roles. Refuse an unsupported role state before stopping its owner. Register recovery extensions before enabling their role class.
6. Preview `remove_override` by excluding the selected exact row. Return the deleted key, inherited key and effective triple. Bind the override and fallback revisions to the preview. An absent row is an idempotent result. Refuse default-row deletion and conflicting target fields.
7. Apply the conditional deletion through `RowChange` with an empty replacement. Publish the row’s absence. Preserve any account pin. Verify the destination against the inherited profile. Report pending on incomplete native proof. A changed fallback invalidates the preview. Retry without restoring the deleted row.
8. Test removal by changing the default after successful deletion. Resolve the next launch from the new default. Verify an unrelated member’s override survives. Use the same controller from the public CLI and Accounts.
9. Exercise the public combined command from Phase 1 against a private unit. Preview with `--dry-run` and request ID `R`. Submit the same account and profile with `--preview-id P` and `R`. Lose the reply after commit. Restart the CLI and repeat the exact submission. Resolve an existing request before checking preview freshness. Return the original operation and result. Refuse a reused request ID with changed inputs. Recheck the submitted fields against the token and current authority. Refuse a stale unclaimed preview or an ineligible account before any write or stop.

**Files:**

- `scripts/agents/set_model.py` — impl owns operator entry and native model evidence.
- `scripts/agents/stop_resume.py` — impl owns fenced stop and recovery.
- `scripts/agents/restart.py` — impl owns restart the admitted work.
- `scripts/herdr/herdr.py` — impl owns one native guarded stop.
- `scripts/agents/test_set_model.py` — impl owns regression coverage for set model.
- `scripts/agents/test_shutdown_cli.py` — impl owns combined preview, submission and retry through the public parser.
- `scripts/production/worker_admission.py` — test owns member admission and dispatch.
- `scripts/production/staff.py` — test owns staff identity and conditional owner publication.
- `scripts/production/test_worker_admission.py` — test owns regression coverage for worker admission.
- `scripts/production/test_staff_operation.py` — test owns regression coverage for staff operation.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/set_model.py`. Own the files marked impl for operator entry, native adapters and guarded stop.
- `test` — opens as impl. Own the files marked test for owner publication, admission and receipts.

**Constraints from prior phases:** Use Phase 4’s native adapter in committed, isolated host fixtures. Consult Phase 5’s ownership receipt before resolving a moving member. Require the negotiated Phase 6 stop, sealed Phase 7 manifest and Phase 8 claim. Phase 1 supplies the conditional writer. Test publication in paired fixture repositories. Phase 19 checks the installed revision. Run actual clients only in the private deployment.

**Acceptance gate:** Switch an ordinary worker each way. Interrupt each journal step. Test concurrent edits, peer loss, unknown terminal, stale owner, queued revision and rollback. Require one accepted result. Preview and apply the private group move in each direction with both document jobs active. Only the ordinary worker receives a move claim. Verify the jobs keep their native IDs and families through completion. Require zero job pins, stops and relaunches. Require zero effects from the combined CLI preview. Count one claim, profile publication, account pin, destination start and accepted result across both submissions. Match the native account and profile. Reject a wrong-family account without effects. Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.agents.test_set_model scripts.production.test_worker_admission scripts.production.test_staff_operation` and the affected gate.

### Phase 12 — Restore assignments and review artifacts  · status: todo

**Depends on:** Phase 11

Phase 11 supplies the admitted operation, frozen profile and ownership fence.

#### Work Order

**Goal:** Resume an accepted or pending assignment from a verified peer backup.

**Test roles.** Unit director, implementation worker and ordinary read-only `worker.review` pass on paired test hosts.

**Spec:**

1. Back up the four continuing roles beside the AWS selection. Exclude ad hoc native sessions and role state. Their input documents and replies stay with the caller. Export the claim, pending request, owners, frozen profiles, work order, recorder pass, stage, prompts, receipts, messages, bindings and phase mappings. Include history references and extent digests. Exclude account homes, credentials and private drafts. Copy revisions to the peer in order. Report verified recoverable revision and lag.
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

**Acceptance gate:** Restore both native families through assign.sh after removing the original phase directory from the fixture. Use distinct partial and final diffs. Have the ordinary review worker read the delivered path. Verify the final bytes, digest and unique line. Repeat import with the watchdog active. Require original IDs, one pending send, zero accepted-stage sends and zero sends for missing or changed bytes. Run `./scripts/lib/py -m unittest scripts.backup.test_state_backup scripts.herdr.test_turn_end` and the affected gate.

### Phase 13 — Keep Berth reservations and parent operations  · status: todo

**Depends on:** Phase 11

Phase 11 supplies the transfer claim and verified destination. It already includes Phase 5’s parent and rename transactions.

#### Work Order

**Goal:** Keep each open phase’s reservation and parent authority after a live switch.

**Test roles.** Two parent showrunners, child director and workers with two open phase reservations.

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

### Phase 14 — Resolve console owners and attribute usage  · status: todo

**Depends on:** Phase 3

3 supplies current staff reach, delivery identity and owner generations.

#### Work Order

**Goal:** Display the correct member and deliver each console action to its current owner.

**Test roles.** Use a producer, showrunner, unit, ordinary worker and Mac caller in a private console and List store. Use dated designer and reviewer receipts on both hosts.

**Spec:**

1. Read owner and reach through the common staff resolver on every route in the inventory. Resolve native family and host at action time. Carry the action ID through retry. Preserve List redirects, question ownership and the deciding user.
2. Replace the Change page’s constructed Claude address. Preserve the Codex thread ID on a Mac New item submission. Forward the family-qualified caller and generation. Reject stale caller proof. Preserve author, assignee and return route. Resolve open cards again after transfer.
3. Attribute historical usage to the role at event time. Deduplicate shared transcript files. Keep host totals and provider token categories separate. Enumerate configured and server-only routes, including pages with no role keywords.
4. Add `producer`, `designer` and `reviewer` to the usage ledger’s role type and validator. See `scripts/usage/agents_log.py:25–27,60–63`. Import the producer’s dated native owner receipts from Phase 3. Record each document job’s role under its native ID and job ID. Use the original event time on delayed import. Keep historical role values readable. Keep ordinary `worker.review` distinct from high end review.
5. Provide a durable usage receipt writer keyed by job ID on the launch host. Store the host, role, family, native ID, outcome and dated usage per native turn. Keep turn timestamps, token categories and native turn keys. Save only numeric usage and identifying metadata. Keep the receipt outside the session store. Commit it atomically before cleanup. Repeated capture of a turn counts once. Preserve incomplete capture for retry and report any unmeasured interval.
6. Import these receipts alongside ordinary transcripts in both local collection and Mac collection. The existing scans read native folders at `scripts/usage/collect.py:1104–1105,1211–1212`. Link the job ID to the same native turns when both sources cover them. Reuse the turn identity at `scripts/usage/collect.py:418–430`. Verify job identity and turn counts when importing each receipt. Expose totals by job, role, family and host after the native store disappears.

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
- `scripts/usage/agents_log.py` — test owns dated producer and document-job roles.
- `scripts/usage/collect.py` — test owns the receipt writer, local and Mac imports, and turn deduplication.
- `scripts/usage/test_agents_log.py` — test owns role validation and historical reads.
- `scripts/usage/test_collect.py` — test owns local imports, retry and duplicate native turns.
- `scripts/usage/test_collect_mac.py` — test owns delayed and repeated Mac imports.
- `scripts/usage/usage_report.py` — test owns attribute usage at event time.
- `scripts/usage/test_usage_report.py` — test owns regression coverage for usage report.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/change_page.py`. Own the files marked impl for staff actions, filing and question delivery.
- `test` — opens as impl. Own the files marked test for owner displays and historical usage.

**Constraints from prior phases:** Phase 3 resolves family, host, native reach and owner generation by staff ID. Keep native addresses scoped to their sessions. Use private numeric receipts to test the writer and both readers before Phase 15 integrates them.

**Acceptance gate:** Deliver and retry one staff action after a switch. File once from a Codex thread on the Mac. Verify one item, original author and current assignee. Check each inventory route, shared control and historical total on desktop and mobile. Verify the Change page reaches the current owner and reopened cards use the new assignee. Verify measured producer, designer and reviewer totals through the reporting command on both hosts. Seal fixture job usage, remove its native store, and collect again after restart. Compare every provider category by job and role with the original measurements. Include an overlapping native scan and peer replay. Require each turn once. Run `./scripts/lib/py -m unittest scripts.review_links.test_change_page scripts.review_links.test_new_item scripts.review_links.test_org_chart scripts.usage.test_usage_report scripts.usage.test_agents_log scripts.usage.test_collect scripts.usage.test_collect_mac` and the affected gate.

### Phase 15 — Replace persistent design sessions with ad hoc jobs  · status: todo

**Depends on:** Phase 12, Phase 14

Phase 12 finishes the shared dispatcher, worker, pass recorder and turn-end hook. Its prerequisites supply profile resolution, native launch, permissions and staff publication. Phase 14 supplies the usage receipt writer for both native clients.

#### Work Order

**Goal:** Any producer, showrunner or unit director can start a fresh designer or reviewer for one document job.

**Test roles.** Use three test parents, one of each kind. Give each parent named designer and reviewer profiles. Include an ordinary named worker as a control. Use private staff, registries, documents and accounts on both hosts. Include an unregistered caller for standalone `/astra_review`.

**Spec:**

1. Expose `assign.sh --role ROLE --request-id ID --prompt BRIEF --cwd CHECKOUT [--profile-name NAME]`. Accept either approved role key. For staff dispatch, verify the caller’s staff ID and kind. Admit producers, showrunners and unit directors with or without an open unit phase. Use normal dispatch, staff validation, admission and completion for all six combinations. Keep ordinary worker admission and `--new-worker` name validation. The role text of both jobs says: A call for a designer or a reviewer asks for a high end design or a high end review. The normal code review of a unit stays `worker.review`.
2. Accept the raw profile name separately from the temporary worker address. Use the Phase 1 encoder for lookup. For `--profile-name 'layout #1'`, try `ROLE.layout%20%231`, then the role default. Generate a valid temporary worker address from the job ID. Keep the ordinary worker name check at `scripts/direct/assign.py:186–188`.
3. Save one family-neutral brief with the caller, plan or code, prior findings, rulings, Nate’s decisions and allowed plan paths. Record an empty list when there are no earlier findings or decisions. Bind the brief and its document revisions before launch. The caller keeps the brief, reply and acceptance receipt. The trusted recorder saves the reply.
4. Enforce read-only review on Claude and Codex. Restrict each designer to its canonical plan paths. Allow edits only through a tool that checks the job’s file list at write time. Disable shell and other tools that can bypass that check. Reject symlink escapes and renames outside the list. Verify the native policy before prompt delivery. Test allowed edits and denied writes through both clients. Deny the start if enforcement is unavailable.
5. Route generic jobs through the configured family, model and effort. Preserve the explicit `/astra_review` requirement for Codex, literal `gpt-6-astra` and `xhigh`. Verify all three before delivery. Exercise both managed and standalone review, including the behavior-review caller. Use the job receipt for completion.
   For standalone consultation, use the private run folder that `/astra_review` creates. See `scripts/astra/astra_review.py:84–88,147–155,249–256`. Reserve a unique folder before dispatch and return its path as the retry handle. Use the host and canonical folder as the consultation request identity. Persist the brief digest and job ID there before native launch. Use `/astra_review --retry RUN` to reopen that folder and reconcile its receipt. Keep `--read` read-only. A new consultation gets a new folder. Reject retry paths outside the runner’s consultation root. This route permits only explicit read-only Astra review.
6. Before launch, atomically bind the request identity to one job ID. Staff requests use the caller’s staff ID and request ID. Standalone requests use the consultation identity. Save the role, raw profile name, requested paths, input digest, effective profile and launch state. The current launcher allocates a pass ID at `scripts/direct/assign.py:832–834`. Find the saved native launch or its receipt by job ID before any retry. Permit a start only when the journal proves no start occurred. A retry returns its running state or saved result. Refuse changed inputs under either saved identity. Keep the request pending when native state is uncertain. Test concurrent retries and lost launch and completion acknowledgments. Require one job, one native start and one accepted reply.
7. Start each distinct request from its documents. Record the host, account, checkout, native ID and actual session-store path in the launch receipt. Verify the path selected by the running client. Record any disposable root and any native option that disables persistence. Publish Phase 3’s verified job binding before delivering the prompt. Retain its dated role for usage. Retire the active binding with the temporary row. Keep private stores outside ordinary worker history and backups. Capture usage in a separate, nonresumable receipt through Phase 14’s writer. Capture native usage events during the job when the client has no persistent log. On completion or interruption, stop the writer of native session data. Flush final usage under the job ID before removing session data. Remove only job-owned session data and retire the temporary row. Keep the caller’s documents, outcome and usage receipt. Recover unfinished capture and cleanup by job ID after a crash. Publish final cleanup only after usage and store checks agree.
8. On interruption, record the outcome under the same request and job IDs. Record one notice ID for the original caller. Retry delivery with that ID until the caller acknowledges it. Reconcile that receipt after host or acknowledgment loss. Test interruption and duplicate hook delivery on both native clients. Require one notice, zero automatic replacement jobs and no resumable session. A caller can authorize a new request using the saved documents. Finalize cleanup from the stored launch paths on both completion and interruption. A repeated cleanup preserves the same usage totals.
9. Rehearse the Phase 15 live cutover with private old rows, active jobs and queued messages on both hosts. Stage the new revision separately. Exercise the old edit guard at `scripts/hooks/pre-tool-use-berth.py:89–97` and completion after pane closure at `scripts/herdr/turn_end.py:617–622`. Simulate a host loss and a lost acknowledgment during the drain.
10. Close new legacy admissions on natedev and the Mac under one cutover ID. Fence opens, adoptions, dispatch to existing seats and new queue writes at their authority. The existing `new_open` switch guards new opens at `scripts/astra/design_roles.py:1032–1045`. Confirm both fences before taking the final inventory. Direct new notes to the owning caller. Keep the entire old runtime reachable on both hosts. Bind admitted jobs to its launcher, hooks, imported modules, edit checks, completion, routing and configuration throughout the drain. Preserve their pending records.
11. Let admitted jobs finish under their old permissions. Reconcile each job, reply, final hook and reservation with its holder. For each queued message ID, verify accepted delivery or a durable handoff acknowledged by the owning caller. Preserve its source, text and disposition. Follow the recorded destination for transferred ownership. Keep both fences and the old runtime if any job, note or host receipt is unresolved.
12. Require matching cutover receipts from both hosts before activating the replacement or retiring old rows. Each receipt identifies the cutover, revision, closed admissions, completed job IDs and message dispositions. Repeat the inventory under the fence after a restart. Archive briefs, replies, decisions and dispositions with their callers. Retire each drained row by its recorded ID and generation. Enable fresh test jobs first. Keep production staff outside all test cohorts.
13. After both receipts, remove the two role modules, tests, placement configuration, old role guide and Lasting roles instructions. Remove `DesignWorkerClaim`, `DurableDesignRole`, `--target durable-design-role`, `--design-role`, `design_claim` and `held_review`. Remove claim recovery, adoption, release actions, the census and role queues. Read historical receipts without resuming old sessions. Preserve ordinary worker roles, phase holds and review locks. Use the existing `worker` status line for both jobs, as rendered at `scripts/statusline/assignment.py:70–71`.
14. Update the board activity mapping at `docs/plans/units-board-readable.md:190`. Map `designer` to `writes the design`. Keep `verification` mapped to `runs the checks`.
15. After both drain receipts, update the SDLC showrunner’s live guide during cutover. Resolve the current owner and document through `scripts/production/production_doc.py:203–210`. Verify the owner, host, canonical path and current text before editing. The current path is `~/.claude/docs/plans/sdlc-production-live.md`. Replace the held-role instructions at lines 26–30 with the fresh-job commands and guide. Update other active directions there that still require the retired roles. Preserve historical decisions and concurrent edits. Have the owner reread the live guide and record its path and content hash with the cutover. Keep this ignored document outside Git. Main removed the tracked guide in `a91e77c942`.

**Files:**

- `codex/AGENTS-messaging.md` — remove role-holder routing from the installed instructions.
- `commands/astra_review.md` — document the standalone run folder, retry and read-only result lookup.
- `commands/message.md` — update role instructions and references.
- `commands/producer/produce.md` — update role instructions and references.
- `commands/showrunner/produce.md` — update role instructions and references.
- `commands/unit/direct.md` — update role instructions and references.
- `commands/unit/style.md` — update role instructions and references.
- `commands/unit/worker.md` — update role instructions and references.
- `config/README.md` — update role instructions and references.
- `config/design_roles.conf` — remove.
- `config/design_roles/designer.md` — retain the designer brief and require a fresh job.
- `config/statusline.conf` — remove only the unused legacy role colors.
- `docs/as-built/agent-registry.md` — update role instructions and references.
- `docs/as-built/hierarchy.md` — update role instructions and references.
- `docs/as-built/long-lived-workers.md` — remove Lasting roles and document ordinary worker resume.
- `docs/as-built/roles-and-names.md` — update role instructions and references.
- `docs/as-built/script-rerun-recovery.md` — update role instructions and references.
- `docs/as-built/session-roster.md` — update role instructions and references.
- `docs/as-built/staff-accessors.md` — update role instructions and references.
- `docs/as-built/usage-ledger.md` — document the job receipt and usage capture before session cleanup.
- `docs/as-built/unit-rename.md` — replace the retired worker examples at lines 29–30 with a current ordinary worker example.
- `docs/direct/ad_hoc_design_roles.md` — add the caller instructions for both roles.
- `docs/direct/held_astra_roles.md` — remove.
- `docs/plans/build-followups-worker-seats.md` — update role instructions and references.
- `docs/plans/builds-natest-streamline-b.md` — update role instructions and references.
- `docs/plans/builds-natest.md` — update role instructions and references.
- `docs/plans/builds-queue.md` — update role instructions and references.
- `docs/plans/builds-testcut.md` — update role instructions and references.
- `docs/plans/sdlc-devtools-path-copies.md` — update role instructions and references.
- `docs/plans/sdlc-devtools-rerun.md` — update role instructions and references.
- `docs/plans/sdlc-phases-design.md` — update role instructions and references.
- `docs/plans/sdlc-production-live.md` — untracked cutover file. The verified SDLC owner edits the live path and records its hash. Exclude it from Git.
- `docs/plans/sdlc-rename-places.md` — update role instructions and references.
- `docs/plans/sdlc-rerun-sweep.md` — update role instructions and references.
- `docs/plans/sdlc-roles-design.md` — update role instructions and references.
- `docs/plans/staff-lifecycle.md` — update role instructions and references.
- `docs/plans/units-board-readable.md` — test owns the `designer` activity mapping.
- `scripts/accounts/test_new_account.py` — remove the retired role colors at lines 50–51 and retain the account color selection test.
- `scripts/agents/member_launch.py` — use the job and its receipt.
- `scripts/agents/set_model.py` — use the job and its receipt.
- `scripts/agents/staff_record.py` — read old staff data without restoring design claims.
- `scripts/agents/stop_resume.py` — use the job and its receipt.
- `scripts/agents/test_detached_runs.py` — update fixtures and checks.
- `scripts/agents/test_member_launch.py` — update fixtures and checks.
- `scripts/agents/test_restart.py` — test owns the ordinary review dispatch in the mixed restart fixture at lines 855–857.
- `scripts/agents/test_set_model.py` — update fixtures and checks.
- `scripts/agents/test_shutdown_cli.py` — update fixtures and checks.
- `scripts/agents/test_stop_resume.py` — update fixtures and checks.
- `scripts/agents/worker_lifecycle.py` — remove design slot cleanup.
- `scripts/astra/astra_review.py` — bind standalone retries to the original consultation folder.
- `scripts/astra/astra_roles.py` — remove.
- `scripts/astra/astra_work.py` — record the caller, job brief, allowed files and reply.
- `scripts/astra/design_role_test_support.py` — remove.
- `scripts/astra/design_roles.py` — remove.
- `scripts/astra/test_astra_review.py` — retry the unregistered caller at line 88 after a lost launch acknowledgment.
- `scripts/astra/test_astra_roles.py` — remove.
- `scripts/astra/test_astra_work.py` — update fixtures and checks.
- `scripts/astra/test_design_roles.py` — remove.
- `scripts/astra/test_design_roles_sources.py` — remove.
- `scripts/aws_target/hana_runtime.files` — update the runtime package manifest.
- `scripts/build_queue/test_admission_client.py` — update fixtures and checks.
- `scripts/build_queue/test_kill_action.py` — replace the retired completion flag at line 2270 with the job receipt.
- `scripts/direct/assign.py` — dispatch a document job through the normal entry.
- `scripts/direct/assign_claude_test_support.py` — update fixtures and checks.
- `scripts/direct/assign_gate.py` — use the job and its receipt.
- `scripts/direct/assign_launcher_test_support.py` — update fixtures and checks.
- `scripts/direct/end_session.sh` — use the job and its receipt.
- `scripts/direct/pass_record.py` — record job completion without a role-release action.
- `scripts/direct/test_assign_gate.py` — update fixtures and checks.
- `scripts/direct/test_assign_launcher.py` — update fixtures and checks.
- `scripts/direct/test_assign_launcher_review.py` — update fixtures and checks.
- `scripts/direct/test_detached_tree_cancel.py` — update fixtures and checks.
- `scripts/direct/test_end_session.py` — update fixtures and checks.
- `scripts/direct/test_progress_history.py` — update fixtures and checks.
- `scripts/direct/workers.py` — use the job and its receipt.
- `scripts/herdr/test_side_pane.py` — replace the retired policy lookup at line 101 and retain the consultation permission check.
- `scripts/herdr/test_turn_end.py` — update fixtures and checks.
- `scripts/herdr/test_worker_panes.py` — update fixtures and checks.
- `scripts/herdr/turn_end.py` — record one reply and close the job pane.
- `scripts/herdr/worker_panes.py` — start a new native process with the job permissions.
- `scripts/hooks/codex_hooks.py` — use the job and its receipt.
- `scripts/hooks/pre-tool-use-berth.py` — enforce named output paths from the job.
- `scripts/hooks/test_berth_hook.py` — update fixtures and checks.
- `scripts/hooks/test_codex_hooks.py` — update fixtures and checks.
- `scripts/hooks/test_direct_command.py` — replace the held-role instruction assertion at line 49.
- `scripts/hooks/test_sendmessage_miss.py` — update fixtures and checks.
- `scripts/hooks/test_showrunner_guard_proof.py` — exercise the new reviewer command through the registered hooks on both clients. Replace the seat fixture at lines 647–665.
- `scripts/lib/conf_fixture.py` — use the job and its receipt.
- `scripts/lib/config_form_exceptions_test_support.py` — point the designer brief check at its job reader.
- `scripts/lib/live_state_tests.py` — update fixtures and checks.
- `scripts/lib/models_registry.py` — use the job and its receipt.
- `scripts/lib/test_live_state_tests.py` — update fixtures and checks.
- `scripts/lib/test_unit_runs.py` — update fixtures and checks.
- `scripts/message/roster.py` — show active jobs and remove the durable census.
- `scripts/message/test_roster.py` — update fixtures and checks.
- `scripts/message/test_send.py` — update fixtures and checks.
- `scripts/message/test_top_level.py` — update fixtures and checks.
- `scripts/production/behavior_review.py` — replace the reviewer census with a job receipt.
- `scripts/production/rename_unit_test_support.py` — update fixtures and checks.
- `scripts/production/role_terms.toml` — remove the old terms and their document anchors.
- `scripts/production/staff.py` — validate role-specific parents and retire claims.
- `scripts/production/staff_test_support.py` — update fixtures and checks.
- `scripts/production/test_behavior_review.py` — update fixtures and checks.
- `scripts/production/test_broadcast.py` — update fixtures and checks.
- `scripts/production/test_roles_audit.py` — update fixtures and checks.
- `scripts/production/test_staff.py` — update fixtures and checks.
- `scripts/production/test_unit_phases.py` — update the phase report fixture for the retired seat.
- `scripts/production/test_worker.py` — update fixtures and checks.
- `scripts/production/test_worker_admission.py` — update fixtures and checks.
- `scripts/production/unit_phases.py` — remove the retired seat from the phase report.
- `scripts/production/worker.py` — admit the caller and complete a fresh job.
- `scripts/production/worker_admission.py` — validate the caller and job before staff publication.
- `scripts/statusline/test_statusline.py` — remove the unused legacy colors from the fixture.

**Workers:** 2 writers

- `impl` — hub: `scripts/direct/assign.py`. Own runtime code, configuration, package manifest and the designer brief.
- `test` — opens as impl. Own tests, fixture helpers, command text, guides and generated instruction sources.

**Constraints from prior phases:** Use Phase 9’s published keys for both roles. Keep the compatible reader available until final cleanup. Use the ordinary dispatch receipt from Phase 12. Use Phase 14’s numeric usage receipt. Give the new roles only their job documents.

**Acceptance gate:** Start each role from each parent on both families. Test the default, `'layout #1'`, and concurrent requests for that name. Verify a later job cannot read a private marker from the first. Retry the unregistered fixture at `scripts/astra/test_astra_review.py:88` from its original folder after a lost acknowledgment. Require one read-only native launch and one saved reply without a caller staff row. Verify a separate folder starts a separate job.

On both families, test one completed job and one interrupted job. Inspect the actual store path in each launch receipt, including any private root. Verify the store contains no session file or index entry that can restore the native ID. Invoke native resume with that exact store selection, original account and checkout. Also probe the normal account store if it differs. Require an explicit missing-session result. Exclude permission, authentication and network errors as proof. Confirm an ordinary named worker resumes through the same client. Use `scripts/herdr/worker_panes.py:1597–1603`. Verify caller access to the brief, reply or interruption notice, and final usage receipt. Repeat the group move with active jobs from the new launcher.

Run the four added suites for the direct command, showrunner guard, side pane and kill action. Check both registered showrunner hooks and the native read-only launch arguments. Check the board guide’s `designer` and `verification` mappings. Run `scripts.agents.test_restart` with an ordinary `review` dispatch as the successful Codex control. Keep the separate invalid `impl` profile and its refusal. Check the accepted review worker restarts exactly once. Run the Astra work, Astra review, worker admission, Berth hook and behavior review suites. Run the affected gate. Require the owner’s live guide receipt, both host cutover receipts and zero active callers of retired entries across tracked files, installed skills and the package manifest.

### Phase 16 — Recover from quota and account stops  · status: todo

**Depends on:** Phase 11

Phase 11 supplies the controller shared with the watchdog. Its ancestors publish account and staff state.

#### Work Order

**Goal:** Recover an exhausted member through the existing account policy and one move claim.

**Test roles.** Unit director and workers with simulated quota exhaustion and account capacity. Include two active test producers on separate native Claude and Codex accounts. Include a designer, a reviewer and an ordinary `worker.review` on local and peer fixtures.

**Spec:**

1. For continuing members, keep account selection, scheduled moves, numbered pins, credits-off stops and same-family worker fallback. Try an eligible same-family move before stopping. Recheck credits, capacity and the admitted claim immediately before stop. Keep the existing authorized no-worker behavior. Record unfinished work and restart it after an admitted hand move.
2. Resolve mixed pools and role eligibility from the registry and current owner. Nate selected manual family changes on December 5. After same-family recovery fails, retain the family until an operator selects another. Resume a continuing member’s pending claim after host loss. Show pending, failed and completed members separately.
3. Count each producer under its observed native account on the Accounts status board. Match the verified session and host to the current staff owner. Use the Claude process configuration or the Codex process home. Remove the shared family filters at `scripts/accounts/accounts.py:8303–8306,8378–8380`. Deduplicate by current owner and native session. Report missing native account evidence separately. Preserve the existing lifecycle status for inactive members.
4. Read Phase 3’s verified job binding for Claude and Codex sessions. Count active jobs under `designer` or `reviewer`. Count an ordinary `worker.review` under `workers`. Attribute each session once to its observed numbered account, model and effort. Ignore saved profiles and finished job bindings.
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

**Constraints from prior phases:** Use Phase 8’s family-scoped pins and Phase 11’s admitted claim. A watchdog observes Phase 3’s generation before acting.

**Acceptance gate:** Compare preview with actual recipients. Test zero weekly allowance, credits off, no capacity, a hand move, a stop race, quota refusal and unknown peer reach. Verify the saved family through exhaustion, recovery and the next authorized launch under the Phase 9 policy. Keep both live producers in the expected counts and models at `scripts/accounts/test_status_board.py:288–292`. Change the default from Claude to Codex with both producers active. Require each producer once under its observed account before and after the change. Read the status and Models tables on each fixture job’s launch host. Swap hosts and families. Check local counts, models and names with a fresh, stale, unreadable or absent peer. A peer-only job adds zero displayed roles, counts or names. Test peer payloads through the decoder separately. Read twice and require stable totals. End one job and require only its count to fall. Run `./scripts/lib/py -m unittest scripts.accounts.test_next_moves scripts.accounts.test_unit_watchdog scripts.accounts.test_accounts scripts.accounts.test_status_board` and the affected gate.

### Phase 17 — Use one Accounts move form  · status: todo

**Depends on:** none

The fixed request contract in Delegation Context and a fixture adapter allow an independent start.

#### Work Order

**Goal:** Use the same Accounts form to preview and submit account moves and profile moves.

**Test roles.** Producer, unit director and worker displayed in a private Accounts form. Include a fixture designer, reviewer and ordinary review worker.

**Spec:**

1. Use the existing move entry and member selection on desktop and mobile. Accept an account, a profile or both. Submit `remove_override` with the selected member. Preserve same-family destinations and accumulated move results.
2. Use one preview path and one submit action. Send scope, target and request ID through the shared contract. Keep one operation ID per member across retries. Clear the pending mark only after native proof matches the published target.
3. Use a fixture adapter until Phase 18 connects the existing HTTP route. Preserve account submission through the same form. Use List 2400’s baseline and revised mockup. See `~/rust/hanadocs/dwight/open-for-nate.md:5508–5515`.

**Files:**

- `scripts/review_links/accounts_page.py` — impl owns shared form, preview and pending state.
- `scripts/review_links/test_accounts_page.py` — test owns regression coverage for accounts page.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/accounts_page.py`. Own the files marked impl for shared form, preview and member rows.
- `test` — opens as impl. Own the files marked test for rendering and request fixtures.

**Constraints from prior phases:** None. Use the common request contract with fixture data.

**Acceptance gate:** Exercise both move types through the same form and submit control. Test selected, stale, pending, failed and proved members. Verify a removal changes the source to the inherited row. Change the fixture default and verify the next preview follows it. Check request IDs on retry. Run `./scripts/lib/py -m unittest scripts.review_links.test_accounts_page` and the affected gate.

Check desktop and mobile against the approved mockup. In a long, scrollable preview, verify actual and desired values, counts, destinations, eligibility and reasons. Check Add, Change and Remove through the same preview. Require the inherited source and effective profile after removal. Keep continuing members marked and counted as pending until native proof. Test saved settings, stale peers and stopped roles. Show the next-job settings for document roles. Check Models, Tokens, Moves, Faults and quota badges. Label the two job rows `designer` and `reviewer`. Exclude “held” from both labels. Show local counts for each job and a separate ordinary worker. Add a distinct peer-only job. Require identical displayed rows, counts and names with that peer available or unavailable.

### Phase 18 — Connect the Accounts move endpoint  · status: todo

**Depends on:** Phase 11, Phase 17

Phase 11 supplies the shared controller. Phase 17 supplies the form, its request fields and its tests.

#### Work Order

**Goal:** Submit all move actions through the normal Accounts HTTP endpoint.

**Test roles.** Unit director and worker with a member override in two private HTTP deployments.

**Spec:**

1. Wire preview and submit to the Phase 11 controller in `serve.py:4246,4296`. Accept account, profile, combined and explicit `remove_override` actions through the Phase 17 form. Preserve current account scheduling and clear-next-move fields.
2. Validate the action before mutation. For a continuing member, require its ID, preview ID and original request ID. For a named ad hoc profile, use its exact role key and the same request IDs. Allow an idle ad hoc profile to resolve without a staff row. Reject profile or account fields on removal. Return the inherited source, desired and actual values, revision and operation ID.
3. Use native proof to clear a continuing member’s pending move. A saved ad hoc profile applies to the next fresh job. Test a stale preview, delayed proof and retry through HTTP. Test the two-host integration in isolated deployments. Use a private copy of the published schema for the HTTP proof.
4. Remove an override through HTTP. Restart the reader and verify the row is absent. Change the role default and verify the next launch inherits it. Confirm an account schedule and another member’s override survive.

**Files:**

- `scripts/review_links/serve.py` — impl owns routing and field validation.
- `scripts/review_links/console.py` — impl owns actual and desired state.
- `scripts/review_links/test_accounts_page.py` — test owns shared form and receipt assertions.
- `scripts/review_links/test_serve.py` — test owns HTTP integration regressions.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/serve.py`. Own endpoint and console integration.
- `test` — opens as impl. Own the form and HTTP regression suites.

**Constraints from prior phases:** Use the controller from Phase 11 and the shared form from Phase 17. Their request and proof fields form the integration boundary.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.review_links.test_serve scripts.review_links.test_accounts_page` and the affected gate. Exercise every target and the existing account-only submission through HTTP.

### Phase 19 — Run the six-role acceptance pilot  · status: todo

**Depends on:** Phase 13, Phase 15, Phase 16, Phase 18

Phase 13 restores reservations. Phase 15 supplies fresh jobs, recovered dispatches and usage receipts. Phase 16 supplies quota recovery, local job counts and the compatible decoder. Phase 18 connects Accounts. Use the compatible reader that passed the first unit pilot.

#### Work Order

**Goal:** Prove matched switches for four continuing roles and fresh document jobs for the designer and reviewer.

**Test roles.** New pilot producer, showrunner, unit director, ordinary worker, ad hoc designer and independent ad hoc reviewer on both hosts.

**Spec:**

1. Verify the integration revision includes the built List 2401 footer. Exercise its read-only status resource. Compare observed native model and effort separately. Cover both families and both hosts.
   Before either publisher emits new role keys, install Phase 16’s compatible decoder on natedev and the Mac. Keep both publishers in legacy mode. Feed each installed decoder isolated old and extended documents through its normal fetch path. Verify fresh cache replacement and both job roles on each host. Record the host, executable revision and tested formats. Enable extended publication only with both matching receipts. Keep legacy publication if either proof is missing. Before downgrading a decoder, restore legacy output on both hosts and refresh both caches with that format. Verify one fresh extended exchange in each direction separately from the form.
2. Stage the accepted adapters in pilot launch paths on both hosts. Verify them against the installed registry revision. Restrict moves to the four continuing test roles. Give each ad hoc job a new test identity and an authorized caller. Use only new pilot staff rows and test work. Verify available capacity before any start. Keep group changes inside the private pilot configuration. Check each unit through console, roster and parent delivery. Check any existing bridge requirement for other pilot roles.
3. Run steps 1–9 of Pilot acceptance in Delegation Context. Record every matched pair, receipt, missing trial and failure. Require the median, p95 and every long-history trial to meet their matched controls.
4. Verify full transcript access, owner, native permissions and receipt count for each continuing role. Through the CLI and Accounts, change each ad hoc role’s next-job profile. Start distinct jobs on both families. Record each job ID, document inputs, effective profile, allowed outputs and reply. Verify that the other job’s history never enters the new session.
5. Have the test parents schedule matched work for each of the two observation windows. Start the first window after functional acceptance and schedule readiness on both hosts. Reserve distinct request IDs for each window. Record the host, role, caller, input digest, expected output, profile and scheduled time for each pair. Use equivalent private inputs and separate output paths.
6. In each window, assign one task per continuing role on each host. Assign one fresh job per document role on each host. Run the first window under the control profiles and the second under the comparison profiles. Match task, host, acceptance rule and time within the window. Each parent records the dispatch or job ID and supplies the acceptance receipt ID to the observer. Include the native usage reference for continuing roles and the usage receipt keyed by job ID for each fresh job. Keep earlier functional receipts separate.
7. Measure local baselines on both hosts. Start a private designer, reviewer and ordinary `worker.review` on each host with opposite family assignments. Keep them active for the local view checks. Release the document jobs separately and keep the ordinary worker active. Record each observation with the job ID.

**Files:**

- `scripts/production/test_role_family_pilot.py` — impl owns the new cross-role regression suite.
- `docs/as-built/agent-registry.md` — test owns the observed identity, reach and receipt evidence.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/test_role_family_pilot.py`. Own the executable regression suite.
- `test` — opens as impl. Own the documented pilot evidence and verify the live observations.

**Constraints from prior phases:** Use the proved unit, recovery, ad hoc job, quota, console and HTTP contracts. Phase 18 integration alone cannot prove real transfers.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.production.test_role_family_pilot` and the affected gate. Complete at least 20 matched pairs per direction. Apply the speed and history gates to the four continuing roles. Require the two document roles to pass the fresh-job and permission checks. Require both decoder receipts and fresh exchanges. Match each local display to its own active jobs and completion receipts with the peer unavailable. Verify both private schedules, their authorized callers and the observer’s read access before starting either window.

On each launch host, read installed Accounts status and Models. Render the installed form against those local results on the Mac without starting Studio. Require one increase per local role, account, model and effort. Match local session names. Count only the ordinary review worker under `workers`. Exclude a distinct peer-only job and its model. Disconnect the peer in the private transport and require identical displayed counts, models and names. After each document job finishes, require its local count to return to baseline.

### Phase 20 — Compare the two rollout observation windows  · status: todo

**Depends on:** Phase 19

Phase 19 supplies functional acceptance, the two private work schedules and the receipt handoff.

#### Work Order

**Goal:** Decide rollout eligibility from two measured 24-hour windows.

**Test roles.** Phase 19’s four continuing pilot roles and two fresh document roles on each host in each window. The Phase 19 test parents dispatch the work.

**Spec:**

1. Observe two consecutive 24-hour windows after functional acceptance. Record their exact boundaries and the two schedules. The observer reads the receipts and usage on natedev and the Mac. Only the test parents start the scheduled work.
2. Match each request to its caller, host and acceptance receipt. Verify the continuing staff ID or the fresh document job ID. Count only work started and accepted in its assigned window. Count each accepted request once. Record retries, extra work, failures, missing receipts and shared resource use separately. After job cleanup, join each job ID to its usage receipt and each continuing session to its dated role. Compare provider categories with the local and Mac ledger totals for all six roles. Deduplicate shared turns across sources.
3. Require at least one matched accepted pair for each of six roles on each host. This requires 12 accepted results per window, including four fresh document jobs. Require different job IDs across windows. Match the accepted outputs before comparing resource use. An incomplete pair makes rollout eligibility inconclusive. Report the shortfall and retain the pilot limit.

**Files:**

- `docs/as-built/accounts.md` — impl owns window measurements and measured resource changes.
- `docs/as-built/agent-registry.md` — test owns the cross-check of work receipts and resulting rollout limits.

**Workers:** 2 writers

- `impl` — hub: `docs/as-built/accounts.md`. Own the account and resource record.
- `test` — opens as impl. Own the independent receipt cross-check and rollout evidence.

**Constraints from prior phases:** Phase 19 owns the schedules and parent delivery. The observer has read-only access to receipts and usage. Both windows exclude production staff.

**Acceptance gate:** Reconcile both windows against the parents’ receipt IDs and installed usage totals. Require matching native and ledger counts for each token category, role, family and host. Treat missing, duplicate or incomplete usage as an inconclusive comparison. Publish the sample by role and host after the second window. Report rollout eligibility to Nate before wider use. Verify both as-built documents with `git diff --check`.

### Phase 21 — Remove the old role configuration  · status: todo

**Depends on:** Phase 9, Phase 20

Phase 9 supplies both installed publication receipts. Phase 20 finishes the two shared as-built guides and records both observation windows. Keep one compatible reader revision throughout those windows.

#### Work Order

**Goal:** All supported role commands, readers and fixtures use the approved `[roles]` form.

**Test roles.** New producer, showrunner, unit, workers, designer and reviewer in private copies on both hosts.

**Spec:**

1. Require Phase 9 receipts for both migration blobs on natedev and the Mac. Verify that each installed revision descends from that migration. Check both current files against their published revisions, including any later authorized change or removal of Phase 10’s pilot row. Finish open migrations and queued old-format edits before removing compatibility. At activation, reject stale writes against earlier revisions. Keep the compatible reader if either host lacks proof.
2. Remove the old reader, writer, family switches and migration-only code. Remove the `production`, `direct`, `director`, `design_roles` and `assignments` role sections, including family and options variants. Remove the old producer-default lookup. Keep `[role_service_tiers]` in `config/models.conf` and CLI tiers in `config/cli.conf`. Preserve catalogs, aliases, compact windows and creation records. Preserve recovery for ordinary publications.
3. Replace role syntax throughout command parsing, status, help, examples and maintained guides. Use `agents set-model` for role edits and the current CLI settings for CLI choices. Use the resolved worker key for new Claude pass records and missing-effort diagnostics. See `scripts/direct/assign_claude.py:224` and `scripts/direct/test_assign_claude_effort.py:25`. Keep catalog and tier operations. Regenerate installed skills from the command sources. Keep historical work receipts readable.
4. Delete fixtures and positive tests used only by the old reader. Convert fixtures shared with other tests to the new form. Use short invalid strings inside the refusal test. The shared loader and its old sample are at `scripts/lib/test_models_registry.py:30,107`. Retain coverage for the same launch, family, effort, tier and publication behaviors. Write `worker.implement` as `--called-task` in all three verification fixtures. Preserve the `impl` pass kind and existing wait and history checks.
5. Test an old-only file and a mixed file through the Python reader, shell resolver and public command. Require a nonzero exit naming the file, rejected section and required `[roles]` form. For example, report `models.conf: obsolete section [production.claude]. Use [roles]`. Verify zero writes, publication, launches and sends. Then test a valid new file through the same entries.
6. Deploy only the reader, callers and generated instructions. Compare the live hashes immediately before and after deployment on each machine. Preserve the current profiles and any later valid publication. Use only test staff for live probes. If a probe fails, restore the compatible executable against the migrated configuration. Verify Phase 15’s two cutover receipts before deployment. Preserve its completed job evidence. Repeat the edit and completion hook checks in private fixtures.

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
- `scripts/notify/review.py` — remove the old role lookup or edit.
- `scripts/production/add_showrunner.py` — remove the old role lookup or edit.
- `scripts/production/add_unit.py` — remove the old role lookup or edit.
- `scripts/production/add_unit_test_support.py` — convert the test setup or assertion.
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

**Constraints from prior phases:** Keep both Phase 9 receipts and the closed observation record from Phase 20. Preserve both live configuration files and the observed rollout results during strict-reader deployment.

**Acceptance gate:** Run `./scripts/lib/py -m unittest scripts.lib.test_models_registry scripts.lib.test_models_registry_fixture scripts.agents.test_models_conf_publish scripts.direct.test_assign_claude_effort` and the affected gate. Run `bash scripts/agents/test_models_config.sh` with private homes. Repeat the Phase 9 launch, pacer and named pin checks with the strict reader. Run the hold-history, hold-wait and token-wait tests. Verify newly recorded task keys through the public recorder. Exercise both CLI entry points and generated help. Run `git grep` across the entire tracked tree for retired sections, task literals, constructed prefixes and command examples. Classify each match, including matches outside this file list. Require zero active old-form writers, readers, instructions or positive fixtures. Keep refusal examples and historical evidence identifiable. Verify both host receipts and zero production member actions.

## Sequencing

The table supplies the proposed List titles and predecessor items. Use 1716 as the parent. Reconcile existing 2399 with the configuration and first-launch work. Use 2400 for the Accounts baseline and revised mockup. Link the implementation item to that record. Keep 2401 as a completed input. Reuse an existing item for equivalent work. Give each remaining work order its own List record. Use the Nix repository as the base for the Herdr item.

| Phase | Proposed List title | Depends on | Cost basis | Worker h | Phase elapsed h | Fixed wait h | Earliest start–finish h |
|---:|---|---|---|---:|---:|---:|---:|
| 1 | Read both registry formats through the normal CLI | — | M + 3.5F | 5.35 | 6.31 | 0 | 0.00–6.31 |
| 2 | Load role instructions, hooks and permissions | — | 5H | 2.93 | 3.49 | 0 | 0.00–3.49 |
| 3 | Route results and notices by staff identity | — | 0.5R + 0.5T | 3.74 | 3.79 | 0 | 0.00–3.79 |
| 4 | Resolve native starts, clones and pane publication | 1, 2, 3 | 0.5R + 0.5T + 1.5F + 0.5G | 5.47 | 6.30 | 0 | 6.31–12.61 |
| 5 | Keep named profiles through rename and transfer | 1, 3 | F + 2G | 3.93 | 5.19 | 0 | 6.31–11.51 |
| 6 | Guard terminal input in Herdr | — | H | 0.59 | 0.70 | 0 | 0.00–0.70 |
| 7 | Read and retain full cross-family history | — | D | 1.06 | 1.11 | 0 | 0.00–1.11 |
| 8 | Fence account moves and retain family pins | — | L | 8.94 | 31.70 | 0 | 0.00–31.70 |
| 9 | Publish the approved role configuration | 4, 5 | 4G + 4H | 9.00 | 11.24 | 0 | 12.61–23.85 |
| 10 | Prove the first live Codex unit | 9 | T + 2.5F | 2.47 | 3.72 | 0 | 23.85–27.57 |
| 11 | Perform one recoverable live switch | 6, 7, 8, 10 | G + D + 0.5T | 3.21 | 3.87 | 0 | 31.70–35.57 |
| 12 | Restore assignments and review artifacts | 11 | D | 1.06 | 1.11 | 0 | 35.57–36.68 |
| 13 | Keep Berth reservations and parent operations | 11 | B | 8.23 | 8.08 | 0 | 35.57–43.65 |
| 14 | Resolve console owners and attribute usage | 3 | V + G + D | 9.97 | 10.20 | 0 | 3.79–13.98 |
| 15 | Replace persistent design sessions with ad hoc jobs | 12, 14 | 2M + 3T + 1.5H + D | 11.33 | 11.86 | 0 | 36.68–48.54 |
| 16 | Recover from quota and account stops | 11 | 3G | 4.99 | 6.33 | 0 | 35.57–41.90 |
| 17 | Use one Accounts move form | — | M | 3.24 | 2.91 | 0 | 0.00–2.91 |
| 18 | Connect the Accounts move endpoint | 11, 17 | T | 0.97 | 1.29 | 0 | 35.57–36.86 |
| 19 | Run the six-role acceptance pilot | 13, 15, 16, 18 | 1.5T + 0.5H + 0.5F | 2.05 | 2.78 | 0 | 48.54–51.32 |
| 20 | Compare the two rollout observation windows | 19 | T | 0.97 | 1.29 | 48 | 51.32–100.61 |
| 21 | Remove the old role configuration | 9, 20 | 3M + G | 11.39 | 10.85 | 0 | 100.61–111.46 |

1. Start **1, 2, 3, 6, 7, 8 and 17** together. Prioritize 1, 2 and 3 for the first unit.
2. Start **4, 5 and 14** as their inputs finish. Phase 14 can start after 3.
3. Start **9** after 4 and 5. Verify named worker holds, all three quota notices, native tiers, pacer history, catalog warnings and director counts before publication. Start **10** after both hosts confirm publication.
4. Start **11** after 6, 7, 8 and 10. Use the compatible reader for the live switch. Start **12, 13, 16 and 18** as their inputs finish.
5. Start **15** after 12 and 14. Start **19** after 13, 15, 16 and 18. Require both cutover receipts. Verify both installed decoders before enabling the new wire format.
6. Start **20** after pilot acceptance and schedule verification. Run **21** last, after 20 closes the windows and Phase 9 supplies both machine receipts.

**First live unit.** The first accepted result follows **1 → 4 → 9 → 10** at **27.57 hours**. Phase 4 finishes at 12.61 hours. Phase 9 finishes at 23.85 hours if both hosts confirm publication. The estimate assumes current pool authority and available capacity on the selected numbered account.

**Critical path.** Phases **8 → 11 → 12 → 15 → 19 → 20 → 21** take **63.46 hours** of phase work. The account claim takes 31.70 hours and controls the start of the switch. The switch finishes at 35.57 hours. The two 24-hour windows bring observation completion to 100.61 hours. Final cleanup finishes at **111.46 hours**. Serial work takes **134.13 phase hours**, or **182.13 hours** with observation. Add native trial time and waits for capacity, admitted jobs, message disposition or host receipts.

**Shared files.** The registry follows 1 → 5 → 9 → 15 → 21. The pilot launcher follows 4 → 10 → 21. `scripts/agents/set_model.py` and `scripts/agents/stop_resume.py` take the live switch in 11 before cleanup in 21. The dispatcher follows 9 → 12 → 15 → 21. Phase 12 also finishes the pass recorder and turn-end hook before 15. The staff writer follows 3 → 5 → 11 → 15. Phase 14 reads Phase 3’s owner receipts and supplies usage to 15. The Accounts status reader follows 1 → 4 → 16 → 21. Its tests follow 4 → 16. Phase 17 precedes 18 for the Accounts form. The pacer and catalog sync follow 9 → 21. Phase 19 schedules the work measured in 20. Phases 20 and 21 both edit `docs/as-built/accounts.md` and `docs/as-built/agent-registry.md`. Cleanup follows the measured results and preserves both windows’ reader revision.

**Before assignment.** Dwight closed plan review on December 5 at 15:19 EST. Dwight runs greenlight and creates or reconciles all List records. He records their IDs and dependencies and presents the complete sequence to Nate before assignment. See `~/rust/hanadocs/dwight/open-for-nate.md:5523–5527`.

## Build resources

The cost basis uses ten completed phase records. Round 12 replaced the old T + F design-role phase with 2M + T + H. Phases 7, 8, 11 and 12 retain their allowances for continuing roles. Price live switch trials and fresh document jobs from the first native measurements.

Round 13 adds G + H to Phase 9 for quota and tier proofs. Phase 15 adds T + D for cutover and native session cleanup. Phases 19 and 20 each add 0.5T for scheduling and checking matched receipts. The encoder, mixed-group tests, strict reader cleanup and continuing-member quota tests fit their existing allowances. The additions total **5.25 worker-hours and 6.51 serial phase hours**. Use unrounded ledger seconds for all path totals.

Round 14 adds H to Phase 9 for the compatible pacer. Phase 15 adds T for consultation retries, exact-store probes and usage capture. Phase 16 adds 0.5G for producer counts. Phase 14 adds G + D for durable usage and collection on both hosts. The fixture and observation checks fit their existing allowances. These additions total **5.11 worker-hours and 6.27 serial phase hours**.

Round 15 adds 0.5F to Phase 1 for the combined CLI and 0.5G to Phase 4 for director counts. Phase 9 adds 0.5H for catalog warnings. Phase 11 adds 0.5T for combined retries. Phase 16 adds G for local and peer job counts. Phase 19 adds 0.5H for installed count checks. These additions total **3.87 worker-hours and 5.00 serial phase hours**. The other revised steps fit their existing allowances.

Round 16 adds 0.5F to Phase 1 for stale-catalog previews. Phase 9 adds H for quota notices. Phase 15 adds 0.5H for the owner’s guide. Phase 16 adds 0.5G for mixed decoder versions. Phase 19 adds 0.5F for installed decoder checks. The Phase 17 local display test fits its existing allowance. These additions total **2.31 worker-hours and 3.08 serial phase hours**.

Round 17 adds 0.5F to Phase 1 and 0.5F to Phase 10 for authoritative Mac pool reads. Phase 9 adds G for hold checks and 0.5H for credits-off notices. The restart fixture and live guide fit Phase 15’s allowance. The additions total **2.56 worker-hours and 3.43 serial phase hours**.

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
| Disk | Three tracked checkouts × 84.24 MiB, eight 64-MiB traces, two 1,626.66-MiB history copies and 2 GiB of native logs total about 5.9 GiB. Each extra checkout adds about 84.24 MiB before artifacts. Add 16 GiB per host for Herdr inputs, temporary files and outputs. |
| CPU | 46 focused batches × 313.5 CPU-seconds = 4.01 core-hours. Nineteen gates × 16 cores × 10 minutes = 50.67 core-hours. Clients add (100.90 + 134.13) × 0.04 = 9.40 core-hours. Two package builds add 2.00 core-hours. The total is about 66.08 core-hours. |
| Memory | Four Codex clients × 148.1 MiB and one Claude client × 478.6 MiB use about 1.05 GiB. Eight 128-MiB test processes bring one focused group to 2.05 GiB. Add 2–8 GiB per concurrent 16-process gate. Reserve 10 GiB per host for a four-job Herdr build. Scale peak capacity with concurrent groups. |
| AWS | Local execution adds $0. Nineteen cloud gates at $0.483 per box-hour cost $1.53 for ten minutes each or $4.59 for thirty minutes each. The $76.21 monthly inventory floor has zero delta. Measure storage and network charges separately. |

Use `docs/as-built/verify-test-cost.md:29–45`, `config/aws_target.conf:29,33`, `scripts/aws_target/run_cost.py:236`, and `/etc/nixos/modules/linux/jobserver.nix:116–123` for cost assumptions. Measure peak memory and disk separately on Linux and Darwin. The 31.70-hour account claim estimate includes historical contention. Actual lock wait, available units and host windows can change the critical path.

**Pilot cost.** Warm local replay measured transport only. The Claude source had 93,472,092 bytes across 1,427 pages. It took 0.4758 wall seconds and 0.4537 CPU-seconds. The Codex source had 1,003,820 bytes across 16 pages. It took 0.0053 wall seconds and 0.0049 CPU-seconds. Both reconstructed digests matched. Sources were Claude `c1608874-f0b6-4c9e-a8bd-db6a365c7b81.jsonl:1` and Codex rollout `01a23f72-0843-70b2-a5f6-f17b485c604b:1`. A 16-KiB packet at four bytes per token adds about 4,096 input tokens before requested pages or instructions. Price continuing-role trials by measured switch-plus-control cost times the remaining pairs. Price ad hoc jobs by the measured fresh launches and document inputs. Measure cold, remote and long-history trials separately. Record actual native input, cache, output, bytes, pages, CPU and time to first safe work.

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

## Open questions

None. Nate chose the keys `designer` and `reviewer` on Dec 5 14:20 EST.

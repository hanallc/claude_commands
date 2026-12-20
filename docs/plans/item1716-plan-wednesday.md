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

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family. The new session reads what the old session holds since its last compaction: the summary, where one exists, and the later turns. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** These phases use installed services or files: Phases 6 and 7; pugsley phase 4; morticia phases 6, 7 and 8. pugsley phase 4 closes old admissions, retires drained roles and verifies the owner’s live guide. morticia phase 6 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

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
| 1, 6, morticia 2 | Registry and publication. `scripts/lib/models_registry.py:199,264,587–645,700–749`, `scripts/lib/registry_rows.py:35–46,68,132`, `scripts/lib/conf_fixture.py:629`, `config/models.conf:10–116`, `config/cli.conf:1–23`. |
| 1, 9, morticia 2, gomez 2 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 1, morticia 2 | Key encoding and parent changes. `scripts/production/staff.py:1318,1747–1752,2989–3032,3140–3150`, `scripts/agents/shutdown.py:4018–4024`, `scripts/production/transfer_unit.py:27–55`, `scripts/production/test_transfer_unit.py:92–139`. Demotion and restoration use `scripts/production/demote_showrunner.py:57–74,220–223,285–287,357–364`. |
| 1, 6 | Migration of both configuration files. `scripts/lib/models_registry.py:271–286,530–567`, `scripts/lib/waiting_rows.py:549–577,723–731,862–934`, `scripts/agents/test_models_conf_publish.py:243–273`, `scripts/cli_agent/cli_agent.sh:18–46`. |
| 5, 6, 7 | New unit selection. `scripts/production/add_unit.py:513–523,1129–1130,1390–1416` checks the account before resolving the profile. `scripts/accounts/accounts.py:2506–2516,2656–2659` requires the configured Claude account. `scripts/agents/member_launch.py:187–200` selects the routine Codex account. |
| 5, pugsley 1, gomez 2 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 5 | First launch, clone and restart. In `scripts/agents/`, inspect `member_launch.py:89–201`, `producer_lifecycle.py:105`, `producer_transfer.py:21,73`, and `pane_record.py:259,307`. See `scripts/production/add_unit.py:522,785,883,903,1048`, `add_showrunner.py:189,229,237`, `session_labels.py:30`, and `commands/agents.md:44–79,166–178`. |
| 1, morticia 2 | Normal CLI and ownership. `scripts/agents/shutdown.py:839–842,1062–1065,3899–3918`, `scripts/agents/set_model.py:493`, `scripts/agents/test_shutdown_cli.py:287,6185–6195`. |
| 5, 7 | Producer fork and publication. `scripts/agents/clone_session.py:226–231`, `scripts/herdr/pane_launch.py:880–899`, `scripts/agents/restart.py:964–1002`, `scripts/agents/stop_resume.py:674,2470,3942`. Unit reach uses `scripts/production/add_unit.py:435,879–884,1060–1096,1365–1367,1480–1483`. |
| 8, gomez 1 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |

**Pilot acceptance.** morticia phase 6 owns steps 1–9. Apply the timed switch trials in steps 1–8 to the four continuing roles. Test fresh document jobs separately in step 9. morticia phase 7 owns step 10.

1. Measure one native switch and one matched account move in each direction before pricing the remaining pilot.
2. Start both timers at the operator request. Stop each timer at the first verified action on the assigned work.
3. Include configuration publication, host confirmation, the catch-up read, stop, start and ownership proof. Record pane readiness separately.
4. Run at least 20 matched pairs per direction. Match role, work, host, turns since the last compaction and starting state.
5. Cover both hosts, busy and idle members, and members with and without a compaction.
6. Require median and nearest-rank p95 times to equal or beat their matched account controls in each direction.
7. Per direction on each host, test the member with the most turns since its last compaction. Include a Codex member that moves directly after a compaction.
8. Require each long trial to meet its own matched control. For 20 trials, p95 uses result 19.
9. Record failed and unproved attempts. For the four continuing roles, verify ownership, permissions, receipt counts, and that the new session has the summary, where one exists, and the turns since the last compaction. For each ad hoc role, verify a fresh session, the document inputs, the write limits and one reply under each family.
10. Compare matched work in two consecutive 24-hour windows after functional acceptance. morticia phase 6 test parents schedule fresh work for each window. morticia phase 7 reads their receipts.

On December 4, 33 account moves succeeded, with a 31.9-second median and a 116.1-second p95. Their timer ended at the move result. Use fresh controls with an actual work receipt. The source is ~/.local/state/accounts/move-progress/ on natedev.

## Phases

### Phase 1 — Read both registry formats through the normal CLI  · status: done

#### As-built

- `scripts/lib/registry_rows.py` holds the one component encoder (`encode_component`, `decode_component`) and `parse_role_key` → `RoleKey`. Every canonical role row is validated. Malformed or noncanonical keys are refused.
- `scripts/lib/models_registry.py` reads the installed format and the approved `[roles]` format. One launch snapshot binds `config/models.conf` and `config/cli.conf` and passes to child processes through `MODELS_LAUNCH_CONFIGURATION` (`_encoded`, read by `operation_environment.decode_model_configuration`). A normal snapshot reads `cli.conf` once and starts no Git process. `preview_snapshot` freezes the catalog and does not synchronize.
- The owner is `ProfileOwner = RoleDefaultOwner | AdHocProfileOwner | EnrolledProfileOwner | ProspectiveUnitOwner`. `resolve_profile_owner(role, selector, record)` resolves a selector. `prospective_unit_owner(name, parent_id, launch_intent, record)` binds an unclaimed unit address. `resolve_owned_profile(owner, snapshot)` resolves with the owner’s verified addresses. `resolve_profile(role, name, parent, staff_id, task, snapshot)` takes no owner and ignores bare unit overrides.
- Conditional edits: `prepare_profile_edit(role, owner, task, snapshot, replacement)` and `apply_profile_edit(edit, current_owner)`; `prepare_group_profile_edit(targets, snapshot, changes, *, role)` and `apply_group_profile_edit(edit)`. They check row values, fallbacks and owner under the registry lock. Group edits also check named override rows (`is_named_profile_key(key, role)`). A retry confirms an already published edit. During a running merge, an edit is checked against the live registry and saved there with a deferred result; the merge publishes it. An edit inside a staff profile operation returns an unconfirmed result and writes nothing.
- `agents set-model ROLE MODEL [EFFORT]` accepts `--member`, `--account`, `--request-id`, `--preview-id`, `--dry-run` and `--remove-override`. A dry run makes zero writes, publications, native actions or sends. The preview ID binds scope, request ID, the selected key, the stable owner identity (staff ID or ad hoc name) and the frozen revisions; a retry reuses the same request and preview IDs. In both formats, `--request-id`, `--preview-id` or `--dry-run` selects the preview path and the conditional save; a plain group edit uses the ordinary save.
- Preview reads the workers pool authority in memory with `read_authoritative_role_map()`, without the cache write or cached fallback. An unreachable authority reports an unverified account and refuses submission. `profile_preview_account` checks an explicit label against the authority’s selection.
- `quota_alert.codex_work(assignments)` counts canonical `[roles]` workers as Codex work. List 2399 removed the automatic switch and its `switchable_only` argument.

**Files:**
- `scripts/lib/models_registry.py` — snapshots, owner types, resolvers and conditional edits.
- `scripts/lib/registry_rows.py` — component encoder and role row validation.
- `scripts/lib/conf_fixture.py` — legacy and current configuration fixtures.
- `scripts/agents/models_config.sh` — shell resolver; `_agents_resolve_profile_from_table KEY FALLBACK UNIQUE_NAME`.
- `scripts/agents/set_model.py`, `scripts/agents/shutdown.py` — the public `set-model` operation and parser.
- `scripts/agents/default_models.sh`, `scripts/cli_agent/cli_agent.sh` — snapshot-bound CLI reads.
- `scripts/accounts/accounts.py`, `scripts/accounts/role_map.py` — authoritative pool read and preview account check.
- `scripts/whoami/quota_alert.py` — canonical worker profiles in quota reads.
- `commands/set_model.md`, `commands/default_models.md`, `commands/agents.md` — usage and retry instructions.

**Binds later work:** A bare `unit.NAME` row applies only when uniqueness is verified; the shell resolver uses it only when `UNIQUE_NAME` is `1`. `prepare_profile_edit` moves an existing bare override only while it edits the newcomer’s own row. `member_launch.configured_launch` still reads the role map again. Live `config/models.conf` has no `[roles]` section.

**Gotchas:** `member_launch.codex_command` emits `model_reasoning_effort=""` for an empty effort. Readers of `MODELS_LAUNCH_CONFIGURATION` outside `models_registry` must decode the current encoding.

### Phase 2 — Repair the Phase 1 checkpoint gate failures  · status: done

#### As-built

- `decode_model_configuration(encoded)` in `scripts/lib/operation_environment.py` is the one decoder of `MODELS_LAUNCH_CONFIGURATION`. It returns `ModelOperationSnapshot(path, text, cli, frozen_catalog)`. It accepts the current four-part shapes and the legacy `[path, text]` shape, and raises `ValueError("invalid model configuration; start a new operation")` for any other shape.
- `CliConfiguration` and `UncapturedCliConfiguration` live in `operation_environment`; `models_registry` re-exports them and decodes snapshots only through the shared decoder. The encoding is unchanged.
- `inherited_registry_text` in `scripts/direct/pass_record.py` returns the decoded text, so `config_digest` records the inherited snapshot for each worker launch. `pass_record` does not import `models_registry`.
- The restart, progress-history and quota-alert tests build expected snapshots through `models_registry.launch_configuration(...).environment({})` and use private registry fixtures, not live configuration.

**Files:**
- `scripts/lib/operation_environment.py` — the shared snapshot decoder and its tuple types.
- `scripts/lib/models_registry.py` — encoder side; re-exports the CLI configuration types.
- `scripts/direct/pass_record.py` — inherited snapshot text for the configuration digest.
- `docs/as-built/staff-accessors.md` — lists `scripts/lib/models_registry.py` as a staff reader.

**Binds later work:** A new snapshot shape needs a branch in `decode_model_configuration`; shell children receive the same variable from `scripts/agents/models_config.sh` and `scripts/direct/assign.py`.

**Gotchas:** A test that builds `LaunchModelConfiguration` positionally or compares a raw `[path, text]` value breaks at each encoding change; build expected values through the public snapshot API.

### Phase 3 — Repair the producer review of Phases 1 and 2  · status: done

#### As-built

- `agents set-model ROLE MODEL [EFFORT]` accepts `--account`, `--request-id`, `--preview-id` and `--dry-run`. Only `--request-id`, `--preview-id` or `--dry-run` selects the preview path and the conditional save.
- `astra-designer` and `astra-reviewer` without those options save the next job's default through `edit_base`: the Codex catalog refresh runs, the usual result lines print, and current jobs keep their profile. An ad hoc preview reads no role map; its account is selected at job start.
- A group edit updates every live session of the role, including a member with a named row.
- `--member` and `--remove-override` do not exist. `prepare_profile_edit`, the owner types and the shell resolver remain for the native starts phase.
- `save_registry` with deferred publication (`MODELS_CONFIG_PUBLISH=0|later`) saves a conditional edit locally. `models_registry.py role-store` saves any valid role key through `_store_role_profile`. `--account` is accepted without a member.

**Files:**
- `scripts/agents/set_model.py`, `scripts/agents/shutdown.py` — the `set-model` operation and parser.
- `scripts/lib/models_registry.py` — `_store_role_profile` and the conditional save.
- `commands/set_model.md`, `commands/agents.md`, `docs/as-built/agent-registry.md` — usage and the `[roles]` description.

**Binds later work:** `--member` and `--remove-override` return only with a start reader of `producer.NAME`, `unit.NAME` and `showrunner.NAME` rows (List 2279: a saved value that no start reads is a fault).

**Ruled out:** CLI refusals that no plan line or nate statement asks for.

### Phase 4 — Repair the second producer review  · status: done

#### As-built

- `agents set-model astra-designer|astra-reviewer MODEL [EFFORT]` without preview options runs `_apply_default`, as on main: it saves the default, updates the live design sessions and prints each failure.
- The parser accepts `--account` only with `--dry-run`; otherwise argparse gives the usage error `--account requires --dry-run`.
- `models_registry.py role-store` writes only role default keys through `prepare_profile_edit` and `apply_profile_edit`. A named key fails the owner check (`profile owner does not own ...`).
- `prepare_profile_edit` takes only a `ProducerProfile` replacement, and `apply_profile_edit` takes the owner value. The override removal types do not exist.

**Files:**
- `scripts/agents/set_model.py`, `scripts/agents/shutdown.py` — the plain ad hoc path and the `--account` parser rule.
- `scripts/lib/models_registry.py` — `role-store` and the profile edit without removal.

**Binds later work:** The native starts phase restores `--member`, `--remove-override`, the override removal types and the `role-store` named write with their start reader.

**Ruled out:** A save-only path for designer and reviewer defaults; a plan spec is not nate's word.

### Phase 5 — Resolve native starts, clones and pane publication  · status: done

**Depends on:** Phase 4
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
5. Before enrolling a second unit with the same bare name, preserve the existing owner’s bare override under its qualified key. Add a rekey-only row transaction to `scripts/lib/models_registry.py` for this move. It writes no row for the newcomer, so the newcomer inherits. Use the enrollment revision as a precondition. Recheck both under the claim. On conflict, keep the new enrollment pending. Never give the newcomer another member’s profile. Start both namesakes through the normal unit launcher and compare their actual profiles.
6. Test child showrunners, ordinary units, standby, style and merge units with fixture configurations. Preserve the existing Claude bridge and Code Mode behavior. Verify a failed bridge check prevents staff owner publication. Exercise the Codex pilot path without requesting Remote Control or waiting for a bridge.
7. Count a running unit or showrunner under its observed numbered account and native model in Accounts. Resolve the staff ID and generation across both native scans before using the stopped fallback at `scripts/accounts/accounts.py:8329–8345`. Deduplicate staff and pane evidence. Preserve verified paused and stopped states. Report incomplete reach as unknown.
8. Add `--member` and `--remove-override` to `agents set-model` with this phase's named start readers. Restore the override removal types and the `role-store` named write with them. A saved `producer.NAME`, `unit.NAME` or `showrunner.NAME` row must reach the next start and the live session check. `set-model producers MODEL EFFORT` must still update every live producer that has no named row.

**Files:**

- `scripts/lib/models_registry.py` — impl owns the rekey-only transaction and the role profile type.
- `scripts/agents/set_model.py`, `scripts/agents/shutdown.py`, `commands/set_model.md`, `commands/agents.md` — impl owns `--member` and `--remove-override`.
- `scripts/agents/test_set_model.py` — test owns the member options against the named start readers.
- `scripts/lib/test_models_registry.py` — impl owns rekey, conflict and native-default effort regressions.
- `scripts/agents/member_launch.py` — impl owns native launch intent and adapter. The normal launch (`configured_launch` → `staff_launch_settings`) reads the destination profile: the named `[roles]` profile of the member's current row in the current registry snapshot (handed over from morticia phase 2).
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
- `scripts/accounts/accounts.py` — test owns native director discovery, account attribution and the launch wrapper’s use of the bound launch intent.
- `scripts/accounts/test_status_board.py` — test owns both native director roles and their per-session model evidence.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/member_launch.py`. Own the launch intent, native fork and producer lifecycle files marked impl.
- `test` — opens as impl. Own the files marked test for parent launches, pane publication, admission and Accounts.

**Constraints from prior phases:** Use Phase 1’s owner key, morticia phase 1’s permission report and pugsley phase 1’s verified address. These are on `familyplan-worktree` before this phase starts: pugsley phase 1 and morticia phase 1.

- **Owner API.** `ProfileOwner` in `scripts/lib/models_registry.py:340–369` is a union of `RoleDefaultOwner`, `AdHocProfileOwner`, `EnrolledProfileOwner` and `ProspectiveUnitOwner`. Build a new unit’s owner with `prospective_unit_owner(name, parent_id, launch_intent, record)` before admission. Resolve an enrolled owner with `resolve_profile_owner(role, selector, record)`, then `resolve_owned_profile(owner, snapshot)`. The six-argument `resolve_profile` ignores bare unit overrides; do not use it for a named unit.
- **Shell resolver.** `_agents_resolve_profile_from_table KEY FALLBACK UNIQUE_NAME` in `scripts/agents/models_config.sh:213` uses a bare `unit.NAME` row only when `UNIQUE_NAME` is `1`. Every shell caller passes the verified uniqueness.
- **Conditional writer.** `prepare_profile_edit(role, owner, task, snapshot, replacement)` and `apply_profile_edit(edit, current_owner)` check row and owner preconditions under the registry lock. It moves an existing bare override only while it edits the newcomer’s own row. Spec 5 needs a rekey-only transaction in the same module that leaves the newcomer inheriting.
- **Account authority.** `read_authoritative_role_map()` at `scripts/accounts/accounts.py:2035` reads the workers pool without the cache. `profile_preview_account` at `accounts.py:2043` checks an explicit label against that selection. `member_launch.configured_launch` (`scripts/agents/member_launch.py:208`) still reads the role map again, and `accounts.py:1973` calls it. Both must consume the bound launch intent, including its verified login and home.
- **Native effort.** `member_launch.codex_command` at `scripts/agents/member_launch.py:61–81` emits `model_reasoning_effort=""` for an empty effort on both configured and sandboxed starts. Replace `ProducerProfile` for role profiles with one role profile type that has an explicit native-default effort variant and a configured-effort variant. Pass no effort argument for the native default.

**Acceptance gate:** Set the default producer to Claude and a named producer to Codex. Launch, publish, clone and resume through their normal entries. Observe one Codex fork and its own staff ID. Verify the expected native owner and an unrelated producer’s default. Check a preconfigured clone and a clone that inherits its default. Repeat with the families reversed. In a launch fixture, keep the Claude units account configured. Launch a named Codex unit on the numbered Codex workers account. Verify its native home. Refuse a wrong-family account before any write or native start. Open the normal Accounts status and Models readers in a private fixture. Keep the configured Claude accounts and their live controls. Place the two Codex directors on observed numbered accounts with distinct native profiles. Require each director once under `units` or `showrunners`, with its live status, model and effort. Require zero stopped Claude entries for the two Codex owners. Use ordinary workers for the per-session worker controls at `scripts/accounts/test_status_board.py:221–233`. Through the normal launcher, test a unique bare override, an ambiguous bare selector and both qualified namesake keys. Launch a second namesake without `--profile` and require it to inherit; force a rekey conflict and require a pending enrollment. After intent creation, cut the authority and, separately, change the selection; retry the same intent and require zero native starts until the bound selection returns. Capture native Codex arguments for an empty effort on configured and sandboxed starts and require no `model_reasoning_effort` argument. Run `./scripts/lib/py -m unittest scripts.lib.test_models_registry scripts.accounts.test_status_board scripts.agents.test_clone_session scripts.herdr.test_pane_launch scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.agents.test_member_launch scripts.production.test_add_showrunner` and the affected gate.

### Phase 6 — Publish the approved role configuration  · status: in progress (6a code step done; 6b publication open)

**Depends on:** Phase 5
**Waits for:** morticia phase 2 on `familyplan-worktree`.

**Split (familyplan, 2026-12-07).**
- Part B (specs 1, 6, 12, 13, 15, quota) and part A (specs 16, 17, `/default_models`) are built by pugsley on `pugsley-w6b` and `pugsley-w6a`.
- Part F (the Phase 7 code) is built by morticia on `morticia-pf`.
- 6a (this unit): specs 3, 4, 5, 7, 8, 9, 10, 11, 14 in code and private fixtures. No installed config changes. With no `[roles]` section, every reader runs main's path.
- 6b: spec 2 and the two-host proofs. It needs nate's go. The Mac half waits for the Mac.

**6b entry work.** Fix these closure-review findings before the migration preview runs on a live copy:
1. The preview checks each worker only for its saved pass. It must check every pass a worker can run.
2. The preview compares a Codex worker's saved home. The installed hold check uses the group account; compare that.
3. The offline preview reads worker pins over SSH. Make it read local data only.

Brain's preview conditions (2026-12-07 17:10) must pass before brain takes go item (a) to nate:
4. For producer, showrunner, unit, designer and reviewer, the four worker passes in both families, and each CLI task: resolve by the old route on the text before and by the [roles] route on the text after. Compare family, model, effort and tier. Refuse on any difference.
5. The publication always runs this preview against the live HEAD. No journal skips it.
6. One test for each role that changes one value and requires the refusal.
7. One list for nate of what [roles] does not carry (for example the [direct.claude] pair of the family not assigned), with the code that still reads it.

**Follow-up (minor).** A fresh assignment with explicit options reads the registry again after a catalog refresh.

**Follow-up (publication).** `save_compact_window` (`scripts/lib/models_registry.py:1376–1393`) adds a new role `compact_window` row with no format comment until a catalog sync runs. Put the comment in that writer before the role configuration is published again (brain, 2026-12-08).

**Old readers the 6b migration removes** (brain's list from the gomez 38dde6dc7e review; line numbers at that tip). Remove them in the last 6b step, after both hosts record proof of the new pair (spec 10). The compatible reader stays until then. gomez Phase 11 already removes the setting-less `[roles]` row reader and can move some lines.
1. `scripts/lib/registry_rows.py:113-123` `role_row_key` (old `[roles]` row, `[role_service_tiers]`, `[compact_windows]`), `:175-182` `role_write_address` with `role_first=False`, and `:213`.
2. `scripts/lib/models_registry.py:1272-1374`, the `COMPACT_WINDOWS` code and its old writer at `:1373-1374`; `:1856`; `approved_roles` at `:62` and `:1882-1886`.
3. `scripts/agents/models_config.sh:327`, `:865`, `:1577-1587` and `:1607`.
4. `scripts/agents/default_models.sh:149`.
5. `scripts/agents/set_model.py:583-604`, `:728`, `:834` and `:1160`: the branches that are not role-first.
6. `scripts/production/staff.py:4799`.

Each legacy section, removed or kept:
- `[producer_defaults]`, `[assignments]`, `[production.*]`, `[design_roles.*]` and `_legacy_tier`: removed. The migration carries each value into role-first rows, and spec 16 moves the `/default_models` writers.
- `[direct.options] codex_service_tier` and its task forms: removed. Spec 4 carries them into the role-first tier rows.
- `[direct.claude]` and `[direct.codex]`: kept. They are the only place for the alternate-family worker pairs (`models_config.sh:837`).
- `claude_account` and `claude_account.TASK` in the options sections: kept. They hold account policy, not a role profile (`models_config.sh:870-871`).
- `[claude.agents]`, `[codex.agents]`, `[claude.families]` and `[codex.families]`: kept. `models_config.sh` reads them for model checks and alias resolution (`:538`).
- `[claude.context]`: kept. `scripts/hooks/context_usage.py:280` reads it.
- `[producer_creations]`: kept. `scripts/agents/producer_creation.py:118` reads it.

New refusals the preview and publication add (named for nate):
1. `scripts/herdr/worker_panes.py:1640`: the preview refuses on a host that does not hold the role map, because worker account pins are unavailable there.
2. `scripts/lib/models_registry.py:2305`: publication refuses when the requested base differs from its journal entry.
3. `scripts/lib/models_registry.py:2347` and `:2363`: publication refuses when the local configuration revision differs from the preview.
4. `scripts/lib/models_registry.py:1787`: the preview refuses a unit director default that resolves to a family other than Claude.

The go ask states what the preview reads: the login email file and the model catalog cache of each Claude account home, and the output of `claude --version`. The preview makes no write and no network call. A pass on natedev does not prove the Mac.

The byte comparison against main leaves out one shell test row, `0|direct.test fast|worker-tier` in `scripts/agents/test_models_config.sh`. Main writes `[direct.options] codex_service_tier.test`; the role-first form writes `[role_service_tiers] worker.test` by design.

Phase 5 supplies named launch and clone readers. morticia phase 2 protects named rows during rename and normal parent transfer. Both consume the compatibility reader from Phase 1.

#### Work Order

**Goal:** Publish the role and CLI configurations together in one recoverable revision.

**Test roles.** Producer, showrunner, unit, workers for all four pass types, designer and reviewer in two private checkouts.

**Spec:**

1. Exercise the quota refusal call and both registry writes at `scripts/whoami/quota_alert.py:3685,1240,1381`. Disable automatic family edits on refusal, credits-off exhaustion, scheduled fallback and recovery. Close pending legacy switches and restorations once. Record their original IDs or state identity and disposition. Suppress replay of their family edits. Preserve the currently saved family, including an operator edit since the fallback.
2. Before publication, deploy the compatible quota handler, notice catalog, Codex pacer, catalog sync, both dispatch entries and Phase 5 Accounts reader on both hosts. Verify each active entry uses that revision. Drain earlier quota and catalog writers before taking the base snapshot. Keep manual family selection active through recovery. Preserve same-family account recovery. Only an operator request can change the saved family.
3. Build `[roles]` with the four continuing role types and two ad hoc role defaults. Use the final keys `designer` and `reviewer` and retain `role.name` overrides. The config comment above the two rows says: A call for a designer or a reviewer asks for a high end design or a high end review. Preserve each effective family, model and effort during conversion. Keep catalogs, compact windows and unrelated settings. Move CLI-only choices into `config/cli.conf`. Use example overrides only in fixtures.
4. Map role Codex tiers into role-first `[roles]` rows (`<role>[.<instance>].service_tier`) in `config/models.conf`. Map each old function default to its corresponding role defaults. Map each task override to its canonical role key. For example, `[direct.options] codex_service_tier=flex` becomes `worker.service_tier=flex`. Its `codex_service_tier.impl=fast` becomes `worker.implement.service_tier=fast`. Try the worker pass tier, then the worker default, then the native setting. Preserve explicit `default`, `pace` and dormant Codex tiers on Claude roles. The old reader uses `scripts/agents/models_config.sh:610–641`.
5. Compare current and candidate settings offline for every installed profile, worker pass, exception and CLI task. Verify named launch, rename and transfer on both hosts. Preserve the ordinary unit default, unrelated drafts and staged files. Build both files against the same base. Move CLI family overrides and CLI tiers to `config/cli.conf`. Show both diffs and effective settings in the preview.
6. Before publishing, run the real quota entry points against each private configuration format. Repeat with a pending switch and with a pending restoration. Seed saved Codex and Claude families in separate tests. Reload state between exhaustion and recovery. Compare the saved rows after each event. Require zero family edits and zero cross-family starts. Launch the next authorized worker from a fresh process. Match its native family to the saved row for each case. Supply the frozen account selection to the refusal handler. Fail the test on a second account lookup. Verify the supplied selection and saved family survive refusal. Replace the switch assertion at `scripts/whoami/test_quota_alert_claude.py:788–796`. Record the handler revision and proofs for both hosts. Hold publication if either proof is missing.
7. Use a legacy fixture with different families for interactive and merge tasks. Interrupt before publication, after remote acceptance and between the two local file writes. From a fresh process, run `cli_agent.sh` and `cli_agent.sh merge_branch` with fixture native executables. Record the selected family and arguments before and after retry. Require the old or new complete pair and one migration commit. Test worker tier arguments against both formats before live publication.
   The pacer reads `direct.options` at `scripts/whoami/codex_pacer.py:445–451`. Read the worker default from the same configuration snapshot as the launcher. In each format, run a private pacer tick and read its status and saved history. Set the worker tier to `fast` and the native default to a different tier. Require status to show `fast` as the registry tier and history to record `fast` in that time slot. Test inheritance and a fixed `pace` decision. Verify a pass override changes that launch without replacing the recorded worker default. Keep per-pass launch tiers separate from the pacer’s worker default. Preserve native thread overrides and the existing history buckets for `flex` and `default`. Repeat after migration and restart. See `scripts/whoami/codex_pacer.py:299–310,489–499`.
8. Add a two-file publisher to `scripts/lib/models_registry.py` for this migration. Anchor it on `_registry_commit` at line 1097; the Phase 1 conditional publisher writes only `models.conf`. Read the base pair with `_read_configuration_pair` at line 167, which already reads both files from one committed revision. Stage only the intended changes in `config/models.conf` and `config/cli.conf`. Write one tree and one commit. Keep ordinary single-file saves on their existing path.
9. Journal the migration ID, parent, two before hashes, two candidate blob IDs and target commit. Publish one conditional branch update after both hosts confirm named worker holds, quota behavior, rendered notices, launch tier, pacer history, catalog warnings and native director counts. Check the remote tree after a lost acknowledgment. If the recorded migration commit is in the remote history, verify its two blobs and finish the same operation. If the tip advanced, check preconditions for both files before retrying. Preserve concurrent edits or return a conflict.
10. Reconcile both paths under the shared checkout lock and recovery marker. Readers use the last complete pair until the new pair is ready. Verify both blobs, the revision and effective CLI selections on each host. Record both host names, the deployed reader revision, configuration hashes and successful reads. Keep the compatible reader while any host lacks proof. On failure, recover the last complete pair under the journal.
11. Read active Codex assignments from the same configuration snapshot as the launcher. Support legacy task pairs and `[roles]` triples for defaults, worker passes and encoded member names. Test `scripts/agents/test_sync_codex_catalog.sh:424–437` with private homes and a cache missing a pinned slug. Run the sync entry once per format. In the new format, pin `worker.implement` and `reviewer.layout` to `codex:gpt-retired:high`. Require one warning per affected key and one retained `[codex.agents]` row with its previous efforts. For the named pin, require a valid correction such as `agents set-model reviewer astra xhigh --member layout`. Retain legacy warning guidance, alias resolution and failure when the previous catalog row is absent. Require zero pin warnings for current aliases and Claude assignments. Record the two format results and active sync revision on each host.
12. Update the paid-credit forecast and refusal notices for manual family selection. Correct the destination at `scripts/whoami/quota_alert.py:2091` and the refusal text at `scripts/notify/push_catalog.py:509`. Remove automatic Claude destinations from new and retried quota advice. Preserve valid same-family moves, queued moves and known reset times. Keep the phone forecast limited to balance and run-out information. Name the refusing account, actual work state and existing credit action in the refusal. Update the catalog examples and both quota guides. Keep `/quota_refresh` silent and report the observed account state.
13. Capture `quota.codex_credits_forecast` and `quota.codex_refused` from the quota entry points before publication. Use `push_texts.render_entry` with the registered catalog. Check each title, body and action. Test paid credits with no eligible destination, an actual refusal, and retry of a saved notice. Compare the forecast log and sender values with the manual policy as well. Require zero claims of an automatic Claude switch or a failed Claude attempt. Test same-family recovery separately. Use fixture delivery on both hosts.
14. Resolve the selected worker before the family and account hold checks in `scripts/direct/assign.py:1240` and `scripts/production/worker.py:4262`. Use the parent’s actual selection for named, automatic and retried dispatches. Keep a new worker’s pass default until it has a named override. Bind the selected staff ID, effective profile, account and revision through admission and native launch. Recheck live holds at admission. Preserve the global no-worker check and the `workers`, `codex` and account scopes at `scripts/production/hold_registry.py:90–95`.
15. Derive `quota.codex_workers_stay` from observed work on first delivery and retry. Replace the configured units account lookup at `scripts/whoami/quota_alert.py:2895–2908,2981`. Name a destination only when a receipt proves which work that unit accepted on that native account. Without proof, report the observed wait or no-worker state. Preserve queued-move advice.
16. Migrate the operator writers with the readers. `/default_models` still writes family choices to `[assignments]` and tiers to `[FUNCTION.options] codex_service_tier` (`scripts/agents/default_models.sh:8–19,132–154`). After migration, write family choices and tiers to role-first `[roles]` rows through `scripts/agents/models_config.sh`. Keep the installed-format writes while the compatible reader runs. Drain stale operator editors with the quota and catalog writers before the base snapshot.
17. Fix these `/default_models` defects before any `[roles]` row goes live. Phase 9 (checkpoint `36b885948b`) left them open; brain listed them on 2026-12-07.
    - A tier edit must change the effective tier (`scripts/agents/models_config.sh:827–836,1574`). With `[role_service_tiers] worker=flex` and no `[roles] worker.test` row, `default_models.sh direct.test fast` prints a live receipt, but the task still resolves to `flex`. Select by the row that `_agents_stored_service_tier_from_table` reads. Correct the test that asserts the wrong result.
    - Give one answer for a production family change (`scripts/agents/models_config.sh:1141–1145,1330–1333`). With a `[roles] unit` row, `default_models.sh production codex` refuses, but `default_models.sh codex` moves the same role.
    - A full family switch skips a role with no target pair and reports it as kept (`scripts/agents/models_config.sh:296–301`). Live config has only `[production.claude]`, so after migration `/default_models codex` must not fail.
    - An unknown model on the pair path prints one error (`scripts/agents/default_models.sh:259–269`).
    - Role-only function status prints `active=yes` and the `# current family` line (`scripts/agents/models_config.sh:1047,1054`).
    - `set_tier` computes the role tier edits once.
    - Add a test that compares installed-format output with `origin/main` byte for byte.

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
- `scripts/agents/default_models.sh` — impl owns the migrated family and tier writes for `/default_models`.
- `scripts/agents/models_config.sh` — impl owns the shell writers for role-first `[roles]` rows.
- `commands/default_models.md` — test owns the migrated command examples.
- `scripts/agents/test_models_config.sh` — test owns operator family and tier writes in both formats.
- `scripts/herdr/test_worker_panes.py` — test owns native worker launch arguments in both formats.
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

- `impl` — hub: `scripts/lib/models_registry.py`. Own migration, quota policy, dispatch and launch implementation.
- `test` — opens as impl. Own migration, operator commands, quota and worker launch tests.

**Constraints from prior phases:** Phases 1 and 5 and morticia phase 2 already consume the approved structure. Use Phase 1’s compare-and-swap API and morticia phase 2’s rename and transfer protection. These are on `familyplan-worktree` before this phase starts: morticia phase 2.

- **Quota switch.** List 2399 removed the automatic Codex-to-Claude switch. `codex_work(assignments)` in `scripts/whoami/quota_alert.py` counts canonical `[roles]` workers as Codex work. A role moves family only by hand.
- **Readers.** Phase 1 readers already accept `[roles]` rows. Live `config/models.conf` has no `[roles]` section before this phase publishes.
- **Group edits.** `prepare_group_profile_edit(targets, snapshot, changes, *, role)` checks named override rows under the registry lock (`is_named_profile_key`). In both formats, `--request-id`, `--preview-id` or `--dry-run` selects the preview path and the conditional save; a plain group edit uses the ordinary save.
- **Native effort.** Phase 5 adds the role profile type with an explicit native-default effort. Worker launches use it.

**Decision (Nate, Dec 5 14:20 EST):** the two ad hoc role keys are `designer` and `reviewer`.

**Acceptance gate:** Before publication, require both hosts’ quota, rendered notice, pacer, native tier, catalog and director count proofs. Run `scripts.notify.test_push_texts` with the quota delivery, refusal and zero-episode suites. Run `bash scripts/agents/test_sync_codex_catalog.sh` in private homes. Read both native director fixtures through each deployed Accounts revision. Require matching installed migration receipts. Run all launch and interruption trials in the private checkouts. Require one remote commit containing both blobs after two retries. Verify CLI family, model, effort and tier at each interruption. Capture native worker arguments before and after migration. Require `-c service_tier="fast"` for `worker.implement` and `-c service_tier="flex"` for a pass inheriting `worker`. Confirm an absent tier inherits the native setting and Claude receives no Codex tier argument. Require no `model_reasoning_effort` argument for a worker profile with the native-default effort. Run `/default_models` family changes and Codex tier set and clear against the migrated pair before publication. Interrupt the migration with a stale operator editor running. See `scripts/herdr/worker_panes.py:1542–1554`. Run the listed quota and pacer suites, `scripts.herdr.test_worker_panes`, `bash scripts/agents/test_models_config.sh`, `scripts.lib.test_models_registry`, `scripts.agents.test_models_conf_publish`, `scripts.lib.test_waiting_rows` and the affected gate.

Exercise `assign.sh --role implement --to NAME` and the direct worker entry on both hosts. Use the candidate `[roles]` file before publication. Under a Codex hold, admit a named Claude worker with a Codex pass default. Refuse a named Codex worker with a Claude pass default before any start or dispatch write. Repeat the supported pass-default and hold cases with the installed format. Match the admitted native family and account to the hold input. Require the matching account hold and the global workers hold to block their targets.

Render fresh and saved `quota.codex_workers_stay` notices with credits off. Keep `units=claude3` configured while a named test unit runs on Codex. Test a saved `work moves to Claude` outcome and a saved outcome naming `claude3`. Require the actual wait when no unit accepted work. With a verified acceptance, require its observed account. Repeat after restart and check the log and phone text before publication. Require zero automatic family changes in all cases.

### Phase 7 — Prove the first live Codex unit  · status: todo

**Depends on:** Phase 6

Phase 6 supplies the deployed role defaults and compatible reader. Its migration preserves the existing unit default. This phase publishes the pilot exception.

#### Work Order

**Goal:** Return one test worker’s result to the test parent from a new native Codex pilot.

**Test roles.** New native Codex standby unit, Claude control unit, test showrunner and ordinary test worker.

**Spec:**

1. Create a new test production for this pilot. Reserve fresh names for its parent, pilot, worker and Claude control. Record each test ID before targeting it. Give the control its own row under the inherited Claude profile.
2. Add `--profile FAMILY:MODEL:EFFORT` to `add_unit.py` for a new unit. Keep `--model` scoped to resume. With no `--profile`, use ordinary configured selection. Reject a conflicting member or override before writing.
3. Run `add_unit.py --production PARENT UNIT --standby --profile codex:astra:xhigh --account ACCOUNT`. Resolve the prospective named profile from the candidate row in memory. Read ACCOUNT from the current workers-pool authority on natedev. Check its label, family, login and launch host before saving the intent. Use Phase 5’s read-only account checks. Require the account to support the selected model and effort.
4. Reserve the parent and name in the validated launch intent. Save the encoded key, target triple and expected absence. Publish only that row with Phase 1’s conditional writer. `_publish` in `scripts/lib/models_registry.py:1127` commits the whole working registry, which can carry unrelated draft rows. Under the publication lock, verify that only the pilot key differs from the shared base before the commit. Freeze existing defaults and production rows as write preconditions.
5. `SavedRegistry` returns publication status without a commit ID. Return the commit ID and persist it with the exact key in the launch intent. Show a pending reason when publication or host proof is unavailable. Require the host’s receipt for the published revision. Resolve the published row in `director_agent` before enrollment. Match parent, name, key, expanded profile and account to the intent. At enrollment and on retry, fetch the authoritative selection again. Require the bound label even if another numbered home still passes its login check. Reuse the intent and its publication on retry. A stale host or competing enrollment prevents the staff write.
6. Match the pilot identity to its test parent and reserved name. Start this Codex test unit without requesting Remote Control or waiting for a bridge. Verify its console entry, roster address and two-way parent delivery. Record the observed native owner, numbered account, model and effort. Record the checkout. Keep the existing Claude and Code Mode launch rules.
7. After standby is ready, have its parent send one authorized task with a stable assignment ID to the verified unit. Have the director dispatch one ordinary worker through `scripts/direct/assign.sh`. Record the parent assignment ID with the worker dispatch ID. Include the parent assignment ID in the task and the worker’s result. Match both IDs before the parent accepts the result. See `scripts/production/add_unit.py:788–795` and `commands/unit/direct.md:122–142`.
8. In the fixture, keep the Claude units account configured. Give the test workers pool a valid Codex account. Use normal capacity admission. Defer a pilot start when it would displace production work. Start both units and verify their native accounts and profiles. From a clean fixture, try a Claude account, a Codex label outside the selected pool, and the selected label with a different stored login, separately. Require zero writes to configuration, launch intent, staff, worktree or account state. Require zero native starts on refusal.
9. Interrupt after configuration publication and before enrollment. Separately, interrupt after worker acceptance and before parent acknowledgment. Retry using the saved IDs and receipts. Reject a result with either ID changed. Require one pilot row, one owner, one parent assignment, one worker dispatch and one matching result at the parent.
10. Use the installed launcher and shared configuration only for the live pilot. Restrict publication and staff writes to its new test rows. Keep its checkout, queue, messages and assignments separate. Remove its profile by exact key and expected revision when the pilot retires.
11. Fix the open Phase 5 minor before a live Codex showrunner starts. When the native identity is still pending, `add_unit.py:1086` and `add_showrunner.py:453` return before they save a receipt, so a retry can open a second pane while the first process lives. Save the receipt before the return. Only `i1716-` test roles reach this path today.
**Files:**

- `scripts/production/add_unit.py` — impl owns the pilot account check, profile publication, enrollment and approved reach checks.
- `config/models.conf` — impl owns only the authorized pilot row during the live setup.
- `scripts/lib/models_registry.py` — impl owns the pilot-only publication check and the commit ID in `SavedRegistry`.
- `scripts/lib/test_models_registry.py` — test owns the pilot-only publication and receipt regressions.
- `commands/showrunner/add_unit.md` — impl owns the optional new-unit profile argument and its forwarding instructions.
- `scripts/production/test_add_unit.py` — test owns the reach and refusal regressions.
- `scripts/production/test_add_unit_accounts.py` — test owns the pilot account and zero-write refusal cases.
- `scripts/production/test_add_unit_rerun.py` — test owns publication retry and the matching parent and worker receipts.

**Workers:** 2 writers

- `impl` — hub: `scripts/production/add_unit.py`. Own the normal launcher and the conditional pilot configuration write.
- `test` — opens as impl. Own the launch, account and retry tests.

**Constraints from prior phases:** Use Phase 6’s installed baseline, Phase 1’s conditional writer and Phase 5’s validated launch intent. Build the pilot owner with `prospective_unit_owner(name, parent_id, launch_intent, record)`. Publish its row with `prepare_profile_edit(role, owner, task, snapshot, replacement)` and `apply_profile_edit(edit, current_owner)`. Retire it with `RemoveProfileOverride` against the same key.

**Decisions from Nate, December 5.** Pilot units can run without Remote Control. Codex unit directors use the workers accounts pool. Use the same pool lookup for pilot and routine units. See `scripts/agents/member_launch.py:187–200`.

**Acceptance gate:** Against a private remote with an unrelated pending row and a concurrent default change, require a commit that changes only the pilot key. Retry during an active merge and require the saved commit ID and a pending reason. Retire the pilot after another writer changes its row and require a conflict. Run `./scripts/lib/py -m unittest scripts.lib.test_models_registry scripts.production.test_add_unit scripts.production.test_add_unit_accounts scripts.production.test_add_unit_rerun` and the affected gate. Before enrollment, verify the published pilot key and the control unit’s inherited Claude setting. Require a real Codex launch receipt for the selected workers account. Check the installed Accounts and Models views. Require one live `units` entry with the observed account, model and effort. Require zero Claude stopped entries for the pilot. Verify the console, roster and parent reach. Match the parent assignment ID and worker dispatch ID to one accepted result after retry. Time the run from pilot setup to parent acceptance.

From a Mac fixture, keep a previously selected account logged in and cached. Change the authoritative selection or disconnect the authority before enrollment. Repeat after publication at retry. Require zero additional writes, enrollments or launches in either case. Restore the original selection and retry the same intent. Require one owner and one result.

### Phase 8 — Recover from quota and account stops  · status: todo

**Depends on:** none
**Waits for:** gomez phase 2 on `familyplan-worktree`.

gomez phase 2 supplies the controller shared with the watchdog. Its ancestors publish account and staff state.

#### Work Order

**Goal:** Recover an exhausted member through the existing account policy and one move claim.
The Linux quota stop reads the native session identity once per leader for the ownership check.

**Test roles.** Unit director and workers with simulated quota exhaustion and account capacity. Include two active test producers on separate native Claude and Codex accounts. Include a designer, a reviewer and an ordinary `worker.review` on local and peer fixtures.

**Spec:**

1. For continuing members, keep account selection, scheduled moves, numbered pins, credits-off stops and same-family worker fallback. Try an eligible same-family move before stopping. Recheck credits, capacity and the admitted claim immediately before stop. Keep the existing authorized no-worker behavior. Record unfinished work and restart it after an admitted hand move.
2. Resolve mixed pools and role eligibility from the registry and current owner. Nate selected manual family changes on December 5. After same-family recovery fails, retain the family until an operator selects another. After the loss of the member host, a pending native group move resumes; a pending pane move or family switch waits for the next run of the same command, by hand or by its caller, and that run completes it (brain, 2026-12-08). Host loss means loss of the member’s host: natedev holds the staff authority and the admission record, so with natedev lost no claim can resume (brain, 2026-12-08). Show pending, failed and completed members separately.
3. Count each producer under its observed native account on the Accounts status board. Match the verified session and host to the current staff owner. Use the Claude process configuration or the Codex process home. Remove the shared family filters at `scripts/accounts/accounts.py:8303–8306,8378–8380`. Deduplicate by current owner and native session. Report missing native account evidence separately. Preserve the existing lifecycle status for inactive members.
4. Read the verified job binding for Claude and Codex sessions. Pugsley phase 2 removed its writer, and pugsley phase 5 adds it back. Count active jobs under `designer` or `reviewer`. Count an ordinary `worker.review` under `workers`. Attribute each session once to its observed numbered account, model and effort. Ignore saved profiles and finished job bindings.
5. Follow Nate’s item 248 rule at `docs/accounts.md:222–224` and `65d542baf8`. Use local evidence for every displayed assigned role count, model count and session name. Peer failure never changes those values. Keep peer data only as optional metadata for an existing `spare` row. Preserve the blank spare display and existing Problems and local-read error rules.
6. Extend the peer decoder to accept both job roles and the four earlier roles. Validate native model data, account labels and count totals. Preserve rejection of unknown roles. Default `session-counts-read` to the legacy format. Enable extended output only with a rollout record for both verified decoder revisions. A missing or mismatched record selects the legacy format after restart. Omit new job roles from legacy count, model and name fields. Preserve existing worker and spare data. Keep local job counts independent of this setting.
7. Test a rolling upgrade in both host orders through `session-counts-read` and the normal fetch path. Give each emission a distinguishable count or timestamp. Upgrade one decoder and keep both publishers in the legacy format. Require both fetches to replace their old caches with the fresh payload. After both decoder proofs, permit both publishers to emit the new roles. Verify each decoder accepts each role separately and together. Check that an invalid document retains the previous cache at `scripts/accounts/accounts.py:8658–8664`.

**Files:**

- `scripts/accounts/accounts.py` — impl owns account selection, native role counts, peer count exchange and the decoder rollout record with its verified and legacy states.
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

**Constraints from prior phases:** Fixture work can run beside Phases 5–7. The integrated job-count gate runs after pugsley phase 5, which restores the job binding writer. Integrated acceptance needs Phase 6’s manual-family policy revision, because Phase 1 still permits automatic switching for installed assignments (`scripts/whoami/quota_alert.py:1239`). Run the saved-family checks against that revision. The registry-reader deployment proof (Phase 6) and the peer-count decoder rollout record (this phase) are separate gates. `accounts.py` already keeps displayed counts, models and names local; keep that as a regression check. Use gomez phase 1’s family-scoped pins and gomez phase 2’s admitted claim. A watchdog observes pugsley phase 1’s generation before acting. These are on `familyplan-worktree` before this phase starts: pugsley phase 1; gomez phases 1 and 2.

**Acceptance gate:** Compare preview with actual recipients. Test zero weekly allowance, credits off, no capacity, a hand move, a stop race, quota refusal and unknown peer reach. Verify the saved family through exhaustion, recovery and the next authorized launch under the Phase 6 policy. Keep both live producers in the expected counts and models at `scripts/accounts/test_status_board.py:288–292`. Change the default from Claude to Codex with both producers active. Require each producer once under its observed account before and after the change. Read the status and Models tables on each fixture job’s launch host. Swap hosts and families. Check local counts, models and names with a fresh, stale, unreadable or absent peer. A peer-only job adds zero displayed roles, counts or names. Test peer payloads through the decoder separately. Restart after either decoder revision changes and require the legacy format until both revisions are verified again. Read twice and require stable totals. End one job and require only its count to fall. Run `./scripts/lib/py -m unittest scripts.accounts.test_next_moves scripts.accounts.test_unit_watchdog scripts.accounts.test_accounts scripts.accounts.test_status_board` and the affected gate.

**Follow-up (Phase 8c, todo).** Protect admitted move claims on the Mac stop path. Phase 8b keeps main's Mac Codex stop without a staff ownership or move claim lookup (familyplan, 2026-12-08). The 8b closure review found three faults in the per-process check:

1. A slow Mac recovery move can use up the shared identity deadline. The next leader is then killed without a check of its admitted claim (`scripts/production/codex_hard_stop.py:1252`).
2. One identity read can use the rest of the Mac request lease, so the stop sends no signal where main sends some (`scripts/production/codex_hard_stop.py:565`).
3. The login is read once per group of processes. With slow reads, fewer leaders get a signal than on main (`scripts/production/codex_hard_stop.py:1260`).

The Mac stop must send main's signals, in main's order, under every identity read failure, before it withholds a signal for a claim.

### Phase 9 — Make `/default_models` give one answer in both formats  · status: done

**Depends on:** Phase 4

Phase 1 reads both registry formats. This phase needs no code from Phase 5, morticia phase 2 or pugsley phase 1. It runs while Phase 5 waits for pugsley phase 1.

#### Work Order

**Goal:** Make each `/default_models` write change the row that decides, in the installed format and in the approved `[roles]` format.

**Test roles.** Unit, workers for all four pass types, designer and reviewer in a private `[roles]` configuration.

**Spec:**

1. Make `/default_models` give one answer in both formats. In the approved format, a write to `[assignments]` has no effect while a `[roles]` row decides. A same-family pair already updates the role row (`scripts/agents/default_models.sh:227`). A cross-family pair (`:235`), a bare family (`:184`), a bare agent (`:196`, `:247`) and a function family (`:251`) still write only `[assignments]`. Write the deciding row, or refuse with the row that decides.
2. Keep every installed-format result byte-identical. Live `config/models.conf` has no `[roles]` section.
3. Test `scripts/agents/default_models.sh` and `accounts.group_model_families` (`scripts/accounts/accounts.py:3291`) against a private `[roles]` configuration.
4. Each CLI family read starts one Python process (`scripts/agents/models_config.sh:190`). Measure that cost on the `merge` and `code` aliases, and state it in the phase report.

**Files:**

- `scripts/agents/default_models.sh` — impl owns the deciding-row writes and refusals.
- `scripts/agents/models_config.sh` — impl owns any shared shell reader or writer the writes need.
- `commands/default_models.md` — impl owns the command text for both formats.
- `scripts/agents/test_models_config.sh` — impl owns `/default_models` writes in both formats.
- `scripts/accounts/test_refusal_watch.py` — impl owns `group_model_families` with `[roles]` rows.

**Workers:** 1 writer

- `impl` — hub: `scripts/agents/default_models.sh`. Own all files of this phase.

**Constraints from prior phases:** Phase 6 spec 16 later moves the operator writers to `[roles]` and `[role_service_tiers]` after migration. This phase changes only what a write does while a `[roles]` row decides. No merged change may alter how live roles work.

**Acceptance gate:** In a private `[roles]` configuration, run each write form: bare family, bare agent, function family, function family with agent, `function.subtask` pair in the same and the other family, and a tier. After each write, require the resolved profile to match the reported result, or require a refusal that names the deciding row. Run the same forms in the installed format and require output and file bytes identical to `origin/main`. Run `bash scripts/agents/test_models_config.sh`, `./scripts/lib/py -m unittest scripts.accounts.test_refusal_watch` and the affected gate.

### Phase 10 — Role settings file in nate's approved form  · status: in progress

**Depends on:** List 2399 "form ok" (nate, 2026-12-08 12:28 PST). Approved page: http://100.103.14.30:8765/610b9a/role-settings-file-draft.html
**Waits for:** 10b waits for pugsley 6e (removal of the automatic Codex-to-Claude move) on main. 10a does not wait.
**Replaces:** the Phase 6 `role.model` form (`[roles] role[.instance].setting`). Phase 6 parts 6d, 6e and 6f are cancelled (List 2399, 08:49 PST). Do not build the publication candidate on the `role.model` form.

**The approved form.**

```ini
[roles]
producer=claude:fable:medium, codex:astra:medium
showrunner=claude:opus:high, codex:sol:high
unit=claude:opus:medium
worker=codex:sol:high, claude:opus:high
designer=codex:astra:xhigh
design_reviewer=codex:astra:xhigh

[compact_windows]
producer=383000
showrunner=283800
unit=283800
```

The model catalogs, `[claude.context]` and `[producer_creations]` stay. These leave the file: `[assignments]`, `[producer_defaults]`, `[production.*]`, `[design_roles.codex]`, `[direct.*]`.

#### Work Order 10a — grammar, reader, migration and writers

**Goal:** Read and write the approved form. Convert both installed forms. Remove the `role.model` reader.

**Spec:**

1. **Row keys in `[roles]`.** `role` is the default. `role.<name>` is one named instance; encode the name as main does today, with one literal slash between a namesake unit's parent and name. A worker has no name: `worker.<staff id>` is one worker. `worker.<kind>` (`implement`, `test`, `fix`, `review`) is an exception row; the file has none now.
2. **Row values.** One entry `family:model:effort`, or two entries separated by a comma. The two entries have different families. The first entry is in use.
3. **Resolution.** A named row, then the role row. For a worker: the staff ID row, then the kind row, then `worker`. An absent row inherits.
4. **Settings sections.** `[compact_windows]` and `[service_tiers]` use the `[roles]` keys and the same resolution. A compact window applies to a Claude entry. A service tier applies to a Codex entry.
5. **CLI family.** `cli.conf` gets one `<tool>.family=claude|codex` row per tool that has family model rows. It replaces `[assignments] cli`.
6. **Move to the other family.** With two entries, the move puts the other entry first. With one entry, the move puts the new entry first and keeps the old entry second. The new entry comes from the model the move names. When the move names no model, do what main does today for an absent alternate-family row. Add no new refusal of a move.
7. **Writers.** `/default_models`, `agents set-model`, `/showrunner:effort` and `agents rename` write the approved form when the installed file has it. On an installed file in the old `[assignments]` form, writers keep that form until publication. No merged change may alter how live roles work.
8. **Rename.** `agents rename` renames the `role.<name>` rows of the member. Add a test that fails when the rename leaves the old row.
9. **Migration.** One pure converter from each installed form to the approved form: the old `[assignments]` form with `cli.conf`, and the Dec 8 `role.model` form. Values equal the input values. Kinds that differ from the shared worker value become exception rows. The publication (needs nate's own go) applies the two approved value edits: the Codex entries for producer and showrunner, and the drop of the Claude review effort `xhigh`.
10. **Remove the `role.model` reader completely.** Only the converter reads that form. Remove `[role_service_tiers]` and the `.model`, `.service_tier` and `.compact_window` key suffixes from every reader and writer.
11. **Tests.** Use private fixtures only. No test reads `config/models.conf` or `config/cli.conf` of the repository. Cover each key form, both value forms, resolution, both moves, rename, both converters and the old-form byte equality with `origin/main`.
12. **Docs.** Make `config/README.md`, `docs/as-built/agent-registry.md`, `commands/default_models.md` and `commands/set_model.md` state the approved form.

**Files:**

- `scripts/lib/registry_rows.py`, `scripts/lib/models_registry.py`, `scripts/agents/models_config.sh` — key grammar, reader, converter and writers.
- `scripts/agents/default_models.sh`, `scripts/agents/set_model.py`, `scripts/agents/member_launch.py`, `scripts/agents/session_types.py` — writers and launch readers.
- `scripts/lib/autocompact.py`, `scripts/lib/live_settings.py`, `scripts/production/staff.py`, `scripts/production/add_unit.py`, `scripts/production/add_showrunner.py`, `scripts/astra/astra_roles.py`, `scripts/astra/design_roles.py`, `scripts/review_links/accounts_page.py`, `scripts/accounts/accounts.py` — other readers.
- Their tests and `scripts/lib/fixtures/role_migration/`.
- `config/README.md`, `docs/as-built/agent-registry.md`, `commands/default_models.md`, `commands/set_model.md`.
- `config/models.conf` and `config/cli.conf` do not change. Publication is a separate step with nate's go.

**Acceptance gate:** Both converters give the approved form from private copies of today's live files and of the Dec 8 form. Every role and worker kind resolves to the same family, model, effort, tier and window before and after conversion. Old-form output and file bytes equal `origin/main`. `bash scripts/agents/test_models_config.sh` and the affected gate pass.

#### Work Order 10b — quota readers after the removal

**Goal:** After pugsley 6e is on main, merge main and make the remaining quota readers (`scripts/whoami/quota_alert.py`) read the approved form. Same tests and gate as 10a.

**Workers:** 1 writer (`impl`), 1 read-only reviewer.

**End time:** 23:00 PST 2026-12-08 for 10a and 10b, gated and reviewed, if 6e is on main by 19:00 PST.

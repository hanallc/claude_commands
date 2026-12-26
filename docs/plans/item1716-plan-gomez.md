# Item 1716. Switch the model family for any staff role — gomez

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A producer, showrunner, unit director, worker, designer or reviewer can use either family.
> **As-built disposition: amend** — `docs/as-built/agent-registry.md` and `docs/as-built/accounts.md`.
> **Production: familyplan** — unit `gomez`; production doc `docs/plans/familyplan-production-live.md`

## Delegation Context

- **Project:** Item 1716 adds one operation to choose a profile and reconcile its members. Keep the producer → showrunner → unit director → worker hierarchy.
- **Project started:** 2026-12-06T23:12:13.286+00:00
- **Stack:** Python and shell in the Claude commands repository, native Claude and Codex clients, and Herdr 0.9.5 on Linux and Darwin.
- **Layout:** All phases of this plan use the Claude commands repository.
- **Key files:** The inventory below gives the source entry points for the phases of this unit. Each Work Order gives its exact write set. Installed hook and skill files come from their tracked source.
- **Test lanes:** The Python modules keep their tests beside the source. The repository has no separate test lane for these changes.
- **Build, test and lint:** Run the affected gate from the phase checkout after committing the candidate. It checks a separate copy. Run the named focused test in that copy. Use the repository interpreter. See `scripts/direct/verify.sh:1062`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Invariants:** Preserve the hierarchy, identity, checkout and authorized work of each continuing member. Keep immediate hand moves and restart unfinished work for those members. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family. The new session reads what the old session holds since its last compaction: the summary, where one exists, and the later turns. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** These phases use installed services or files: wednesday phases 3 and 4; pugsley phase 4; morticia phases 6, 7 and 8. pugsley phase 4 closes old admissions, retires drained roles and verifies the owner’s live guide. morticia phase 6 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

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
| 2, wednesday 1, morticia 2 | CLI, aliases, quota and rename. `scripts/agents/set_model.py:76,236,358,493`, `scripts/agents/models_config.sh:287,564,606,844`, `scripts/agents/default_models.sh:190`, `scripts/cli_agent/cli_agent.sh:18–36`, `scripts/whoami/quota_alert.py:1109`, `commands/set_model.md:6–11`, `commands/default_models.md:19–50`. Rename uses `scripts/agents/shutdown.py:3986,4343,4398,4593` and `scripts/agents/test_shutdown_cli.py:5673,5830`. |
| 2, pugsley 1, wednesday 2 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 2, morticia 3 | Catch-up since the last compaction, and restart. `scripts/lib/transcripts.py:70–92`, `scripts/agents/catch_up.py:62,149,170,213`, `scripts/agents/stop_resume.py:164,2264`, `scripts/agents/restart.py:1368`. |
| 1, wednesday 5 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |
| 3 | Berth and hierarchy. `scripts/direct/prepare_session.sh:19–33`, `scripts/direct/phase_reservation.py:253–299,322–328,352–365,409–421,675–703,985–1019,1237`, `scripts/production/merge_checkpoint.py:754,2144`, `unit_move.py:280`, `promote_showrunner.py:163`, `demote_showrunner.py:116`, `unit_effort.py:196`, `scripts/agents/reboot.py:301`. |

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

### Phase 1 — Fence account moves and retain family pins  · status: done

#### As-built

- Only test roles (`is_test_role`, staff names that start with `i1716-`) use the move claim. Each continuing test-role member has one claim record, `member-move-claims/<native_row_key>` beside the role map store, holding the latest pending request and the admitted operation (`MemberMoveClaim`: request, generation, source account, continuation intent, `continued`). Pane worker moves and native group moves share one API in `scripts/accounts/moves.py`: `queue_member_move`, `admit_member_move`, `record_member_move_continuation`, `mark_member_move_continued`, `finish_member_move`, `read_member_move_claims`.
- A test-role claim survives a crash. Recovery finishes on the admitted account, sends the continuation prompt before it clears the admitted move, and keeps a claim with an undelivered continuation intent.
- A test-role producer with an admitted claim recovers on the claim's frozen account under its original request ID.
- A test-role hand move supersedes the group claim at once; it does not recover the group move first.
- Live members keep one flat pin in `member_pins`. Test-role pins are per member and per family in the separate `test_member_pins` record (`StoredMemberPin`, `member_family_pins` in `scripts/accounts/role_map.py`). A move to the selected Codex pool clears only the Codex pin.
- Designer and reviewer jobs move with the workers group, as on base.
- Only test roles read the family pin in `scripts/agents/member_account.py`; live members take the base account selection.

**Files:**

- `scripts/accounts/moves.py` — member claim store, admission, pins.
- `scripts/accounts/role_map.py` — per-family member pins and migration.
- `scripts/accounts/accounts.py` — worker group moves and producer recovery through the claim API.
- `scripts/accounts/pane_moves.py` — admission before a pane move stops a worker; continuation intent and delivery.
- `scripts/agents/stop_resume.py` — native group admission, hand move recovery, producer recovery.
- `scripts/agents/member_account.py` — member-scoped selection and peer fallback.
- `scripts/accounts/test_moves.py`, `scripts/accounts/test_role_map.py` — coverage.

**Binds later work:** the member claim API above is the only claim store and serves test roles only; the frozen account of an admitted test-role claim governs its producer recovery; pin records stay internal.

**Gotchas:** `finish_member_move` refuses a claim whose saved continuation intent is not yet marked delivered. The pin code lives in `role_map.py`, below `moves.py`, to avoid an import cycle.

**Ruled out:** an `import_module` workaround for the pin import cycle.

### Phase 2 — Perform one recoverable live switch  · status: done

#### As-built

- `set_model.preview_move` and `apply_move` are the one controller for the CLI and Accounts. They cover an account move, a profile change, both, and `remove_override`. A preview returns each member's before, desired and observed state, eligibility, reason, revision and operation ID. An ad hoc profile edit saves the profile for the next job and creates no move claim. A group with no eligible test member makes no write.
- The CLI (`shutdown.py`) accepts `--preview-id` with a request ID, with or without a model. A durable request record binds the request ID, inputs, operation ID and result, so an exact resubmission replays the original result after the claim clears.
- Before the source stop, the switch rechecks the profile, claim and owner. After the stop it starts or finds one destination and proves its model, effort, permissions and account home from the native session. It publishes the owner with a conditional staff write, reconciles dispatch state, pending messages and the restart hold, and moves the latest request to the destination. Continuation confirms from Claude and Codex transcripts.
- Retry finishes or recovers by the saved journal: a closed or exited destination restores the source; an unconfirmed peer finish is called again. An idle worker saves its account pin before its pane closes.
- A hand move supersedes a group restart at once, also during a reserved start.
- Override removal resolves the next launch with the preserved pin.
- Every new path serves test roles only (`is_test_role`).

**Files:** `scripts/agents/set_model.py`, `stop_resume.py`, `restart.py`, `shutdown.py`; `scripts/accounts/moves.py`, `accounts.py`, `pane_moves.py`; `scripts/direct/claude_worker.py`; `scripts/production/staff.py`, `worker_admission.py`; tests `test_set_model.py`, `test_shutdown_cli.py`, `test_moves.py`, `test_stop_move.py`, `test_stop_resume.py`, `test_worker_admission.py`, `test_staff_operation.py`.

**Binds later work:** Phase 5 item 9 holds the rare-timing minors from the three review passes. The Accounts page adapter (`window.accountsMoveAdapter`) belongs to morticia phase 5.

**Gotchas:** the base is wednesday-p6 8d8f100615 (wednesday-p5 join plus morticia-p2). Merge `familyplan-worktree` after it holds wednesday phase 5 and morticia phase 2; `staff.py` and `demote_showrunner.py` conflict between the two resolutions. Two live-path differences on the base belong to other units: wednesday phase 5 producer backend lookup (`stop_resume.py` near 4409) and pugsley phase 1 owner write (`worker_admission.py` near 600).

### Phase 3 — Keep Berth reservations and parent operations  · status: done

#### As-built

- Before the source stop, a test-role switch saves each recorder-open and held phase: instance ID, repository, checkout, original Berth key, reservation, coordination run, baseline and lifecycle. A missing run directory keeps the switch fenced.
- The handoff checks each pair against the phase instance and the reservation holder's checkout, then binds the original keys to the new native generation.
- The bound key reaches edits (`pre-tool-use-berth.py`, `berth_pre_edit.sh`), native and worker launch (`pane_launch.py`, `worker_panes.py`, `herdr.py`), checkpoint and merge release (`commands/unit/checkpoint.md`, `merge_checkpoint.py`). A worker inherits it only when its own name has the `i1716-` prefix. Each release proves its own checkpoint commit. Reverse-order release works in one checkout.
- Promotion and demotion accept a bound Claude or Codex director and keep both open reservations. Codex demotion restore keeps its journal until the pane proves the session. Rename, pause, reboot and effort keep the parent, run and detached work. `add_unit.py` and `add_showrunner.py` pass the known staff row.
- Live members take the e010e59051 path: no new read in the hooks, launch, merge or promotion journal.

**Files:**

- `scripts/direct/phase_reservation.py`, `scripts/herdr/pane_launch.py`, `scripts/herdr/worker_panes.py`, `scripts/herdr/herdr.py`, `scripts/hooks/pre-tool-use-berth.py`, `scripts/berth/install/hooks/berth_pre_edit.sh`, `scripts/production/merge_checkpoint.py`, `commands/unit/checkpoint.md`, `scripts/agents/restart.py`, `scripts/agents/stop_resume.py` — reservation save, binding and release.
- `scripts/production/promote_showrunner.py`, `scripts/production/demote_showrunner.py`, `scripts/production/add_unit.py`, `scripts/production/add_showrunner.py` — parent operations with open reservations.
- `scripts/direct/test_phase_reservation.py`, `scripts/production/test_unit_move.py`, `scripts/production/test_demote_showrunner.py` — two-phase switch, retry, reverse release, parent and lifecycle tests.

**Binds later work:** Phase 5 item 9 holds the two Phase 3 review minors.

### Phase 4 — Confine move claims to test roles  · status: done

#### As-built

- `is_test_role(name)` in `scripts/production/development_roles.py` is the one test-role predicate: true only when the staff row name starts with `i1716-`. It routes and never refuses; no other module checks the prefix.
- Every live member takes the base account move. `resume_account` takes the session home or `accounts.role_account(...)` with no pin read; the configured launcher reads the flat pin through `member-pin-read`. Group selection reuse, admission and requests match base, and a live peer sends only base requests.
- Test roles keep the member claim and family pins. Family pins live in a separate `test_member_pins` record, so the live `member_pins` store keeps its flat shape and a revert keeps every live pin.
- After a group move, `move_group` expires the test-role pins of its selection through `moves.expire_test_group_pins` (remote command `member-pin-write test-role GROUP expire SELECTION members…`). The live result is final before the cleanup runs. The cleanup runs in a separate process that drops its output, so a cleanup failure is not shown.
- A test-role hand move supersedes the group claim at once in `_lock_move_row` (`scripts/agents/stop_resume.py`), keeps the group request for Retry and restarts the work once. A stale or crashed test-role claim is taken over by the next batch, with no refusal and no time limit.
- Design and reviewer jobs move with the workers group, as on base. The refusals `worker_move_capacity`, request changed, destination unavailable, owner changed and `MemberPinSelectionChanged` are gone, and so is `moves.record_group_admission`.

**Files:**

- `scripts/production/development_roles.py` — the test-role predicate.
- `scripts/accounts/moves.py` — claim store gate, `expire_test_group_pins`, `supersede_group_member_move`.
- `scripts/accounts/accounts.py` — group command base path and test pin expiry.
- `scripts/accounts/role_map.py` — separate test-role pin record.
- `scripts/accounts/pane_moves.py` — worker move base path.
- `scripts/agents/stop_resume.py` — native and hand move base path; test-role supersede and Retry.
- `scripts/agents/member_account.py` — base account selection for live members.
- `scripts/accounts/test_moves.py`, `scripts/accounts/test_role_map.py`, `scripts/accounts/test_stop_move.py`, `scripts/agents/test_stop_resume.py`, `scripts/production/test_development_roles.py` — coverage.

**Binds later work:** `is_test_role` is the only gate between the base path and the claim path; the claim API stays test-role only until the test-role gate is removed. A test-role command that an old authority does not know falls back to the base path.

**Gotchas:** base `resume_account` reads no pin; adding a pin read there changes the live SSH request sequence that the base-control tests pin down. `scripts/aws_target/hana_runtime.files` and the Herdr runtime file test list `development_roles.py`.

**Ruled out:** hardening the claim path for every role (set aside at `refs/gomez/phase4-set-aside`), because development must not change how live roles work.

### Phase 5 — Remove the test-role gate  · status: done

**Closed on 2026-12-26 by List 2400** (merge `ddba331721`). brain decided that this phase has no open work. A live member keeps no planned move, because a move starts at once. `is_test_role` stays in `staff.py` and `stop_resume.py`; it finds test members by name.

**Depends on:** Phase 2, Phase 3
**Waits for:** morticia phase 7 on `familyplan-worktree` (the switch proved in the pilot windows) and nate's word that the family switch goes to all roles.

#### Work Order

**Goal:** Run one move path for every role.

**Test roles.** Use the Phase 4 base-sequence fixtures with live-named members.

**Spec:**

1. Remove `is_test_role` and `scripts/production/development_roles.py`. Remove every base path copy that Phase 4 kept for live members. No two paths stay (brain).
2. Migrate live flat pins to family pins on the next locked write. The authority stores `member_pins` and `test_member_pins` separately, and the live reader expects a flat entry in `member_pins`. Preserve both families, the selections and the pins Phase 1 already nested. Keep a revert path that reads the flat shape and finds the active pin. Test the first locked write, an unrelated group edit, clearing one family and a launch after rollback.
3. Name the authority revision that knows the claim commands, and require it before live claim traffic starts. Today a peer falls back to base when an old authority refuses a `test-role` command. Test both host upgrade orders for admission, pin writes, Retry and Clear. A hand move proceeds at once through the upgrade.
4. Test live-named fixtures through pane and native moves, including a paused member. Verify that the packaged runtime has no reference to the predicate.
5. Correct `docs/as-built/accounts.md` for the single path.
6. Remove each `is_test_role` gate that pugsley's repair adds; pugsley names them in its as-built doc (brain). No second path stays.
7. Before live claim traffic starts, remove each `member-move-claims` file of an `i1716-` row, and the folder when it is empty. Today no code removes a claim file or the folder: `finish_member_move` writes the file back with no admitted move.
8. Own every `is_test_role` gate listed in `docs/as-built/staff-accessors.md`, including the gates pugsley phases 3-5 add. Remove the packaged predicate only after all callers are gone.
9. Close three rare-timing minors from the Phase 2 code review, before the single path serves live members: a pane Retry resends when a delayed transcript write has not yet shown the receipt (`pane_moves.py` near 157 and 178); a profile edit between the last profile check and the source stop (`stop_resume.py` near 1520-1536); a same-account hand move removes a newer request whose target matches (`accounts.py` near 4704). Pass 2 added three more: a hand move clears a group start reservation after its last check (`moves.py` near 1805, `restart.py` near 1909); Retry of a saved account request checks only the native ID, not the owner generation (`set_model.py` near 982 and 1031); the Codex receipt path resends while a first receipt is late (`restart.py` near 423). Pass 3 added one: an exit between the idle pane close and the `scheduled` save leaves exact Retry pending with `nothing to move` (`set_model.py` near 1094, `pane_moves.py` near 327). Phase 8 review pass 3 added three bad-input or rare minors: a test member named by UUID takes the base path, so a model-only change publishes before the in-place switch (`set_model.py` near 1424 and 745); a saved UUID submission for a test member cannot be retried by name (`shutdown.py` near 913, `set_model.py` near 1189); rollback of an old checkpoint with no saved row deletes an explicit default-equal override when the old row has an inline comment (`set_model.py` near 1215). Phase 3 review added two: a Codex demotion restore Retry fails while an exited Codex leaves its shell open in the saved pane (`demote_showrunner.py` near 297, `herdr.py` near 4190); the reverse-release test calls `finish_checkpoint` directly, not the merge command (`test_phase_reservation.py` near 2346). Phase 9 review added three for the role-first keys: a 6a setting-less `[roles]` row for an instance named like a setting (`model`) reads as the role default (`registry_rows.py` near 113); a receipt saved before the migration names the old row address, so demotion restore refuses after it (`models_registry.py` near 812, `staff.py` near 5139); the migration refuses a partial 6a registry with a worker model override (`models_registry.py` near 1843).

**Files:**

- `scripts/accounts/moves.py` — impl owns the single path.
- `scripts/accounts/pane_moves.py` — impl owns the single path.
- `scripts/accounts/accounts.py` — impl owns the single path.
- `scripts/agents/stop_resume.py` — impl owns the single path.
- `scripts/agents/member_account.py` — impl owns the single path.
- `scripts/accounts/role_map.py` — impl owns pin migration.
- `docs/as-built/accounts.md` — impl owns the as-built facts.
- `scripts/accounts/test_moves.py` — test owns the single-path tests.
- `scripts/aws_target/hana_runtime.files` — impl owns the removed predicate entry.
- `scripts/production/test_development_roles.py` — test owns the removed predicate test.
- `scripts/herdr/test_herdr.py` — test owns the runtime file list test.
- `scripts/accounts/test_role_map.py` — test owns the pin migration tests.
- `scripts/agents/test_stop_resume.py` — test owns the live-named hand move tests.
- `docs/as-built/staff-accessors.md` — impl owns the gate list it names.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/moves.py`. Own the files marked impl.
- `test` — opens as impl. Own the files marked test.

**Constraints from prior phases:** Use the Phase 2 claim and recovery for every role.

**Acceptance gate:** A live-named member moves through the claim path. No module references `is_test_role`. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map` and the affected gate. No caller of `is_test_role` remains in any file listed in `docs/as-built/staff-accessors.md` before the predicate is removed from the package.

### Phase 6 — Remove the live path differences  · status: done

#### As-built

- Every live account move command makes the base reads, writes, SSH requests and output. `agents move retry` and `agents move result` make no staff snapshot read. When the authority does not answer, `result` prints `No sessions need a move.` and exits 0.
- `moves.write_latest_request` writes the `generation` field, and reads the previous request, only for a test role. The live parser ignores `generation`, and `_remove_latest_request` keeps the base validation and message.
- `moves.member_pin` and `moves.pin_member` take the test-role fact from the caller (`is_test_role(row.name)`), with no staff lookup default. `worker_panes.py` passes its `StaffRow` to `worker_launch`; a bare staff ID takes the base path.
- Live drain filters by batch ID before it locks and rereads a request. Live Retry, Result and `clear_moves` take the row fact from the caller.
- The group command returns as on base. For a group with `i1716-` members, test pin cleanup runs in a separate process.
- `moves.development_move_member` and `moves.development_pin_command_unsupported` name the test-role helpers.

**Files:**

- `scripts/accounts/moves.py`, `scripts/agents/stop_resume.py`, `scripts/accounts/accounts.py`, `scripts/agents/member_launch.py`, `scripts/accounts/pane_moves.py`, `scripts/herdr/worker_panes.py` — live base paths and caller-supplied test-role facts.
- `docs/as-built/accounts.md` — claim store path and the test-only `generation` field.
- `scripts/accounts/test_moves.py`, `scripts/agents/test_stop_resume.py`, `scripts/agents/test_member_launch.py` — live base sequence tests that record staff reads, written file content and SSH requests.

**Binds later work:** a live call reads no staff record to decide the test-role path; each caller supplies the fact.

**Gotchas:** `claude_worker.py` and `accounts.py` near 1966 still launch with a bare staff ID, so a test role there takes the base pin path.

### Phase 7 — Close the live path review points  · status: done

#### As-built

- `agents move result` and `agents move retry` read the staff file for retained moves only when a claim file holds a matching pending request.
- `moves.clear_moves` keeps the base `rmdir` handling and reports a missing receipt folder. A test claim with no receipt still recovers.
- `moves.pin_member` checks the live pin store before the account selection, as on base.
- A mixed group from a peer machine moves live members before the test-member SSH preflight.
- One helper holds the test-role name check in `moves.py` and `stop_resume.py`; generation checks use `bool(generation)`.

**Files:**

- `scripts/agents/stop_resume.py`, `scripts/accounts/moves.py` — the live path corrections.
- `scripts/accounts/test_moves.py`, `scripts/agents/test_stop_resume.py` — staff-read, Clear, pin order, slow peer preflight and `accounts.main` pin expiry tests.

**Binds later work:** none beyond Phase 6.
### Phase 8 — Repair the phase 2 producer review  · status: done

#### As-built

- Live roles take the 471fb46106 path in `set_model.py` group scope, the `--account` CLI forms and the live hand-move pin. A UUID selector always takes the base path with no staff read; test roles are named by their `i1716-` name.
- No pre-stop history read and no `profile-switch-<operation>.txt` file. The destination prompt tells the new session to run `catch_up.py --since-compaction`, save the output to one file and read it in parts.
- Rollback saves its journal before it fences the destination, uses the saved source home, skips account checks, reverts the registry publish and restores the exact saved profile row. A proved destination with the wrong model, effort, account home or permissions rolls back. The same named command without a request ID resumes the open journal.
- Rollback clears the switch claim; Retry finishes a failed clearance from the terminal journal.
- A live group move with one test member makes no folder or log unless cleanup fails. Clear catches `OSError` and `SubprocessError` from the peer lookup and continues.
- Test roles: the pane continuation receipt waits within `start_seconds`; a failed pin check stops a non-idle move before the stop.

**Files:**

- `scripts/agents/set_model.py`, `scripts/agents/stop_resume.py`, `scripts/agents/restart.py`, `scripts/agents/shutdown.py`, `scripts/accounts/moves.py`, `scripts/accounts/accounts.py`, `scripts/accounts/pane_moves.py` — the repairs.
- `scripts/agents/test_set_model.py`, `scripts/agents/test_shutdown_cli.py`, `scripts/accounts/test_moves.py`, `scripts/agents/test_stop_resume.py` — live controls, crash points, UUID and named Retry, rollback row tests.

**Binds later work:** Phase 5 item 9 holds the three pass 3 minors.

### Phase 9 — Role-first keys in the model registry  · status: done

nate, 18:43 EST Dec 7 (brain tab): "implement the showrunner setting and make the other settings consistent with the not dumb approach"; 18:53 EST: "no - just implement it". brain accepted the key table. List 2537.

#### As-built

- Keys in one `[roles]` section: `<role>[.<instance>].model`, `<role>[.<instance>].service_tier`, `<role>.compact_window` (only for roles that have a window). The instance is encoded with `encode_component`; a namesake unit keeps one literal `/`. code-on adds `code_mode` on the same parser.
- One parser: `registry_rows.parse_role_key` returns `RoleKey(role, components, setting)`. One reader: `models_registry.role_setting(snapshot, role, instance, setting)` returns `RoleSettingValue(value, key)` or `RoleSettingAbsent()`; it tries the instance row, then the role row.
- Shell launches and `/default_models` resolve the profile, the active family and the tier through one `role-profile` Python call that reads the registry from stdin. Bash parses no profile.
- One migration writes the final form from the installed format. A copy of the live registry resolves the same family, model, effort, tier and compact window before and after; a second run changes nothing.
- Writers choose by the `[roles]` header: on a file with `[roles]` they write only role-first rows; on a file without it they write what 0f87c0ce99 writes, byte for byte. No writer migrates the live file. The live `config/models.conf` keeps the installed format until the 6b publication, which is nate's go.
- Compact-window diagnostics name the row the file holds.

**Files:**

- `scripts/lib/registry_rows.py`, `scripts/lib/models_registry.py`, `scripts/lib/autocompact.py`, `scripts/lib/conf_fixture.py`, `scripts/agents/set_model.py`, `scripts/agents/member_launch.py`, `scripts/review_links/accounts_page.py`, `scripts/accounts/accounts.py`, `scripts/whoami/quota_alert.py`, `scripts/production/add_unit.py`, `scripts/production/add_showrunner.py`, `scripts/production/staff.py` — keys, parser, reader, migration, Python writers.
- `scripts/agents/models_config.sh`, `scripts/agents/default_models.sh`, `scripts/agents/sync_codex_catalog.sh` — shell writers and the one resolver call.
- `config/README.md`, `docs/as-built/agent-registry.md`, `docs/as-built/accounts.md`, `docs/as-built/shutdown-and-restart.md`, `commands/set_model.md`, `commands/default_models.md` — the role-first form.
- Tests: `scripts/lib/test_models_registry.py`, `scripts/agents/test_models_config.sh`, `scripts/agents/test_sync_codex_catalog.sh`, `scripts/agents/test_models_conf_publish.py`, `scripts/agents/test_set_model.py`, `scripts/agents/test_member_launch.py`, `scripts/agents/test_shutdown_cli.py`, `scripts/agents/test_stop_resume.py`, `scripts/accounts/test_moves.py`, `scripts/review_links/test_accounts_page.py`, `scripts/whoami/test_quota_alert.py`, `scripts/production/test_add_unit_accounts.py`, `scripts/production/test_add_showrunner.py`, `scripts/production/test_unit_move.py`, `scripts/production/test_demote_showrunner.py`, `scripts/production/test_add_unit_rerun.py`, `scripts/production/test_transfer_unit.py`, `scripts/production/test_add_unit_staff_row.py`, `scripts/herdr/test_worker_panes.py`.

**Binds later work:** the 6b publication runs the migration on the live file. Phase 5 item 9 holds the three Phase 9 minors.

### Phase 10 — Restore evidence before a test-role switch publishes its owner  · status: done

familyplan 19:28 and 20:35 EST Dec 7, from pugsley's phase 3b review: a stopped or remote source stays fenced until the switch restores its evidence. pugsley 3b (b9ba36045c) is merged in 1ccbd54215.

#### As-built

- A test-role switch in `stop_resume.py` calls `state_backup_peer.restore_for_switch(member, destination, native_start=<encoded start proof>, account_home)` after `DESTINATION_PROVED`. The entry imports the revision and publishes the owner; the switch publication after it is idempotent. On `BackupRefused` the switch stays pending, publishes no owner and keeps the fence; Retry calls the entry again. Live roles skip the call.
- A group switch in `set_model.py` keeps each member claim while any member is pending. At a terminal group result, `moves.finish_profile_switch_group` clears the claims of all confirmed and rolled-back members under one lock and keeps pending requests. Retry of a saved result repeats the cleanup with no new write.
- The Berth and shutdown CLI fixtures pass a native start proof and a private peer revision to the real restore entry.

**Files:**

- `scripts/agents/stop_resume.py`, `scripts/agents/set_model.py`, `scripts/accounts/moves.py` — the code.
- `scripts/agents/test_stop_resume.py`, `scripts/agents/test_set_model.py`, `scripts/accounts/test_moves.py`, `scripts/agents/test_shutdown_cli.py`, `scripts/direct/test_phase_reservation.py` — tests.

**Binds later work:**

- pugsley 3c (pugsley-w3c) fixes three restore entry defects: worker-only groups, a unit switch into its own open run, and a row lock held during import. gomez merges that tip.
- Minor, deferred: after a restore refusal, Retry with a missing destination pane and stop proof rolls back and releases the fence (`stop_resume.py:1617`).

### Phase 11 — Repair the phase 9 producer review  · status: done

familyplan 21:29 EST Dec 7, brain review of 38dde6dc7e: "fix these and only these".

#### As-built

- With no `[roles]` section, every shell resolve, fresh or from a loaded table, runs the 0f87c0ce99 path: same output, exit status and processes, no `role-profile` call. With `[roles]`, a fresh resolve gets the table and the role profile from one `models_registry.py shell --launch` helper.
- One roles-configured check: `models_registry.roles_configured` in Python, `_models_config_roles_configured` in Bash.
- The setting-less `[roles]` row reader is removed. `parse_role_key` refuses a bad setting such as `unit.compact_windw`. A legacy key decoder remains only for saved receipts in `staff.py`.
- `docs/as-built/accounts.md`, `docs/as-built/agent-registry.md` and `docs/as-built/shutdown-and-restart.md` state the installed sections as live and the `[roles]` form as the form after the 6b publication.

**Files:**

- `scripts/lib/registry_rows.py`, `scripts/lib/models_registry.py`, `scripts/production/staff.py`, `scripts/agents/set_model.py`, `scripts/agents/models_config.sh`, `scripts/agents/default_models.sh` and the three docs — the fixes.
- `scripts/agents/test_models_config.sh`, `scripts/lib/test_models_registry.py` and the modules whose private fixtures moved to `.model` keys — tests.

**Binds later work:** brain's list of old readers for 6b went to wednesday for its 6b section.

### Phase 12 — Make the preview key equal the written key  · status: done

familyplan 22:20 EST Dec 7: brain's go for Phases 9 and 11 (natemerge order 21) with two notes, no block.

#### As-built

- `scripts/agents/set_model.py` `_preview_key` takes the key from the prepared write. The preview key always equals the written key: a first named row is `<key>.model` on an installed file and on a `[roles]` file; a role default on an installed file keeps its installed key.
- The installed `designer` dry-run JSON and preview ID equal 0f87c0ce99.
- No `models.conf` copy on natedev (7979 checked Dec 7 22:25 EST) has a `[roles]` row.

**Files:**

- `scripts/agents/set_model.py` — the fix.
- `scripts/agents/test_set_model.py` — the three preview cases.

### Phase 13 — Repair the phase 10 producer review  · status: done

familyplan 00:00 EST Dec 8, brain review of 164c5c13a5: "NOT go alone". Built on pugsley 3c-3f (merged in 2e06219dae, ddcf79adde, 62c3782ea3, bc0705c860).

#### As-built

- A test-role `set_model` switch calls `state_backup_peer.export_for_switch(operation, members)` through `stop_resume.export_profile_switch`. A single member exports after `STOPPED` and before the destination starts. A group partitions its test workers by unit director; each partition stops every member, exports once, then starts each destination. Live roles make no call.
- Retry from a journal at `PANE_RESERVED` or `DESTINATION_PROVED` with no recorded export exports first.
- A group submission saves `group_parents` before the first admission. Each partition's operation ID comes from the submission operation and the parent, so Retry reuses the admitted claims. There is one progress format.
- An admission refusal for one member gives a pending result for that member only. No SWITCH claim exists without a journal.
- Three real peer tests run `set_model` to a completed switch for a unit, a worker group across two directors and a producer with no run, with no replaced recovery helpers. The other switch tests replace the recovery helpers.

**Files:**

- `scripts/agents/set_model.py`, `scripts/agents/stop_resume.py` — the code.
- `scripts/agents/test_set_model.py`, `scripts/agents/test_stop_resume.py`, `scripts/agents/test_shutdown_cli.py` — tests.

**Binds later work:** none. Phase 14 closed the paused-worker minor.

### Phase 14 — Complete the test-role switch before the pilot  · status: done

familyplan 00:04 PST Dec 8, showrunner order after brain's go for bddea0c034. Built on pugsley 3g d9d709ffe8 (merged in 8e3d437e5b). Checkpoint 530ceb9c7e.

#### As-built

- A test-role switch calls `state_backup_peer.preflight_for_switch(members=...)` before the fence and the first stop: a single member before admission, a group once per partition. A `BackupRefused` refuses the switch with its reason. It stops no member and writes no claim or fence. Retry at `STOPPED` or later skips the preflight.
- A pending member does not hold its group down. Ready workers export and start; only the pending member waits.
- Retry of the same submission completes a worker paused between its stop and its export. A later switch for it is admitted. A completed worker stays complete if it pauses later.
- Retry reads main's `rollback_rows` progress and main's journals (no `exported` field). A switch that main started finishes by main's rules: no preflight, no export, no fence of a published successor.
- `stop_resume._admit_profile_switch` is private.
- `state_backup_peer._local_switch_recovery` notes that an operation has one revision. A test shows export and restore give the same host answer for a same-host and a cross-host switch.

**Files:**

- `scripts/agents/set_model.py`, `scripts/agents/stop_resume.py` — the code.
- `scripts/agents/test_set_model.py`, `scripts/agents/test_stop_resume.py`, `scripts/agents/test_shutdown_cli.py`, `scripts/backup/test_state_backup.py` — tests.

**Binds later work:** deferred minor: a worker that pauses after staging and before the group export can still start, because the pause write does not share the export lock.

### Phase 15 — Clean up after the phase 14 review  · status: done

familyplan 01:21 PST Dec 8, brain notes on 530ceb9c7e ("reviewed, go"). Checkpoint 0f242fffe5.

#### As-built

- Deferred recovery removes the old journal and work file after the claim points to the new operation.
- `moves.replace_admitted_member_move_request` replaces the admitted request under the claim lock. `stop_resume` calls no private `moves` function.
- The profile switch journal types live in `scripts/agents/profile_switch_journal.py`. `stop_resume` and `state_backup_peer` import them from there, so the two modules have no import cycle.
- A test covers deferred recovery from `STOPPED`.

**Files:**

- `scripts/accounts/moves.py`, `scripts/agents/stop_resume.py`, `scripts/agents/profile_switch_journal.py`, `scripts/backup/state_backup_peer.py` (one import line), `docs/as-built/staff-accessors.md` — the code and its accessor entry.
- `scripts/agents/test_stop_resume.py`, `scripts/accounts/test_moves.py` — tests.

**Binds later work:** deferred minor: a power loss right after the old journal removal can restore the old files, and Retry does not repeat the cleanup.

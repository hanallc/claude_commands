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

- Each continuing member has one move claim record, `member-move-claims/<native_row_key>`, holding the latest pending request, the admitted operation (`MemberMoveClaim`: request, generation, source account, continuation intent, `continued`) and a generation. Pane worker moves and native group moves share one API in `scripts/accounts/moves.py`: `queue_member_move`, `admit_member_move` (compare-and-swap on the selection revision), `record_member_move_continuation`, `mark_member_move_continued`, `finish_member_move`, `read_member_move_claims`.
- The claim survives a crash. Recovery finishes on the admitted account, sends the continuation prompt before it clears the claim, and keeps a claim with an undelivered continuation intent.
- A producer with an admitted claim recovers on the claim's frozen account under its original request ID; a move to a new pool account then gets the normal credit check.
- A hand move during an admitted group move recovers the group move first and runs in the same command.
- Account pins are per member and per family (`member_pins[staff_id][family]`): `StoredMemberPin`, `member_family_pins` and `migrate_member_pins` in `scripts/accounts/role_map.py`. Legacy flat pins migrate on the next locked write. A move to the selected Codex pool clears only the Codex pin.
- Ad hoc designer and reviewer jobs are filtered from group moves before any claim or stop.
- A failed peer pin read falls back to the group account (`scripts/agents/member_account.py`). The Claude worker capacity recheck reads stored usage with no sign-in check.

**Files:**

- `scripts/accounts/moves.py` — member claim store, admission, pins.
- `scripts/accounts/role_map.py` — per-family member pins and migration.
- `scripts/accounts/accounts.py` — worker group moves and producer recovery through the claim API.
- `scripts/accounts/pane_moves.py` — admission before a pane move stops a worker; continuation intent and delivery.
- `scripts/agents/stop_resume.py` — native group admission, hand move recovery, producer recovery.
- `scripts/agents/member_account.py` — member-scoped selection and peer fallback.
- `scripts/accounts/test_moves.py`, `scripts/accounts/test_role_map.py` — coverage.

**Binds later work:** the member claim API above is the only claim store; the frozen account of an admitted claim governs producer recovery; pin records stay internal.

**Gotchas:** `finish_member_move` refuses a claim whose saved continuation intent is not yet marked delivered. The pin code lives in `role_map.py`, below `moves.py`, to avoid an import cycle.

**Ruled out:** an `import_module` workaround for the pin import cycle.

### Phase 2 — Perform one recoverable live switch  · status: todo

**Depends on:** Phase 1, Phase 4
**Waits for:** wednesday phase 7 (its live Codex unit phase, formerly phase 4) and morticia phase 3 on `familyplan-worktree`.

morticia phase 3 supplies the reader of the summary and the turns since the last compaction (the catch-up tool each restart uses). Phase 1 supplies the move claim. wednesday phase 7 proves the compatible launcher on the published configuration. The switch uses that reader.

#### Work Order

**Goal:** Change a busy or idle continuing member’s family through one recoverable operator action.

**Test roles.** Use busy, idle and paused ordinary workers and a unit director. Include an active designer and reviewer in a private group with one ordinary worker. Use Phase 1’s active-job fixtures.

**Spec:**

1. Expose preview_move(scope, target, request_id) and apply_move(preview_id, request_id) for the CLI and console. Support an account move, a profile change, both together, or `remove_override` for one named member. Return each member’s before, desired, observed, eligibility, reason, revision and operation ID. Validate the preview against current staff and account state. Keep the existing same-family changes. Route an ad hoc profile edit to configuration for the next job. The edit creates no move claim and cannot stop or launch a job.
2. Confirm the published profile at the destination. Recheck the profile, member generation and claim immediately before stopping the source. Verify capacity and role permissions before source stop. Journal the work, receipts, holds, notices, original owner and phase mappings under the admitted claim. Fence source authority at the stop. The source session stops plainly, as `agents stop` does today. Drafted unsent text can be lost. Start or locate exactly one destination.
3. Prove its owner, permissions, actual model and effort. The destination reads the summary, where one exists, and the turns since the last compaction through morticia phase 3's reader (brain, List 2481). Restore registered role-specific state before releasing work. Publish the owner with a conditional staff transaction. Reconcile work and the latest pending request. Preserve dispatch and message IDs. Consult existing build, push and acceptance receipts before issuing work.
4. After stop, finish under the admitted revision. On failure, recover the original session under a new verified generation. Prove each superseded process stopped or lost authority. Uncertain reach retains the claim. A paused continuing member records a desired profile for its next authorized start. An admitted hand move interrupts immediately and restarts the last unfinished work. Enable each adapter only for test IDs after its recovery checks pass. This phase provides the recovery extension interface and tests each continuing role before its adapter is enabled; trials with open phase reservations belong to Phase 3.
5. Use the same preflight, export, restore and receipt checks for the four continuing roles. Refuse an unsupported role state before stopping its owner. Register recovery extensions before enabling their role class.
6. Preview `remove_override` by excluding the selected exact row. Return the deleted key, inherited key and effective triple. Bind the override and fallback revisions to the preview. An absent row is an idempotent result. Refuse default-row deletion and conflicting target fields.
7. Apply the conditional deletion through `RowChange` with an empty replacement. Publish the row’s absence. Preserve any account pin. Verify the destination against the inherited profile. Report pending on incomplete native proof. A changed fallback invalidates the preview. Retry without restoring the deleted row.
8. Test removal by changing the default after successful deletion. Resolve the next launch from the new default. Verify an unrelated member’s override survives. Use the same controller from the public CLI and Accounts.
9. Exercise the public combined command from wednesday phase 1 against a private unit. Preview with `--dry-run` and request ID `R`. Submit the same account and profile with `--preview-id P` and `R`. Lose the reply after commit. Restart the CLI and repeat the exact submission. Resolve an existing request before checking preview freshness. Return the original operation and result. Refuse a reused request ID with changed inputs. `finish_member_move` removes the admitted claim, so keep a durable request record that binds the request ID, the submitted inputs, the operation ID and the terminal result; test replay after the claim is cleared. Recheck the submitted fields against the token and current authority. Refuse a stale unclaimed preview or an ineligible account before any write or stop.
10. Close the claim-path races for test roles. Phase 1 findings: a selection edit between revision read and admission (one compare-and-swap on the authority host for pane and native moves; peer Retry and Clear read the claim by operation ID); no filesystem lock held during an SSH wait (worker launch, producer resume, the resume executor and a child restore under the director row locks); a producer admits only the current pool target; the acceptance races; at-least-once continuation with prepared, submitted-without-proof and receipt-confirmed states and `continuation unconfirmed` in the CLI and Accounts results; producer recovery on the frozen account with a live-account check; `clear_moves` keeps the producer request ID. Phase 4 review blockers: a peer with a saved nonzero generation; a lost finish call leaves the authority claim open; a pin write failure after the claim is saved; a hand move already on the account holds row locks during SSH; the group command confirms an unconfirmed continuation; two exits before transport leave zero deliveries; the saved result omits a queued hand move; a missing transcript or torn record raises. The set-aside attempt is `refs/gomez/phase4-set-aside`; its review replies are in the Phase 4 session folder. Phase 4 minor findings: a test-role hand move still waits on the base row lock while an active group move holds the row; a crash between the hand request save and the latest request removal lists a completed group move for Retry; a hand move can replace a newer queued pane request; a group command with test-role members waits for test pin cleanup; that cleanup can erase a newer hand pin; a corrupt pane receipt hides the saved Retry request.

**Files:**

- `scripts/agents/set_model.py` — impl owns operator entry and native model evidence.
- `scripts/agents/stop_resume.py` — impl owns fenced stop and recovery.
- `scripts/agents/restart.py` — impl owns restart the admitted work.
- `scripts/agents/test_set_model.py` — impl owns regression coverage for set model.
- `scripts/agents/test_shutdown_cli.py` — impl owns combined preview, submission and retry through the public parser.
- `scripts/production/worker_admission.py` — test owns member admission and dispatch.
- `scripts/production/staff.py` — test owns staff identity and conditional owner publication.
- `scripts/production/test_worker_admission.py` — test owns regression coverage for worker admission.
- `scripts/production/test_staff_operation.py` — test owns regression coverage for staff operation.

**Workers:** 2 writers

- `impl` — hub: `scripts/agents/set_model.py`. Own the files marked impl for operator entry, native adapters and the source stop.
- `test` — opens as impl. Own the files marked test for owner publication, admission and receipts.

**Constraints from prior phases:** Use wednesday phase 2’s native adapter in committed, isolated host fixtures. Consult morticia phase 2’s ownership receipt before resolving a moving member. Use morticia phase 3's reader since the last compaction and the Phase 1 claim. Phase 1 stores pins per member and per family (`role_map.member_family_pins`), clears only the Codex pin on a move to the selected pool, and falls back to the group account when a peer pin read fails; keep pin records internal and show the observed numbered account in the existing result. Use the Phase 1 claim API (`admit_member_move`, `finish_member_move`, `read_member_move_claims`, `record_member_move_continuation`, `mark_member_move_continued`) for test roles only: Phase 4 routes every live member to the base path through `is_test_role` (`scripts/production/development_roles.py`), the one predicate. wednesday phase 1 supplies the conditional writer. Test publication in paired fixture repositories. morticia phase 6 checks the installed revision. Run actual clients only in the private deployment. These are on `familyplan-worktree` before this phase starts: wednesday phases 1 and 2; morticia phases 2 and 3.

**Acceptance gate:** Switch an ordinary worker each way. Interrupt each journal step. Test concurrent edits, peer loss, unknown terminal, stale owner, queued revision and rollback. Require one accepted result. Preview and apply the private group move in each direction with both document jobs active. Only the ordinary worker receives a move claim. Verify the jobs keep their native IDs and families through completion. Require zero job pins, stops and relaunches. Require zero effects from the combined CLI preview. Count one claim, profile publication, account application, destination start and accepted result across both submissions. Verify the other family pin is preserved. Require a pending result when an admitted switch lacks proof of its frozen account. Match the native account and profile. Reject a wrong-family account without effects. Run `./scripts/lib/py -m unittest scripts.agents.test_shutdown_cli scripts.agents.test_set_model scripts.production.test_worker_admission scripts.production.test_staff_operation` and the affected gate.

### Phase 3 — Keep Berth reservations and parent operations  · status: todo

**Depends on:** Phase 2

Phase 2 supplies the transfer claim and verified destination. It already includes morticia phase 2’s parent and rename transactions.

#### Work Order

**Goal:** Keep each open phase’s reservation and parent authority after a live switch.

**Test roles.** Two parent showrunners, child director and workers with two open phase reservations.

**Spec:**

1. Before source stop, enumerate recorder-open and held phases. Save phase instance, repository, checkout, original Berth key, reservation, coordination run, baseline and lifecycle. Include bare-session fallbacks and pending releases. Distinguish absent enrollment from a missing required mapping.
2. Verify all pairs. Bind the new native generation to each original key under the claim. Pass that key through CARGO_BERTH_SESSION_ID for edits, sibling checks, repair, checkpoint, merge and release. Keep the source native ID out of destination agent variables. Derive each new phase key once. Never reacquire an existing reservation. A conflict keeps all work fenced.
3. Use the morticia phase 2 owner transaction for transfer, promotion and demotion while reservations are open. Verify both parents’ namesakes resolve their saved profiles after recovery. Exercise rename, pause, reboot and restoration through the existing entry points. Preserve parent authority and detached work.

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

- `impl` — hub: `scripts/direct/phase_reservation.py`. Own the files marked impl for reservation binding and merge release.
- `test` — opens as impl. Own the files marked test for parent and lifecycle operations.

**Constraints from prior phases:** Use Phase 2’s claim and generation. Reuse morticia phase 2’s named-row and parent receipts during lifecycle recovery. These are on `familyplan-worktree` before this phase starts: morticia phase 2.

**Acceptance gate:** Switch with two open phases. Edit and checkpoint each. Merge and release in reverse order. Retry release. Repeat after one binding and with one pending release. Verify both original run IDs and exactly one release each. Transfer, promote and demote a member with open reservations, and verify both parents' namesakes resolve their saved profiles after recovery. Run `./scripts/lib/py -m unittest scripts.direct.test_phase_reservation scripts.production.test_unit_move` and the affected gate.

### Phase 4 — Confine move claims to test roles  · status: done

**Depends on:** Phase 1

brain did not approve Phase 1: its claim code changes the live account move path. brain agreed to this repair (13 items, through familyplan 21:50 EST Dec 6). The first Phase 4 output (claim races and lock holds) is set aside at `refs/gomez/phase4-set-aside` (`b38c580b29`); its eight Phase 1 findings and ten review blockers move to Phase 2. Nate's rules: an account move never waits; development uses roles that do not exist in production.

#### Work Order

**Goal:** Make every live account move behave as base, and run the Phase 1 claim code only for test roles.

**Test roles.** Use the Phase 1 fixtures. Name each test member `i1716-<run>-<phase>-<name>`. Use one live-named worker, unit director and producer as the base controls.

**Spec:**

1. Add `is_test_role(name)` in `scripts/production/development_roles.py`. It is true only when the staff row name starts with `i1716-`. It is the one predicate for every unit; no other module checks the prefix (brain). It routes and never refuses. `_group_admission_preflight`, `admit_group_member` and `_admit_worker_move` run only for a test role. A live member takes the base path of `familyplan-worktree` `81e02e3ef6` at each entry point.
2. A test-role claim whose owner process is gone (pid and start time), or whose move ended in `ResumePending`, a failed stop or a crash, is taken over by the next batch. No refusal and no time limit.
3. A hand move does not recover the group move first. It supersedes the group claim at once, keeps the group request for Retry and restarts the work once. Remove `_recover_group_move_for_hand`. No refusal, no wait.
4. Add no new claim machinery. The claim-path races go to Phase 2.
5. For a test role, run the base checks ("nothing to move", "already on", idle close) before the claim is read.
6. Design and reviewer jobs move with the workers group, as on base: revert the ad hoc filter (`accounts.py` 4036, `pane_moves.py` 389, `moves.py` 2505-2506).
7. Remove the refusals: `worker_move_capacity`, "The worker move request changed.", "The destination worker is unavailable.", "the move owner changed during the group check", `MemberPinSelectionChanged`.
8. Remove `moves.record_group_admission`, the `GroupAdmissionScope` default and the reference and identity parameters of `group_member_admission`.
9. A live peer sends only base requests, so a peer on new code works with an authority on old code. A test-role request that the authority does not know falls back to the base path.
10. Correct `docs/as-built/accounts.md` 1136-1139: live members keep one flat pin; test roles have family pins and claims.
11. `resume_account` reads the base pin for a live member, with no extra SSH call. The member pin read runs for test roles only.
12. The live pin store keeps the base flat shape. Family pins go in a separate record for test roles only, so a revert keeps every live pin.
13. Tests: a second group batch after `ResumePending` behaves as base; a hand move with a stale claim reaches its target when the claim account cannot start; a peer on new code with the authority on old code; a plain hand move with a corrupt claim file; a live member move sends the base request sequence for a group move, a worker pane move and a hand move (brain); and the three Phase 1 acceptance tests for test roles: a peer admission row, a producer pool edit after preflight, and one account-flow race of two requests with a selection edit.

**Files:**

- `scripts/production/development_roles.py` — impl owns the test-role predicate (new).
- `scripts/accounts/moves.py` — impl owns the claim store gate and the removed surface.
- `scripts/accounts/role_map.py` — impl owns the separate test-role pin record.
- `scripts/accounts/accounts.py` — impl owns the group command base path.
- `scripts/accounts/pane_moves.py` — impl owns the worker move base path.
- `scripts/agents/stop_resume.py` — impl owns the native and hand move base path.
- `scripts/agents/member_account.py` — impl owns the base pin read.
- `docs/as-built/accounts.md` — impl owns the pin and claim facts.
- `scripts/accounts/test_moves.py` — test owns item 13 and the base request sequence test.
- `scripts/accounts/test_role_map.py` — test owns the pin record tests.
- `scripts/production/test_development_roles.py` — test owns the predicate test (new).

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/moves.py`. Own the files marked impl.
- `test` — opens as impl. Own the files marked test.

**Constraints from prior phases:** Keep the Phase 1 claim API for test roles. Do not add a second claim store or a second prefix check.

**Acceptance gate:** Each live-member test shows the base request sequence. Each new test fails on the Phase 1 tree. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map scripts.production.test_development_roles` and the affected gate.

### Phase 5 — Remove the test-role gate  · status: todo

**Depends on:** Phase 2, Phase 3
**Waits for:** morticia phase 7 on `familyplan-worktree` (the switch proved in the pilot windows) and nate's word that the family switch goes to all roles.

#### Work Order

**Goal:** Run one move path for every role.

**Test roles.** Use the Phase 4 base-sequence fixtures with live-named members.

**Spec:**

1. Remove `is_test_role` and `scripts/production/development_roles.py`. Remove every base path copy that Phase 4 kept for live members. No two paths stay (brain).
2. Migrate live flat pins to family pins on the next locked write. Keep a revert path that reads the flat shape.
3. Correct `docs/as-built/accounts.md` for the single path.

**Files:**

- `scripts/accounts/moves.py` — impl owns the single path.
- `scripts/accounts/pane_moves.py` — impl owns the single path.
- `scripts/accounts/accounts.py` — impl owns the single path.
- `scripts/agents/stop_resume.py` — impl owns the single path.
- `scripts/agents/member_account.py` — impl owns the single path.
- `scripts/accounts/role_map.py` — impl owns pin migration.
- `docs/as-built/accounts.md` — impl owns the as-built facts.
- `scripts/accounts/test_moves.py` — test owns the single-path tests.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/moves.py`. Own the files marked impl.
- `test` — opens as impl. Own the files marked test.

**Constraints from prior phases:** Use the Phase 2 claim and recovery for every role.

**Acceptance gate:** A live-named member moves through the claim path. No module references `is_test_role`. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map` and the affected gate.

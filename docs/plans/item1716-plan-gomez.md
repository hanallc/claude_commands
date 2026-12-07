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

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family with history. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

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
| 2, morticia 3 | History, retention and restart. `scripts/lib/transcripts.py:70–92`, `scripts/usage/transcript_retention.py:92–129,160`, `config/transcript_retention.conf:3–7`, `scripts/agents/catch_up.py:62,149,170,213`, `scripts/agents/stop_resume.py:164,2264`, `scripts/agents/restart.py:1368`. |
| 1, wednesday 5 | Pins, placement and stops. `scripts/agents/member_account.py:24,31`, `scripts/accounts/role_map.py:30,72`, `scripts/accounts/moves.py:56–70,101–165`, `scripts/accounts/accounts.py:3081,3165,3209,3244,4006`, `scripts/accounts/next_moves.py:262,290`, `scripts/accounts/unit_watchdog.py:329,453`, `scripts/production/codex_hard_stop.py:640,812`, `scripts/production/worker_capacity.py:215,647`. |
| 3 | Berth and hierarchy. `scripts/direct/prepare_session.sh:19–33`, `scripts/direct/phase_reservation.py:253–299,322–328,352–365,409–421,675–703,985–1019,1237`, `scripts/production/merge_checkpoint.py:754,2144`, `unit_move.py:280`, `promote_showrunner.py:163`, `demote_showrunner.py:116`, `unit_effort.py:196`, `scripts/agents/reboot.py:301`. |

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
**Waits for:** wednesday phase 4 and morticia phase 3 on `familyplan-worktree`.

morticia phase 3 supplies history. Phase 1 supplies the move claim. wednesday phase 4 proves the compatible launcher on the published configuration. The switch uses that reader.

#### Work Order

**Goal:** Change a busy or idle continuing member’s family through one recoverable operator action.

**Test roles.** Use busy, idle and paused ordinary workers and a unit director. Include an active designer and reviewer in a private group with one ordinary worker. Use Phase 1’s active-job fixtures.

**Spec:**

1. Expose preview_move(scope, target, request_id) and apply_move(preview_id, request_id) for the CLI and console. Support an account move, a profile change, both together, or `remove_override` for one named member. Return each member’s before, desired, observed, eligibility, reason, revision and operation ID. Validate the preview against current staff and account state. Keep the existing same-family changes. Route an ad hoc profile edit to configuration for the next job. The edit creates no move claim and cannot stop or launch a job.
2. Confirm the published profile at the destination. Recheck the profile, member generation and claim immediately before stopping the source. Verify capacity, history access and role permissions before source stop. Journal the work, receipts, holds, notices, original owner and phase mappings under the admitted claim. Fence source authority at the stop. The source session stops plainly, as `agents stop` does today. Drafted unsent text can be lost. Seal history and start or locate exactly one destination.
3. Prove its owner, permissions, history access, actual model and effort. Restore registered role-specific state before releasing work. Publish the owner with a conditional staff transaction. Reconcile work and the latest pending request. Preserve dispatch and message IDs. Consult existing build, push and acceptance receipts before issuing work.
4. After stop, finish under the admitted revision. On failure, recover the original session under a new verified generation. Prove each superseded process stopped or lost authority. Uncertain reach retains the claim. A paused continuing member records a desired profile for its next authorized start. An admitted hand move interrupts immediately and restarts the last unfinished work. Enable each adapter only for test IDs after its recovery checks pass. This phase provides the recovery extension interface and tests each continuing role before its adapter is enabled; trials with open phase reservations belong to Phase 3.
5. Use the same preflight, export, restore and receipt checks for the four continuing roles. Refuse an unsupported role state before stopping its owner. Register recovery extensions before enabling their role class.
6. Preview `remove_override` by excluding the selected exact row. Return the deleted key, inherited key and effective triple. Bind the override and fallback revisions to the preview. An absent row is an idempotent result. Refuse default-row deletion and conflicting target fields.
7. Apply the conditional deletion through `RowChange` with an empty replacement. Publish the row’s absence. Preserve any account pin. Verify the destination against the inherited profile. Report pending on incomplete native proof. A changed fallback invalidates the preview. Retry without restoring the deleted row.
8. Test removal by changing the default after successful deletion. Resolve the next launch from the new default. Verify an unrelated member’s override survives. Use the same controller from the public CLI and Accounts.
9. Exercise the public combined command from wednesday phase 1 against a private unit. Preview with `--dry-run` and request ID `R`. Submit the same account and profile with `--preview-id P` and `R`. Lose the reply after commit. Restart the CLI and repeat the exact submission. Resolve an existing request before checking preview freshness. Return the original operation and result. Refuse a reused request ID with changed inputs. `finish_member_move` removes the admitted claim, so keep a durable request record that binds the request ID, the submitted inputs, the operation ID and the terminal result; test replay after the claim is cleared. Recheck the submitted fields against the token and current authority. Refuse a stale unclaimed preview or an ineligible account before any write or stop.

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

**Constraints from prior phases:** Use wednesday phase 2’s native adapter in committed, isolated host fixtures. Consult morticia phase 2’s ownership receipt before resolving a moving member. Require the sealed morticia phase 3 manifest and the Phase 1 claim. Phase 1 stores pins per member and per family (`role_map.member_family_pins`), clears only the Codex pin on a move to the selected pool, and falls back to the group account when a peer pin read fails; keep pin records internal and show the observed numbered account in the existing result. Use the Phase 1 claim API (`admit_member_move`, `finish_member_move`, `read_member_move_claims`, `record_member_move_continuation`, `mark_member_move_continued`) and the Phase 4 rules: one admission authority, frozen account for producer recovery, at-least-once continuation. wednesday phase 1 supplies the conditional writer. Test publication in paired fixture repositories. morticia phase 6 checks the installed revision. Run actual clients only in the private deployment. These are on `familyplan-worktree` before this phase starts: wednesday phases 1 and 2; morticia phases 2 and 3.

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

### Phase 4 — Close the move claim races and lock holds  · status: todo

**Depends on:** Phase 1

Phase 1 closed with eight findings open after three repair rounds (nate: at most three repair rounds per phase). This phase finishes them. It waits for no other unit and runs before Phase 2, which depends on it; it is numbered last so that the phase numbers other plans cite stay the same. Each is a rare crash or race path; the realistic path passed in Phase 1.

#### Work Order

**Goal:** Make the Phase 1 move claim correct under a selection edit, a peer host and a remote wait.

**Test roles.** Use the Phase 1 fixtures: a private unit director, an ordinary worker with Claude and Codex pins, and a Codex producer.

**Spec:**

1. A selection change between the revision read and admission never saves a stale claim, on the authority host or on a peer. The check and the save are one compare-and-swap step on the authority host. A peer asks the authority host to admit; it never saves a claim from its own read. Native group moves (`moves.py` about line 1269) and pane moves (about line 400) use the same authority operation. Peer Retry and Clear read the claim from the authority by operation ID. (Phase 1 finding F002.)
2. Hold no filesystem lock during an SSH wait on any move path: the group run lock, the worker lock, the native row lock and the staff row lock. Read pins and the selection before the locks are taken, or release the locks for the wait. Compare the operation and generation on return. Phase 1 already releases the worker and run locks for remote pin checks and the native and staff row locks for remote group preflight; keep those tests as regressions. Fix the remaining paths: worker launch (`worker_panes.py`), producer resume (`member_launch.configured_launch`) and the resume executor in `stop_resume.py` (about line 4815). (F004.)
3. The Codex producer admits only the target that the current pool revision selects. A pool edit after preflight and before admission refuses before the stop. (F015.)
4. Add the acceptance tests Phase 1 left out: a peer admission row for item 1, a producer row that edits the pool after preflight for item 3, and one account-flow test that races two requests with a selection edit. (F008.)
5. A hand move during an admitted group move keeps the group request recoverable until the hand move can start. When recovery confirms the outcome, the hand move runs at once and restarts its unfinished work. If the deadline expires first, keep the hand request queued and give it to recovery: the native Retry command (`stop_resume.py retry`) for the group request runs the queued hand request once after the group claim settles. The existing move result shows the queued hand request. Invoke the unit watchdog once after the row locks are released. Add no refusal: nate's rule keeps hand moves immediate. (F007.)
6. Continuation delivery is at least once. Save the attempt through the `on_submission` callback just before transport. Use three explicit states: prepared, submitted without proof, receipt confirmed. After an attempt with no transcript receipt, keep the claim and the move result pending and report "continuation unconfirmed" in the CLI result and the Accounts result until the transcript proves delivery. A rare second prompt after a crash in the submit interval is accepted. (F018.)
7. A producer recovers on its frozen account. Pass the admitted account into the resume executor with `use_move_launch_account`. Check the native session and its live account before recording success or clearing the claim. Check credits before any move to the new pool. (F019.)
8. `clear_moves` keeps a saved producer request that matches the active admission and its frozen account, so producer recovery keeps its original request ID. Keep the strict producer ownership check. (F020.)

**Approach (from the Phase 1 Astra review; two Phase 1 tries per item failed):**

- Item 1: admit in one operation on the selection authority. Test a lost authority reply, then a retry with the same operation ID. Under the selection and claim locks, compare the current revision, the pending operation and the expected member generation. Commit the claim there, and make its pin update recoverable under the same operation ID. When the SSH reply is lost, read that decision by ID. A peer stops the member only after it confirms the admission and checks local ownership again.
- Item 2: resolve launch settings outside the locks and pass the checked settings into the resume call, including its executor thread. After the locks are taken again, check the member, native session, operation and generation before any action. At the fixture SSH boundary, probe every lock during worker launch, producer resume and rollback.
- Item 3: use the item 1 authority operation for producers. A new admission compares both the numbered account and the revision with the current workers pool under the selection lock. Recovery uses the frozen account of the existing claim.
- Item 4: use two public account-move calls with a barrier between the first revision read and admission. Exercise both orders of the edit and the admission, on the authority and peer fixtures. Assert at most one admitted owner, the correct numbered account and one delivery of unfinished work.
- Items 5 to 8: tests. Item 5: one transient failure and one failure that lasts through the deadline; the deadline case names who owns recovery. Item 6: a receipt that appears after recovery starts gets one submission; an uncertain transport permits one repeat; the CLI and Accounts results show `continuation unconfirmed`. Item 7: `codex2` admitted and `codex3` credit-blocked; run the real configured launch (not a `_resume_move` stub), check the launched `CODEX_HOME`, and keep the claim on a mismatch or on `MoveTargetNotReached`. Item 8: a tracked failed batch so that Accounts Clear reaches `_preserve_group_recovery`, then a pool pass; recovery uses the original ID, and Clear keeps a newer hand request.

**Files:**

- `scripts/accounts/moves.py` — impl owns admission on the authority host.
- `scripts/accounts/pane_moves.py` — impl owns worker move lock scope.
- `scripts/accounts/accounts.py` — impl owns group command lock scope.
- `scripts/agents/stop_resume.py` — impl owns producer preflight and resume lock scope.
- `scripts/agents/member_launch.py` — impl owns pin reads before locks.
- `scripts/herdr/worker_panes.py` — impl owns worker launch lock scope.
- `scripts/accounts/test_moves.py` — test owns regression coverage for items 1 to 8. Reuse the fixtures `PaneWorkerMoveTests` in `scripts/accounts/test_accounts.py` and `StopMoveTests` in `scripts/accounts/test_stop_move.py` (read only). Keep the passing Phase 1 cases as regressions.

**Workers:** 2 writers

- `impl` — hub: `scripts/accounts/moves.py`. Own the files marked impl.
- `test` — opens as impl. Own the files marked test.

**Constraints from prior phases:** Use the Phase 1 member claim API (`admit_member_move`, `finish_member_move`, `read_member_move_claims`). Do not add a second claim store.

**Acceptance gate:** Each new test fails on the Phase 1 tree and passes after this phase. Run `./scripts/lib/py -m unittest scripts.accounts.test_moves scripts.accounts.test_role_map scripts.herdr.test_worker_panes` and the affected gate.

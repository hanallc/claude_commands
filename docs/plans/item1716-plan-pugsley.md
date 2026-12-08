# Item 1716. Switch the model family for any staff role — pugsley

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A producer, showrunner, unit director, worker, designer or reviewer can use either family.
> **As-built disposition: amend** — `docs/as-built/agent-registry.md` and `docs/as-built/accounts.md`.
> **Production: familyplan** — unit `pugsley`; production doc `docs/plans/familyplan-production-live.md`

## Delegation Context

- **Project:** Item 1716 adds one operation to choose a profile and reconcile its members. Keep the producer → showrunner → unit director → worker hierarchy.
- **Project started:** 2026-12-06T23:08:02.267+00:00
- **Stack:** Python and shell in the Claude commands repository, native Claude and Codex clients, Herdr 0.9.5, and Nix on Linux and Darwin.
- **Layout:** All phases of this plan use the Claude commands repository.
- **Key files:** The inventory below gives the source entry points for the phases of this unit. Each Work Order gives its exact write set. Installed hook and skill files come from their tracked source.
- **Test lanes:** The Python modules keep their tests beside the source. The repository has no separate test lane for these changes.
- **Build, test and lint:** Run the affected gate from the phase checkout after committing the candidate. It checks a separate copy. Run the named focused test in that copy. Use the repository interpreter. See `scripts/direct/verify.sh:1062`.
- **Affected gate:** `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected`.
- **Invariants:** Preserve the hierarchy, identity, checkout and authorized work of each continuing member. Keep immediate hand moves and restart unfinished work for those members. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`.

**Role lifetime.** Producers, showrunners, unit directors and ordinary workers can change family. The new session reads what the old session holds since its last compaction: the summary, where one exists, and the later turns. Each unit keeps its named ordinary workers. Close their panes between assignments and resume them when needed. A producer, showrunner or unit director can start a designer or reviewer for one job. Each job starts a fresh conversation. Give it the plan or code, earlier findings and rulings, and Nate’s decisions. Keep the brief and reply as documents. The reviewer can read only. The designer can write only the plan files named in the brief.

**Test isolation for every phase.** Give each test member a fresh name and staff ID. Use a distinct `i1716-<run>-<phase>-<name>` prefix. Create its own staff row, private registry, configuration, account state, checkout and work queue. Use test parents and fixture transports on both hosts. Use a private console, List store, timers and message destinations. Refuse a group action, send, stop or write if any target falls outside the test IDs or private paths. Generate histories and pending work from test tasks. Real staff never serve as targets or controls.

**Live access.** These phases use installed services or files: Phase 5; wednesday phases 3 and 4; morticia phases 6, 7 and 8. Phase 5 closes old admissions, retires drained roles and verifies the owner’s live guide. morticia phase 6 verifies both installed decoders before either host publishes new role keys. Other phases use private copies, including their native clients. Limit new role switches and pilot jobs to test IDs.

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
| 5, morticia 1 | Runtime policy. `scripts/herdr/worker_panes.py:56–60,1456,1544–1560,1752,1942`. Under the active Codex home, inspect `AGENTS.md:60`, `config.toml:3,491`, `hooks.json:3,71,138,150`, and `rules/default.rules:1`. Check the installed Herdr state hook at `hooks/herdr-agent-state.sh:3–5`. |
| 1 | Showrunner registration and timers. In `scripts/production/`, inspect `update_registration.py:906,929`, `showrunners.py:134,236,298,307,425`, and `broadcast.py:334,355`. Check `commands/showrunner/produce.md:502` and its generated `showrunner-produce/SKILL.md:515`. |
| 1, wednesday 2, gomez 2 | Owner and result routing. In `scripts/production/`, inspect `staff.py:2007–2030,2737,2778`, `session_staff.py:139`, `live_units.py:36,154`, `session_pane.py:78`, `stall_watch.py:1420,1469`, and `worker_admission.py:132,215,290,331,432,481`. See `scripts/message/roster.py:1548–1592`, `scripts/message/send.py:3754,5513`, and `scripts/herdr/turn_end.py:435,502,698`. |
| 3 | Restore and replay. `config/state_backup.conf:3–16`, `scripts/backup/state_backup.py:162–175,206,384–432`, `scripts/direct/assign.sh:5`, `assign.py:806–809,832–834,1290`, `pass_record.py:1000–1046,1274–1296`, `progress_history.py:2091–2117,2185–2204`, `scripts/production/worker.py:1861–1864,1909–1924,1941–1954,4242–4249`. |
| 3 | Review artifacts. `scripts/herdr/turn_end.py:1849–1862`, `scripts/herdr/test_turn_end.py:1781,4036`, `scripts/herdr/worker_panes.py:2374–2377`, `scripts/direct/claude_worker.py:367`, `docs/direct/early_review.md:28,42–53`. |
| 5 | Ad hoc jobs and explicit review. `scripts/astra/astra_review.py:118–155,172–196,238–258`, `scripts/direct/assign.py:137–172,1075–1124`, `scripts/production/staff.py:1743–1744,2820–2852`, `scripts/herdr/worker_panes.py:85–109,1456–1463,1912–1954`. The current edit check is in `scripts/hooks/pre-tool-use-berth.py:89–100`. |
| 4 | Studio, List, Org Chart, Review, questions, Changes and For you. In `scripts/review_links/`, inspect `studio_page.py:78`, `list_page.py:454,4602`, `org_chart.py:84,150`, `review_page.py:133`, `change_page.py:908,913,2556–2568`, `investigations_page.py:68`, `for_you.py:563–595`, `new_item.py:855–861,875–880`, and `serve.py:1908,3378`. |
| 4, morticia 5 | Branches, Rebuilds, Alerts, Mockups, Placement disk, Settings and shared controls. In `scripts/review_links/`, inspect `branch_page.py:137`, `change_browser.py:203`, `alerts_page.py:226`, `images.py:356,457`, `placement_disk.py:26`, `settings_page.py:385`, `page_frame.py:67,98`, `review_submissions.py:1646,1856`, and `serve.py:184,2055,2070`. |
| 4 | AWS, Machines, Builds, Disks and usage. `config/console.conf:13–116`, `scripts/review_links/console.py:95,457–470`, `scripts/aws_target/aws_page.py:814`, `scripts/aws_target/machines_page.py:15`, `scripts/build_queue/memory_feed.py:88,363`, `scripts/disks/disks_page.py:101`, `scripts/usage/rollouts.py:134–149`, `scripts/usage/usage_report.py:40,128`, `scripts/statusline/adhoc_items.py:52`. |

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

### Phase 1 — Route results and notices by staff identity  · status: done

**Depends on:** none

#### As-built

- A staff row carries `RecordedOwnership(generation, family, host)` or `LegacyOwnership`. A legacy row routes exactly as on main. `resolve_owner` and `resolve_native_owner` in `staff.py` return `StaffOwner`, `OwnerFenced`, `OwnerStopped` or `OwnerUnproved`.
- `update_current_session(old, new, expected_owner=, owner_start=NativeOwnerStart(family, host, time))` changes a recorded row's session only from the observed owner. The /clear hook, worker replacement, producer transfer and showrunner recovery pass both.
- A delivery to a recorded owner holds a reservation: `Prepared`, then `Started` (the Herdr submission hook marks it just before input). Saved proof is `accepted`, `rejected` or `unproved`. Settlement confirms accepted, releases rejected and keeps unproved. `delivery_receipt_days` (7, `config/staff.conf`) trims accepted message IDs. Producer start receipts (staff ID, native session, family, host) are kept without that cutoff.
- `send.py`, `broadcast.py`, `roster.py`, `stall_watch.py`, `unit_watchdog.py`, `notifier.sh` and `turn_end.py` resolve recorded rows by staff ID. A recorded showrunner prompt goes to `staff:<id>`; a legacy one goes to `session:<id>`. A partial broadcast prints a retry command.
- Phase 1 added `bind_document_job(owner, job_id, role)` and the document-job binding types. Phase 2 removed them because nothing calls them; Phase 5 adds them back with its consumer.
- `update_registration.py` publishes recorded ownership for a Codex showrunner, so recorded rows reach live code paths.

**Files:**
- `scripts/production/staff.py` — owner records, resolvers, delivery reservations and settlement, owner receipts, job binding.
- `scripts/production/session_staff.py`, `showrunners.py`, `live_units.py`, `session_pane.py` — owner and reach resolution.
- `scripts/production/update_registration.py`, `staff_session_identity.py`, `producer_transfer.py`, `add_showrunner.py` — registration and conditional owner changes.
- `scripts/production/worker_admission.py` — native session proof; the Herdr import is local to `publish()`.
- `scripts/message/send.py`, `scripts/message/roster.py`, `scripts/production/broadcast.py`, `scripts/production/stall_watch.py`, `scripts/accounts/unit_watchdog.py`, `scripts/herdr/turn_end.py` — delivery by staff ID with reservation proof.

**Gotchas:**
- `detached_runs.py`, `progress_history.py` and `worker_admission.py` are in the verify helper import chain. A module-level import of a heavy module there makes the verify fixture load in a separate process. `scripts.direct.test_verify_python_starts` and `scripts.direct.test_verify_wait_holder` catch it.

**Ruled out:**
- Four rare delivery cases (F006, F022, F032, F034) are not fixed here, under the three-round rule; `docs/plans/item1716-plan-pugsley-next.md` holds them.

### Phase 2 — Keep live roles on the base route  · status: done

#### As-built

- `is_test_role` in `scripts/production/development_roles.py` (copied from gomez `e67b4fc035`) is the one predicate. It selects names that start with `i1716-`.
- `staff._read_ownership` and `_resolve_owner` return legacy ownership for every name that is not a test role. A live row routes exactly as on main and never holds a `pending_deliveries` entry. A rename to a live name drops recorded ownership and pending deliveries.
- Live paths match main in `send.py` (once-per-key skip without a staff read; `_once_uses_staff_receipt` needs `owner_generation`, `delivery_id` or a `FixedStaffLookup` with recorded owner proof), `broadcast.py` (no `BROADCAST_DELIVERY_ID` for live-only peers; no printed retry for legacy rows), `stall_watch.py`, `update_registration.py`, `turn_end.py`, `staff_start.py`, `stop_resume.py` and `unit_watchdog.py` (the base early return runs first). The peer ssh command carries `--recover-committed` only with an expected owner.
- `notifier.sh` timers take `--test-role` (field `TEST_ROLE`). Only a timer with that field uses the staff route.
- `staff.fence_owner`, `bind_document_job`, `record_delivery`, `DocumentJobBinding`, `NoDocumentJob`, `ActiveDocumentJob`, `resolve_document_job`, the `job_binding` field, their `owner-write` subcommands, `session_pane.py staff` and the document-job paths in `turn_end.py` and `notifier.sh` are removed. Old rows with `job_binding` stay readable.
- The pane launch reader is `scripts/herdr/launch_records.py`. `staff.py` imports it inside `_producer_start`; `pane_launch.py` re-exports its names. `staff.py` does not import `pane_launch`.
- `docs/as-built/staff-accessors.md` names each test-role gate.

**Files:**
- `scripts/production/development_roles.py` — the test-role predicate.
- `scripts/production/staff.py` — the ownership gate at the source; delivery retention by `delivery_receipt_days`.
- `scripts/herdr/launch_records.py` — pane launch records, with no staff import.
- `scripts/message/send.py`, `scripts/message/notifier.sh`, `scripts/production/broadcast.py` — test-role delivery routes.
- `scripts/aws_target/hana_runtime.files`, `scripts/lib/python_startup/sitecustomize.py` — list the two new modules.

**Binds later work:** New staff routes gate on `is_test_role` and keep main's route for live and legacy rows. The ad hoc jobs work adds back `bind_document_job` and the job-binding types from `b9ef869b48`. `staff.py` must not import `pane_launch`.

### Phase 6b — Quota under manual family selection  · status: done

**As built:** `docs/plans/item1716-plan-wednesday.md` Phase 6 specs 1, 6, 12, 13 and 15, on branch `pugsley-w6b` (`ab2bff120c`, brain repairs `e7e75a7565` and `c2191e5588`) from join `52d8c5eb2e`. Manual quota policy runs only when `QUOTA_TEST_ROLE` names a test role and both `HOME` and the quota state file are private; otherwise every path is main's. Live use of spec 1 waits for nate's go.

**Open note (spec 15, brain 2026-12-07 17:54):** the workers-stay notice never names a destination. A staff delivery receipt records the delivery ID and `accepted_at` but not the native account, so a receipt is no proof of acceptance on an account (a unit moved from codex2 to codex3 keeps its old receipt). brain kept "no destination without proof" and added no runtime record. A test covers the codex2 to codex3 case. To name a destination later, the receipt must record the Codex account.

### Phase 6a — `/default_models` writes for the role tables  · status: done

**As built:** Phase 6 specs 16 and 17, on branch `pugsley-w6a` (`1c278dfdb9`, brain text fix `547c93b16f`) from join `52d8c5eb2e`. Role-table writes apply only to tasks the role tables resolve; installed-format output matches main byte for byte. `commands/default_models.md` keeps main's text and adds only the after-migration lines; the full new text goes in with the 6b publication. The drain of stale operator editors (spec 16) is a publication step.

### Phase 3 — Restore assignments and review artifacts  · status: done

**As built:** specs 3–6 and the unfenced export, manifest and verification of spec 1 (familyplan split, 2026-12-07 16:17), on branch `pugsley-w3` (`ba44b1a01a`, repairs of `dd8b54a5e4`) from `f895083bbe`. All paths are for test roles; live rows, live passes, the live AWS backup profile and the normal launcher behave as on main.
- `scripts/backup/state_backup.py`, `config/state_backup.conf`: a separate peer profile exports test-role run records in order (claim, pass, stage, prompts, receipts, bindings, the phase `worktree` file, `frozen_called_agent` and `frozen_main_agent`). The peer's copy is verified by bytes and SHA-256; status reports the verified revision and lag, and copy resumes at the first missing or damaged revision. The work order must be the one the recorder pass names.
- `scripts/direct/progress_history.py`, `pass_record.py`: restore relocates a pass under the recorder lock with its original IDs, launcher arguments, delivery line, prompt and stage-two digests, and keeps the first source's delivery record across repeated relocations. Every target is validated before any write. Evidence never moves backward: durable acceptance (recorder or staff) wins and is saved in the recorder; a start without proof stays pending with zero sends; prepared or rejected retries once. The restore interface returns `RestoredAssignment`, `NoVerifiedRevision` or `UncertainDispatch`.
- `scripts/direct/assign.py`, `scripts/production/worker.py`: `assign.sh` resumes the saved pass and dispatch IDs with the saved model, effort, fix cause, claimed checkout and saved subdirectory. The target check runs before the start is recorded. A row renamed to a live name takes main's path.
- `scripts/production/staff.py`, `scripts/herdr/turn_end.py`: delivery evidence imports under the staff authority lock for a current test row only.
- Live paths match main (brain repair): the live worker dispatch keeps main's staff exceptions and returns a confirmed submission before any recovery read; the recovery completion check runs only for a test role, so a live pass after a rename gets the base result; phase start resolves the run owner only for a test role; `--resume-pass` and `--dispatch-id` exist only for test directors, so a live director gets main's argparse error. The test resume path in `assign.py` returns before `no_worker_mode` and `start_hold`; `worker.py assign` applies both (`test_restored_review_assign_applies_no_worker_mode_and_start_hold`).
- `scripts/backup/state_backup_peer.py` holds the peer commands, so `state_backup.py` keeps main's imports and the hourly AWS run loads no peer code. `peer-copy` refuses every target except the test-role peer folder, whose name reads the Linux workstation alias from `machines.conf`; with no Linux workstation it refuses with one line. There is no config key for the folder; Phase 3 changes no config file. `docs/as-built/state-backup.md` lists the peer commands.

### Phase 3b — Fenced restore and catch-up context  · status: todo

**Depends on:** Phase 3
**Waits for:** gomez phase 2 on `familyplan-worktree`.

gomez phase 2 supplies the admitted operation, frozen profile and ownership fence. Build spec 1's export under the recovery operation's fence, spec 2 and spec 7 below, with the acceptance rows that need the fence, the watchdog entry points or the catch-up reader. Specs 3–6 and the rest of spec 1 are built (Phase 3); keep their behavior. Files: `scripts/production/worker_admission.py`, `scripts/backup/state_backup.py`, `scripts/backup/state_backup_peer.py`, `scripts/backup/test_state_backup.py` and the watchdog fixtures. Add the gomez Phase 10 entry `state_backup_peer.restore_for_switch(*, destination: StaffId, native_start: str, account_home: Path) -> None`: a live role returns at once; a test role checks the claim generation, imports verified evidence and releases the fence; a failed check raises `BackupRefused` and keeps the fence.

#### Work Order

**Goal:** Resume an accepted or pending assignment from a verified peer backup.

**Test roles.** Unit director, implementation worker and ordinary read-only `worker.review` pass on paired test hosts.

**Spec:**

1. Back up the four continuing roles beside the AWS selection. Exclude ad hoc native sessions and role state. Their input documents and replies stay with the caller. Export the claim, pending request, owners, frozen profiles, work order, recorder pass, stage, prompts, receipts, messages, bindings and phase mappings. Exclude account homes, credentials and private drafts. Copy revisions to the peer in order. Report verified recoverable revision and lag.
2. Restore outside the source tree. Fence both hosts under the claim. Compare staged records with live processes, receipts and later revisions. Import without overwriting newer evidence. Missing proof keeps dispatch fenced.
3. Key recovery by run, phase instance, staff ID, slot, pass instance_id and delivery.completion_id. Preserve original launcher arguments, delivery line, artifact paths, prompt digests and confirmed sends. Keep legacy launcher keys. Resolve retained passes under the recorder lock before starting a pane.
4. Rebind prompt_file and its launcher arguments together. Map the stage-two prompt, reply, ready, status, completion action and final diff separately. Regenerate the pending delivery.line with the saved completion marker. Preserve original bytes and original delivery evidence. Pass the saved pass UUID through `assign.sh` (`scripts/direct/assign.sh:5`; `assign.py:828–830` allocates it) to `worker.py assign --new-pass-instance-id`. Pass the saved stage completion ID as `--dispatch-id` (`worker.py:1901–1922` checks it). Require MatchedDispatch or its stage-two form before native startup.
5. When ready, archive the exact final diff with SHA-256, stage-one reply and ready state. Bind them to the pass and its <instance>-2 ID. Verify the relocated diff before publishing the relocated sentinel. A premature snapshot or damaged diff keeps stage two pending. An accepted stage sends zero times. A proven unsent stage sends once. Uncertain delivery stays fenced.
6. Restore staff delivery evidence with the assignment. Use the saved delivery states at `scripts/production/staff.py:793–854` and the reservation, retention and settlement code at `staff.py:3937–4073`. Under the staff authority lock, import evidence only for a current test row. Preserve newer evidence for the same delivery and attempt. Use durable recorder proof to skip an accepted stage or fence an uncertain stage, including after staff receipt expiry (`_retain_deliveries` expires accepted receipts and old unproved starts). A prepared or rejected delivery can retry. A started delivery without proof stays pending and sends zero times. Use distinct states at the restore interface for a verified revision, no verified revision and an uncertain dispatch.
7. Give a restored cross-family role only the catch-up context. `extract_transcript` at `scripts/production/worker_admission.py:340–360` reads the full transcript. A restored role must not get that extract.

**Files:**

- `scripts/direct/assign.py` — impl owns resume the original recorder pass.
- `scripts/direct/pass_record.py` — impl owns validate saved pass and stage identity.
- `scripts/direct/progress_history.py` — impl owns transactional recorder path relocation.
- `scripts/production/worker.py` — impl owns restore the saved dispatch ID.
- `scripts/production/staff.py` — impl owns import of delivery evidence under the authority lock.
- `scripts/production/worker_admission.py` — impl owns the catch-up context for a restored cross-family role.
- `scripts/herdr/turn_end.py` — impl owns result and stage delivery evidence.
- `scripts/herdr/test_turn_end.py` — impl owns regression coverage for turn end.
- `scripts/direct/test_assign_launcher.py` — impl owns restored pass identity, stage-two relocation and recorder proof through the normal launcher.
- `config/state_backup.conf` — test owns distinct peer backup profile.
- `scripts/backup/state_backup.py` — test owns consistent export, restore and verification.
- `scripts/backup/test_state_backup.py` — test owns regression coverage for state backup.

**Workers:** 2 writers

- `impl` — hub: `scripts/direct/assign.py`. Own the files marked impl for recorder, staff import, hook and Herdr dispatch. Own the typed import under the recorder and staff locks.
- `test` — opens as impl. Own the files marked test for backup export, restore and integration fixtures. Own the verified backup manifest and the restore entry.

**Constraints from prior phases:** gomez phase 2 fences watchers and supplies one operation and owner generation. A restored role reads only the summary and the turns since its last compaction, through the restart catch-up tool. This is on `familyplan-worktree` before this phase starts: gomez phase 2. Phase 1 shipped these staff APIs in `scripts/production/staff.py`: `resolve_owner`, `update_current_session(old, new, expected_owner=, owner_start=NativeOwnerStart(...))`, delivery reservations `Prepared` and `Started`, and proof `accepted`, `rejected` or `unproved`. `progress_history.py` and `worker_admission.py` are in the verify helper import chain. Keep each new import there inside the function that needs it. Phase 2 gates each new staff route with `is_test_role` (`scripts/production/development_roles.py`) on the current row. Preserve main’s route for live and legacy rows. A live row never holds a `pending_deliveries` entry. Use morticia phase 3’s catch-up reader through the gomez phase 2 recovery operation. Export one verified revision under that operation’s fence. Run managed recovery on the role-map host. Preserve the peer’s early return in `unit_watchdog.run`.

**Acceptance gate:** Restore both native families through assign.sh after removing the original phase directory from the fixture. Use distinct partial and final diffs. Have the ordinary review worker read the delivered path. Verify the final bytes, digest and unique line. Repeat import with the watchdog active. Require original IDs, one pending send, zero accepted-stage sends and zero sends for missing or changed bytes. Restore one delivery in each state and import it again. Require that newer evidence survives, accepted skips, prepared and rejected retry, and started without proof stays pending with zero sends. Check that the restored context holds the summary, where one exists, and the later turns. Put an older fixture marker before the last compaction. Require that the marker is absent from the restored context and the backup payload. Replay after the receipt cutoff and after a test row becomes live. Require zero duplicate stage sends and zero evidence imported into the live row. Interrupt the export between recorder and staff writes. Retry restore with both watchdog entry points active. Require that only a complete revision releases the fence. `impl` tests restored pass identity, stage-two relocation and recorder proof through the normal launcher. Use a live-named fixture with retained Phase 1 fields and verify the same reach, result and side effects as main. Run `./scripts/lib/py -m unittest scripts.backup.test_state_backup scripts.herdr.test_turn_end scripts.direct.test_assign_launcher scripts.direct.test_verify_python_starts scripts.direct.test_verify_wait_holder` and the affected gate.

### Phase 4 — Resolve console owners and attribute usage  · status: todo

**Depends on:** Phase 1, Phase 2

Phase 1 supplies current staff reach, delivery identity and owner generations.

#### Work Order

**Goal:** Display the correct member and deliver each console action to its current owner.

**Test roles.** Use a producer, showrunner, unit, ordinary worker and Mac caller in a private console and List store. Use dated designer and reviewer receipts on both hosts.

**Spec:**

1. Read owner and reach through the common staff resolver on every route in the inventory. Resolve native family and host at action time. Carry the action ID through retry. Preserve List redirects, question ownership and the deciding user. Use `resolve_owner` and `resolve_native_owner` at `scripts/production/staff.py:1129–1136`. A legacy row keeps its existing route. Include the saved retry and List delivery entry points in `scripts/review_links/serve.py` (`retry_review_delivery` at `serve.py:3699`, `deliver_list_notice` at `serve.py:5641`).
2. Replace the Change page’s constructed Claude address. Preserve the Codex thread ID on a Mac New item submission. Forward the family-qualified caller and generation. Reject stale caller proof. Preserve author, assignee and return route. Resolve open cards again after transfer. Give each console action a staff delivery ID and pass it as the send delivery ID. `scripts/message/send.py:7675–7678` derives an ID only from some key types. Forward the caller from `scripts/review_links/new_item.py:925–950`. Reuse the saved action ID on retry, re-resolve the current test owner, and return the existing `DeliveryOutcome` variants. Keep the review key and the postmaster proof check at `scripts/review_links/change_page.py:2574–2604`. Return the existing `DeliveryOutcome` variants, not `Literal["skipped", "pending"] | None` (`change_page.py:2557`). Show the sender a delivery result for fenced, stopped and unproved owners. Keep raw generations and reservation tokens out of every display.
3. Attribute historical usage to the role at event time. Deduplicate shared transcript files. Keep host totals and provider token categories separate. Enumerate configured and server-only routes, including pages with no role keywords.
4. Add `producer`, `designer` and `reviewer` to the usage ledger’s role type and validator. See `scripts/usage/agents_log.py:25–27,60–63`. Import the producer’s dated native owner receipts from Phase 1. Record each document job’s role under its native ID and job ID. Use the original event time on delayed import. Keep historical role values readable. Keep ordinary `worker.review` distinct from high end review. The producer start receipts are the historical attribution input. `delivery_receipt_days` trims delivery evidence at `staff.py:4020–4034`, but not the start receipts that `_with_owner_receipt` records at `staff.py:4076–4084`. Share the collector’s three review-lens states (`KnownReviewLens`, `ReviewLensUnrecorded`, `LensNotApplicable` at `scripts/usage/collect.py:126–141`) with `agents_log`. Decode historical missing and `simplify` values at the ledger boundary.
5. Provide a durable usage receipt writer keyed by job ID on the launch host. Store the host, role, family, native ID, outcome and dated usage per native turn. Keep turn timestamps, token categories and native turn keys. Save only numeric usage and identifying metadata. Keep the receipt outside the session store. Commit it atomically before cleanup. Repeated capture of a turn counts once. Preserve incomplete capture for retry and report any unmeasured interval. Distinguish complete usage capture from an unmeasured interval with distinct states. Keep that state through cleanup recovery.
6. Import these receipts alongside ordinary transcripts in both local collection and Mac collection. The existing scans read native folders at `scripts/usage/collect.py:1104–1105,1211–1212`. Link the job ID to the same native turns when both sources cover them. Reuse the turn identity at `scripts/usage/collect.py:418–430`. Verify job identity and turn counts when importing each receipt. Expose totals by job, role, family and host after the native store disappears.

**Files:**

- `scripts/review_links/change_page.py` — impl owns deliver staff actions.
- `scripts/review_links/new_item.py` — impl owns preserve caller identity on forwarding.
- `scripts/review_links/list_page.py` — impl owns List owner actions.
- `scripts/review_links/review_submissions.py` — impl owns deliver question and review actions.
- `scripts/review_links/test_new_item.py` — impl owns regression coverage for new item.
- `scripts/review_links/test_change_page.py` — impl owns regression coverage for change page.
- `scripts/review_links/serve.py` — impl owns the saved retry and List delivery entry points.
- `scripts/review_links/test_serve.py` — impl owns regression coverage for the server routes.
- `scripts/review_links/page_frame.py` — impl owns the shared owner control (`page_frame.owner_control` at line 107) and checks its callers through `test_serve.py`.
- `scripts/review_links/test_list_page_delivery.py` — impl owns regression coverage for List delivery.
- `scripts/review_links/test_review_submissions.py` — impl owns regression coverage for question and review delivery.
- `scripts/review_links/studio_page.py` — impl owns resolve studio owners.
- `scripts/review_links/test_studio_page.py` — impl owns regression coverage for studio owners.
- `scripts/review_links/org_chart.py` — impl owns resolve hierarchy and role labels.
- `scripts/review_links/review_page.py` — impl owns resolve review owners.
- `scripts/review_links/test_org_chart.py` — impl owns regression coverage for org chart.
- `scripts/usage/agents_log.py` — test owns dated producer and document-job roles.
- `scripts/usage/collect.py` — test owns the receipt writer, local and Mac imports, and turn deduplication.
- `scripts/usage/test_agents_log.py` — test owns role validation and historical reads.
- `scripts/usage/test_collect.py` — test owns local imports, retry and duplicate native turns.
- `scripts/usage/test_collect_mac.py` — test owns delayed and repeated Mac imports.
- `scripts/usage/usage_report.py` — test owns attribute usage at event time.
- `scripts/usage/test_usage_report.py` — test owns regression coverage for usage report.

**Workers:** 2 writers

- `impl` — hub: `scripts/review_links/change_page.py`. Own the files marked impl for console routes, shared controls and their tests.
- `test` — opens as impl. Own the files marked test for usage receipts, collection, reporting and their tests.

**Constraints from prior phases:** Phase 1 resolves family, host, native reach and owner generation by staff ID. Keep native addresses scoped to their sessions. Use private numeric receipts to test the writer and both readers before Phase 5 integrates them. Phase 2 gates each new staff route with `is_test_role` (`scripts/production/development_roles.py`) on the current row. Preserve main’s route for live and legacy rows. A live row never holds a `pending_deliveries` entry. Import dated owner receipts for test producers only.

**Acceptance gate:** Deliver and retry one staff action after a switch. File once from a Codex thread on the Mac. Verify one item, original author and current assignee. Check each inventory route, shared control and historical total on desktop and mobile. Verify the Change page reaches the current owner and reopened cards use the new assignee. Verify measured producer, designer and reviewer totals through the reporting command on both hosts. Seal fixture job usage, remove its native store, and collect again after restart. Compare every provider category by job and role with the original measurements. Include an overlapping native scan and peer replay. Require each turn once. Lose the reply of a console action after a switch. Require one delivery and an accurate pending or accepted result with no raw generation shown. Show the result for a fenced, stopped and unproved owner. Import a producer start receipt older than seven days late through both collectors. Require the original role, family and host totals in the reporting command. For each configured or server-only route, verify its owner action through the shared control, or record the code path that has no owner action. Lose the response and retry both saved Review and List actions. Require one delivery with the original author and deciding user. Use a live-named fixture with retained Phase 1 fields and verify the same reach, result and side effects as main. Run `./scripts/lib/py -m unittest scripts.review_links.test_change_page scripts.review_links.test_new_item scripts.review_links.test_org_chart scripts.review_links.test_serve scripts.review_links.test_list_page_delivery scripts.review_links.test_review_submissions scripts.review_links.test_studio_page scripts.usage.test_usage_report scripts.usage.test_agents_log scripts.usage.test_collect scripts.usage.test_collect_mac` and the affected gate.

### Phase 5 — Replace persistent design sessions with ad hoc jobs  · status: todo

**Depends on:** Phase 3, Phase 4
**Waits for:** wednesday phases 5 and 6 on `familyplan-worktree`.

Phase 3 finishes the shared dispatcher, worker, pass recorder and turn-end hook. Its prerequisites supply profile resolution, native launch, permissions and staff publication. Phase 4 supplies the usage receipt writer for both native clients.

#### Work Order

**Goal:** Any producer, showrunner or unit director can start a fresh designer or reviewer for one document job.

**Test roles.** Use three test parents, one of each kind. Give each parent named designer and reviewer profiles. Include an ordinary named worker as a control. Use private staff, registries, documents and accounts on both hosts. Include an unregistered caller for standalone `/astra_review`.

**Spec:**

1. Expose `assign.sh --role ROLE --request-id ID --prompt BRIEF --cwd CHECKOUT [--profile-name NAME]`. Accept either approved role key. For staff dispatch, verify the caller’s staff ID and kind. Admit producers, showrunners and unit directors with or without an open unit phase. Use normal dispatch, staff validation, admission and completion for all six combinations. Keep ordinary worker admission and `--new-worker` name validation. The role text of both jobs says: A call for a designer or a reviewer asks for a high end design or a high end review. The normal code review of a unit stays `worker.review`.
2. Accept the raw profile name separately from the temporary worker address. Use the wednesday phase 1 encoder for lookup. For `--profile-name 'layout #1'`, try `ROLE.layout%20%231`, then the role default. Generate a valid temporary worker address from the job ID. Keep the ordinary worker name check at `scripts/direct/assign.py:182–184`.
3. Save one family-neutral brief with the caller, plan or code, prior findings, rulings, Nate’s decisions and allowed plan paths. Record an empty list when there are no earlier findings or decisions. Bind the brief and its document revisions before launch. The caller keeps the brief, reply and acceptance receipt. The trusted recorder saves the reply.
4. Enforce read-only review on Claude and Codex. Restrict each designer to its canonical plan paths. Allow edits only through a tool that checks the job’s file list at write time. Disable shell and other tools that can bypass that check. Reject symlink escapes and renames outside the list. Verify the native policy before prompt delivery. Test allowed edits and denied writes through both clients. Deny the start if enforcement is unavailable.
5. Route generic jobs through the configured family, model and effort. Preserve the explicit `/astra_review` requirement for Codex, literal `gpt-6-astra` and `xhigh`. Verify all three before delivery. Exercise both managed and standalone review, including the behavior-review caller. Use the job receipt for completion.
   For standalone consultation, use the private run folder that `/astra_review` creates. See `scripts/astra/astra_review.py:84–88,147–155,249–256`. Reserve a unique folder before dispatch and return its path as the retry handle. Use the host and canonical folder as the consultation request identity. Persist the brief digest and job ID there before native launch. Use `/astra_review --retry RUN` to reopen that folder and reconcile its receipt. Keep `--read` read-only. A new consultation gets a new folder. Reject retry paths outside the runner’s consultation root. This route permits only explicit read-only Astra review.
6. Before launch, atomically bind the request identity to one job ID. Staff requests use the caller’s staff ID and request ID. Standalone requests use the consultation identity. Save the role, raw profile name, requested paths, input digest, effective profile and launch state. The current launcher allocates a pass ID at `scripts/direct/assign.py:828–830`. Represent `JobLaunchNotStarted`, `JobLaunchUnproved` and `JobLaunchProved` as distinct states. Only `JobLaunchNotStarted` permits a start. Find the saved native launch or its receipt by job ID before any retry. Permit a start only when the journal proves no start occurred. A retry returns its running state or saved result. Refuse changed inputs under either saved identity. Keep the request pending when native state is uncertain. Test concurrent retries and lost launch and completion acknowledgments. Require one job, one native start and one accepted reply.
7. Start each distinct request from its documents. Record the host, account, checkout, native ID and actual session-store path in the launch receipt. Verify the path selected by the running client. Record any disposable root and any native option that disables persistence. Publish Phase 1’s verified job binding before delivering the prompt. Add back `bind_document_job` from commit b9ef869b48 (`scripts/production/staff.py`); Phase 2 removed it. Gate it on `is_test_role`. For a fresh job, publish its native owner before binding it. For a recorded session change, pass the observed `expected_owner` and an explicit `NativeOwnerStart`. A legacy caller keeps its existing route. Retain its dated role for usage. Retire the active binding with the temporary row. Keep private stores outside ordinary worker history and backups. Capture usage in a separate, nonresumable receipt through Phase 4’s writer. Capture native usage events during the job when the client has no persistent log. On completion or interruption, stop the writer of native session data. Flush final usage under the job ID before removing session data. Remove only job-owned session data and retire the temporary row. Keep the caller’s documents, outcome and usage receipt. Recover unfinished capture and cleanup by job ID after a crash. Publish final cleanup only after usage and store checks agree.
8. On interruption, record the outcome under the same request and job IDs. Record one notice ID for the original caller. Restore the test-role job completion and retry consumers from commit b9ef869b48 in `scripts/herdr/turn_end.py` and `scripts/message/notifier.sh`. Phase 2 removed them. Add back `resolve_document_job`, `DocumentJobBinding`, `NoDocumentJob`, `ActiveDocumentJob` and the `job_binding` field from b9ef869b48; Phase 2 removed them. Use `resolve_document_job` for the bound owner. Keep the saved outcome after retirement. The test timer keeps a notice until matching acceptance. The legacy timer starts no extra process. Save the reply or interruption outcome durably where the caller can read it. Keep the notice pending until the matching staff receipt proves acceptance. `scripts/message/send.py:7140–7145` reconciles known staff routes before a local skip. A retry returns the saved outcome without a second job or notice. Retry delivery with that ID until the caller acknowledges it. Reconcile that receipt after host or acknowledgment loss. Test interruption and duplicate hook delivery on both native clients. Require one notice, zero automatic replacement jobs and no resumable session. A caller can authorize a new request using the saved documents. Finalize cleanup from the stored launch paths on both completion and interruption. A repeated cleanup preserves the same usage totals.
9. Close the four delivery cases in `docs/plans/item1716-plan-pugsley-next.md` as that file states them: F006, F032, and F022 with F034. Pass the private job and delivery gates before any live step. Then rehearse the Phase 5 live cutover with private old rows, active jobs and queued messages on both hosts. Stage the new revision separately. Exercise the old edit guard at `scripts/hooks/pre-tool-use-berth.py:89–97` and completion after pane closure at `scripts/herdr/turn_end.py:608–627`. Simulate a host loss and a lost acknowledgment during the drain.
10. Close new legacy admissions on natedev and the Mac under one cutover ID. Fence opens, adoptions, dispatch to existing seats and new queue writes at their authority. The existing `new_open` switch guards new opens at `scripts/astra/design_roles.py:1079–1094`. Confirm both fences before taking the final inventory. Direct new notes to the owning caller. Keep the entire old runtime reachable on both hosts. Bind admitted jobs to its launcher, hooks, imported modules, edit checks, completion, routing and configuration throughout the drain. Preserve their pending records.
11. Let admitted jobs finish under their old permissions. Reconcile each job, reply, final hook and reservation with its holder. For each queued message ID, verify accepted delivery or a durable handoff acknowledged by the owning caller. Preserve its source, text and disposition. Follow the recorded destination for transferred ownership. Keep both fences and the old runtime if any job, note or host receipt is unresolved.
12. Require matching cutover receipts from both hosts before activating the replacement or retiring old rows. Each receipt identifies the cutover, revision, closed admissions, completed job IDs and message dispositions. Repeat the inventory under the fence after a restart. Archive briefs, replies, decisions and dispositions with their callers. Retire each drained row by its recorded ID and generation. Compare the drained row’s ID and generation under the retirement transaction; `staff.retire` at `staff.py:5022` accepts only an ID today. Enable fresh test jobs first. Keep production staff outside all test cohorts.
13. After both receipts, remove the two role modules, tests, placement configuration, old role guide and Lasting roles instructions. Remove `DesignWorkerClaim`, `DurableDesignRole`, `--target durable-design-role`, `--design-role`, `design_claim` and `held_review`. Remove claim recovery, adoption, release actions, the census and role queues. Read historical receipts without resuming old sessions. Preserve ordinary worker roles, phase holds and review locks. Use the existing `worker` status line for both jobs, as rendered at `scripts/statusline/assignment.py:70–71`.
14. Update the board activity mapping at `docs/plans/units-board-readable.md:190`. Map `designer` to `writes the design`. Keep `verification` mapped to `runs the checks`.
15. After both drain receipts, update the SDLC showrunner’s live guide during cutover. Resolve the current owner and document through `production_doc.read_production` at `scripts/production/production_doc.py:200–209`. Verify the owner, host, canonical path and current text before editing. The current path is `~/.claude/docs/plans/sdlc-production-live.md`. Replace the held-role instructions at lines 26–30 with the fresh-job commands and guide. Update other active directions there that still require the retired roles. Preserve historical decisions and concurrent edits. Have the owner reread the live guide and record its path and content hash with the cutover. Keep this ignored document outside Git. Main removed the tracked guide in `a91e77c942`.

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
- `scripts/accounts/test_unit_watchdog.py` — test owns the F006 proof-write failure case.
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
- `scripts/herdr/pane_launch.py` — record job launch receipts, only if they need a change here.
- `scripts/herdr/test_pane_launch.py` — cover any `pane_launch.py` change.
- `scripts/herdr/test_side_pane.py` — replace the retired policy lookup at line 101 and retain the consultation permission check.
- `scripts/herdr/test_turn_end.py` — update fixtures and checks.
- `scripts/herdr/test_worker_panes.py` — update fixtures and checks.
- `scripts/herdr/turn_end.py` — record one reply and close the job pane.
- `scripts/message/notifier.sh` — impl restores the test-role job notice retry.
- `scripts/message/test_notifier.py` — test owns the test timer and legacy timer cases.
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
- `scripts/message/send.py` — impl owns the delivery cases F006 and F032 and the settled skip.
- `scripts/message/test_roster.py` — update fixtures and checks.
- `scripts/message/test_send.py` — update fixtures and checks.
- `scripts/message/test_top_level.py` — update fixtures and checks.
- `scripts/production/behavior_review.py` — replace the reviewer census with a job receipt.
- `scripts/production/broadcast.py` — impl owns the printed retry for F022 and F034.
- `scripts/production/rename_unit_test_support.py` — update fixtures and checks.
- `scripts/production/role_terms.toml` — remove the old terms and their document anchors.
- `scripts/production/staff.py` — validate role-specific parents and retire claims.
- `scripts/production/staff_test_support.py` — update fixtures and checks.
- `scripts/production/test_behavior_review.py` — update fixtures and checks.
- `scripts/production/test_broadcast.py` — test owns the F022 and F034 retry cases.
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

- `impl` — hub: `scripts/direct/assign.py`. Own launch, staff publication, completion, messaging, runtime configuration, the package manifest and the designer brief.
- `test` — opens as impl. Own fixtures, test modules, tracked commands, guides and generated instruction sources. The verified SDLC owner edits the live guide.

**Constraints from prior phases:** Use wednesday phase 6’s published keys for both roles. Use wednesday phase 5’s native launch and pane publication APIs. Keep the compatible reader available until final cleanup. Use the ordinary dispatch receipt from Phase 3. Use Phase 4’s numeric usage receipt. Give the new roles only their job documents. These are on `familyplan-worktree` before this phase starts: wednesday phases 5 and 6. `worker_admission.py` is in the verify helper import chain. Keep each new import there inside the function that needs it. Keep raw generations and reservation tokens internal. The broadcast sender sees a retry command only when a replay is safe. Phase 2 gates each new staff route with `is_test_role` (`scripts/production/development_roles.py`) on the current row. Preserve main’s route for live and legacy rows. A live row never holds a `pending_deliveries` entry. Distinguish complete usage capture from an unmeasured interval and keep that state through cleanup recovery. Merge the private job path behind `is_test_role`. Keep the installed legacy routes through the private rehearsal. Obtain the authorized live cutover before closing admissions or removing the old runtime.

**Acceptance gate:** Start each role from each parent on both families. Test the default, `'layout #1'`, and concurrent requests for that name. Verify a later job cannot read a private marker from the first. Retry the unregistered fixture at `scripts/astra/test_astra_review.py:88` from its original folder after a lost acknowledgment. Require one read-only native launch and one saved reply without a caller staff row. Verify a separate folder starts a separate job. Use a live-named fixture with retained Phase 1 fields and verify the same reach, result and side effects as main.

On both families, test one completed job and one interrupted job. Inspect the actual store path in each launch receipt, including any private root. Verify the store contains no session file or index entry that can restore the native ID. Invoke native resume with that exact store selection, original account and checkout. Also probe the normal account store if it differs. Require an explicit missing-session result. Exclude permission, authentication and network errors as proof. Confirm an ordinary named worker resumes through the same client. Use `scripts/herdr/worker_panes.py:1597–1603`. Verify caller access to the brief, reply or interruption notice, and final usage receipt. Repeat the group move with active jobs from the new launcher.

Start jobs from producer, showrunner and unit callers on both families. Include a recorded caller that transfers and a legacy caller that keeps its existing route. Test a stale job binding. Fail settlement once, deliver a duplicate hook, and transfer the caller after the native store and temporary row are gone. Require the saved outcome and no second job or notice. Run the completion test of each delivery case in `docs/plans/item1716-plan-pugsley-next.md`.

Run the four added suites for the direct command, showrunner guard, side pane and kill action. Run `scripts.direct.test_verify_python_starts` and `scripts.direct.test_verify_wait_holder`. Check both registered showrunner hooks and the native read-only launch arguments. Check the board guide’s `designer` and `verification` mappings. Run `scripts.agents.test_restart` with an ordinary `review` dispatch as the successful Codex control. Keep the separate invalid `impl` profile and its refusal. Check the accepted review worker restarts exactly once. Run the Astra work, Astra review, worker admission, Berth hook and behavior review suites. Run the affected gate. Require the owner’s live guide receipt, both host cutover receipts and zero active callers of retired entries across tracked files, installed skills and the package manifest.

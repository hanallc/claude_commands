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

**As built:** `docs/plans/item1716-plan-wednesday.md` Phase 6 specs 1, 6, 12, 13 and 15, on branch `pugsley-w6b` (`ab2bff120c`, brain repairs `e7e75a7565` and `c2191e5588`) from join `52d8c5eb2e`. Manual quota policy runs only when `QUOTA_TEST_ROLE` names a test role and both `HOME` and the quota state file are private; otherwise every path is main's. Phase 6e (`6519a31b9a`, List 2399) removed the automatic Codex to Claude move for all roles, so spec 1 has no live part left.

**Open note (spec 15, brain 2026-12-07 17:54):** the workers-stay notice never names a destination. A staff delivery receipt records the delivery ID and `accepted_at` but not the native account, so a receipt is no proof of acceptance on an account (a unit moved from codex2 to codex3 keeps its old receipt). brain kept "no destination without proof" and added no runtime record. A test covers the codex2 to codex3 case. To name a destination later, the receipt must record the Codex account.

### Phase 6c — Config key for the Codex workers move, off path  · status: done

**As built:** on branch `pugsley-qk` (`d754c44efd`), nate's order (List 2399, 07:31-07:42 PST Dec 8). Phase 6e removed its key and readers.

### Phase 6d — Key off: quota refresh and the return to Codex  · status: stopped

Stopped by nate's order of 08:49 PST. Its `/quota_refresh` part is in Phase 6e.

### Phase 6e — Remove the automatic move from Codex to Claude  · status: done

**As built:** on branch `pugsley-qk` (`6519a31b9a`) on top of `d754c44efd`, nate's order (List 2399, 08:49 PST Dec 8). Codex workers never move to Claude by themselves. The fallback state, `switch_back`, the restore and `codex_workers.move_to_claude` are gone. An empty Codex pool keeps the family, starts no-worker mode and sends nate's push. `move_workers_now(target, initiator)` in `scripts/whoami/quota_alert.py` is the one entry for direct and scheduled worker moves to a Codex or a Claude account; it records the move as nate's, sets no hold and makes no return at the weekly reset. Moves between Codex accounts and test-role isolation stay. `/quota_refresh` ends no-worker mode at once.

### Phase 6f — Repair of Phase 6e: failed moves and the refusal handler  · status: done

**As built:** on branch `pugsley-qk` (`028a4057c9`), brain's repair round 1 on `6519a31b9a`. A failed Claude pane move is recorded, clears the pending move and never stops the quota pass. A new move of nate replaces an unfinished one. The refusal handler uses `readings.workers` and checks the role map under the lock. Queued Codex moves keep cause `auto`. A queued move from Claude may return to the selected Codex account. A test role runs queued Claude moves only with a private registry and a private queue. `append_routing` is gone; old journal rows stay readable. `move_workers_now(target, initiator)` is unchanged.

### Phase 7a — Showrunner astra review route  · status: done

**As built:** on branch `pugsley-ar` (`b277b48752`) from main `0605562efd`. `astra_review.run_review` sends an enrolled showrunner to the read-only consultation pane, so a showrunner with `run=NoRun` gets its review. Units and other callers keep their route.

### Phase 6g — Follow-up to Phase 6f: every move error and the notices  · status: done

**As built:** on branch `pugsley-qk` (`2df2be9bde`), brain's follow-up on `028a4057c9`. Any pane mover error is a failed move, and later queue entries run. The blocked notice says the worker family changed to Claude and names the workers that did not move. A failure found at a later pass start sends that notice once. The refusal handler acts only for the current role owner. A replayed pending move keeps cause `auto`.

### Phase 7b — An interrupted pass frees its worker  · status: done

**As built:** on branch `pugsley-ip` (`cbf269d2d2`) from main `3a76760255`, familyplan's go. An ended pass with status `interrupted` frees its idle pane the same way as a canceled pass; a pane that is not idle stays kept. This replaces the panedone2 rule that held the pane for a late stage DONE. `worker.py list` shows `worker DONE` while a pass waits for the worker's DONE line.

### Phase 7c — A document job keeps its own launch profile  · status: done

**As built:** on branch `pugsley-dj` (`e6dca56831`) from main `e6d6428293`, familyplan's order (List 2450). `member_launch.launch_member` returns `LaunchWithoutStaff` for a launch with no staff row whose environment carries `DOCUMENT_JOB`, so a document job keeps its own model and effort. A plain launch from a unit checkout still resolves to the unit. The key has one definition, `member_launch.DOCUMENT_JOB_ENV`; `astra_work.JOB_ENV` reads it.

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

### Phase 3b — Fenced restore and catch-up context  · status: done

**As built:** on branch `pugsley-w3b` (`b9ba36045c`), with phase 3 order 18 merged in. All new paths are for test roles; live backup profiles and live restore behave as on main.
- `scripts/backup/state_backup_peer.py`: managed export runs under the recovery operation's fence and reads native transcripts; unfenced export does not. `restore_peer` and `restore_for_switch(*, member, destination, native_start, account_home)` check the claim generation, the destination process on both hosts and peer verification, import the work order, phase mapping and inbox, then release the fence. A failed check raises `BackupRefused` and the fence stays. `restore_for_switch` returns at once unless `member` is a test role; no switch calls it yet. Recovery holds `moves.claim_lock` only to read and compare claims and briefly before each owner publication, so a live account move never waits. Lock order is test-member row locks, then `claim_lock`. No move path takes `claim_lock` and then a row lock: the `claim_lock` blocks in `moves.py`, `accounts.py:4750`, `stop_resume.py` (`_group_claim_lock` callers, `:2009`, `:4089`) and `state_backup_peer.py` only read or write claim files or send a signal, and `_claim_move_request` takes the claim lock with its row already locked. The source cannot be the destination. Unfenced restore needs no peer. A missing archive revision is fetched from the peer.
- Replay of an accepted stage keeps the recorded stage-one digest after the pass advances, accepts a cleared claim with a `WORK_CONFIRMED` journal, and skips inbox import for published members.
- `scripts/direct/progress_history.py`, `scripts/production/worker_admission.py`: a restored cross-family role gets only the catch-up context; restored stage-two prompts drop the full-transcript instruction, and catch-up replay keeps the stage-two prompt hash.
- Open with wednesday: `worker_panes.py:2712` must pass `CatchUpHandoff.opening()` as the startup context.

### Phase 3c — Restore entry fixes for the switch  · status: done

**As built:** on branch `pugsley-w3c` (`8f9b2de6aa`) from Phase 3b (`b9ba36045c`). Same-host in-place import uses an explicit opt-in in `progress_history.py`; every other caller keeps the overlap refusal.

gomez's switch review found three blockers in `restore_for_switch`. Fix them in `scripts/backup/state_backup_peer.py`, its tests and `docs/as-built/state-backup.md`:
1. A worker-only switch group exports and restores a real peer revision without a director claim.
2. A local unit switch restores into its own open run; any other overlap still refuses.
3. Restore holds no staff row lock during import, so an account move never waits.

### Phase 3d — Short export locks and inbox import  · status: done

**As built:** on branch `pugsley-w3dx` (`1da85aa796`) from Phase 3c (`8f9b2de6aa`). Managed export holds member row locks only for the fence write. Inbox import holds the inbox file lock (`worker_lifecycle.py:250`) around each read-merge-write. Host compare uses `staff.worktree_host()`. `export_for_switch(*, operation, members)` derives the run and work orders, is idempotent per operation, and stages member-only revisions for roles with no open run; `restore_for_switch` then skips the run step. gomez owns the caller.

### Phase 3e — Inbox writer lock and switch export edges  · status: done

**As built:** on branch `pugsley-w3e` (`fdd9b5f2df`) from Phase 3d (`1da85aa796`). No production inbox writer exists since `ce529466f2`; the import keeps the inbox lock. `export_for_switch` returns at once for live rows and unknown IDs, refuses a test worker whose unit director is live, and accepts a rolled-back group member on retry. Export reads and stages on the member host; fence and owner writes go through the staff authority route, so the caller needs no host check. Each source host has its own test-role archive sequence.

### Phase 3f — Switch export cleanup  · status: done

**As built:** on branch `pugsley-w3f` (`c415cc214f`) from Phase 3e (`fdd9b5f2df`). The inbox export and import are removed. `export_for_switch` returns at once only when no member is a test role and refuses a group that mixes test members with live or unknown members. `export_for_switch` and `restore_for_switch` both run on the member host.

### Phase 3g — Same-host switch without the peer  · status: done

**As built:** on branch `pugsley-w3g` (`d9d709ffe8`) from Phase 3f (`c415cc214f`). A switch on one host stages the revision and restores from the local staged revision, checked by its SHA-256 and predecessor link. The peer copy is a later backup and never fails the switch. A cross-host switch keeps the peer route. If the launch host is unknown at export, the export stages locally and restore uses the proved destination host. `preflight_for_switch(*, members)` checks the permanent export refusals before the first stop, takes no claim and writes nothing; only a cross-host switch checks the peer.

### Phase 3h — In-place restore keeps the director's run files  · status: done

**As built:** on branch `pugsley-w3h` (`1e573b9ed2`), one commit on Phase 3g (`d9d709ffe8`). An in-place restore (same run, same host) skips the run artifact write and compare, so a Retry after a director write keeps the director's bytes. A relocated restore keeps the compare. Matching recorded host names skip the alias lookup.

### Phase 4 — Resolve console owners and attribute usage  · status: done

**As built:** on branch `pugsley-w4` (`b52d1ef39c`) from `32f2ce4370`. All new owner paths are for test roles; live console routes and the live usage report behave as on main.
- `scripts/review_links/` (`change_page.py`, `new_item.py`, `list_page.py`, `review_submissions.py`, `serve.py`, `page_frame.py`, `studio_page.py`, `org_chart.py`, `review_page.py`, `branch_page.py`): owner and reach come from the staff resolver at action time for a test-role owner. One action keeps one saved delivery ID across retries; each explicit `resend-reply` takes a new one. A missing receipt is pending, never failed, and the redirected page shows pending, fenced, stopped and unproved results. A cached fence gives way to the active owner. A lost New item reply returns the first filing; the draft survives a 409. Mac forwarding keeps the Codex thread and generation; a named live caller does no staff read, and an unnamed live Codex caller does one silent local read, starts no new process, and keeps main's command, output and exit. A missing staff row and a failed staff read keep main's alert and notice paths.
- `scripts/usage/collect.py`, `agents_log.py`, `usage_report.py`: a job-keyed receipt writer and local and Mac imports attribute each native turn to its role, family and job at event time. Turn keys stay stable across hard links, path replacement and inode reuse. Receipts supply token counts and transcripts supply model, effort and first-edit data, so both import orders agree. A saved unmeasured gap is never narrowed. Live transcripts keep main's path and cursor rules, and backfill keeps main's lens rule: on a copy of the live store and transcripts, all 13 usage reports from main and the tip are equal. The ledger adds `producer`, `designer`, `reviewer` and the `rerun` lens and keeps missing, `simplify` and named lenses distinct. The report adds the `family` and `job` dimensions and five raw token metrics.

- Live differences from main, accepted by brain:
  1. Four new tables, empty for live data.
  2. One side row in `codex_turn_corrections` when a replaced file gives a turn with a different model.
  3. One staff read in each collector pass, with one stderr line when the read fails.
  4. The report lists show the `family` and `job` dimensions and five token metrics.
  5. One silent local staff read for each unnamed Mac caller of `/new_item`.
  6. One staff read for each scheduled notice.

### Phase 5a — Replace persistent design sessions with ad hoc jobs (specs 1–9)  · status: done

**As built:** on branch `pugsley-w5` (`9282a075e1`), with wednesday-p6b `086436677f` and `9a9cb6f9ec` merged. Every new route is for test roles; live roles keep main's routes.
- `scripts/production/worker.py`, `worker_admission.py`, `scripts/direct/assign.py`: a document job (designer, reviewer, behavior review) starts a fresh native worker from a saved brief. The job keeps its own launcher and receipt. A transcript `DONE` proves completion after resume; a proved no-start permits a retry; a lost pane records an interruption and cleans up. Retry identity is the saved request fields. Large documents go in a private file. Codex shell tools are off for both job roles.
- `scripts/message/send.py`, `scripts/production/broadcast.py`, `staff.py`: once-per-key receipts carry acceptance and settlement times through peer export and import. Broadcast replay uses the saved recipients.
- `scripts/agents/stop_resume.py`, `set_model.py`, `scripts/herdr/pane_moves.py`: active jobs go through job cleanup and keep their saved profiles. A job move does not wait.
- Native proof on private fixtures: resume, permitted edit and fixture cutover pass for Claude and Codex. The two-host cutover receipts, the owner's live guide receipt and the zero-caller check belong to Phase 5b.

The Work Order below stays for Phase 5b (specs 10–15).

**Split:** Phase 5a builds specs 1–9, the private test-role job path, on `pugsley-w5` (Phase 3b merged with Phase 4). Phase 5b builds specs 10–15. The Work Order below covers both. In Phase 5a, `scripts/lib/models_registry.py`, `scripts/herdr/worker_panes.py`, `scripts/agents/stop_resume.py` and `scripts/agents/set_model.py` stay with their owners.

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
   For standalone consultation, use the private run folder that `/astra_review` creates. See `scripts/astra/astra_review.py:84–88,147–155,249–256`. Reserve a unique folder before dispatch and return its path as the retry handle. Use the host and canonical folder as the consultation request identity. Persist the brief digest and job ID there before native launch. Use `/astra_review --retry RUN` to reopen that folder and reconcile its receipt. Keep `--read` read-only. A new consultation gets a new folder. Reject retry paths outside the runner’s consultation root. This route permits only explicit read-only Astra review. The consultation pane keeps the read-only sandbox and adds the read-only `host_diagnostics` MCP tools (`scripts/astra/host_diagnostics.py`), so a consultation can read host processes and locks.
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

On both families, test one completed job and one interrupted job. Inspect the actual store path in each launch receipt, including any private root. The job runs in the selected account home, so its session stays in the account store. Verify that cleanup removes the job's own session files and that no job state names the native ID for a later resume. Confirm an ordinary named worker resumes through the same client. Use `scripts/herdr/worker_panes.py:1597–1603`. Verify caller access to the brief, reply or interruption notice, and final usage receipt. Repeat the group move with active jobs from the new launcher.

Start jobs from producer, showrunner and unit callers on both families. Include a recorded caller that transfers and a legacy caller that keeps its existing route. Test a stale job binding. Fail settlement once, deliver a duplicate hook, and transfer the caller after the native store and temporary row are gone. Require the saved outcome and no second job or notice. Run the completion test of each delivery case in `docs/plans/item1716-plan-pugsley-next.md`.

Run the four added suites for the direct command, showrunner guard, side pane and kill action. Run `scripts.direct.test_verify_python_starts` and `scripts.direct.test_verify_wait_holder`. Check both registered showrunner hooks and the native read-only launch arguments. Check the board guide’s `designer` and `verification` mappings. Run `scripts.agents.test_restart` with an ordinary `review` dispatch as the successful Codex control. Keep the separate invalid `impl` profile and its refusal. Check the accepted review worker restarts exactly once. Run the Astra work, Astra review, worker admission, Berth hook and behavior review suites. Run the affected gate. Require the owner’s live guide receipt, both host cutover receipts and zero active callers of retired entries across tracked files, installed skills and the package manifest.

### Phase 5r — Document job repairs  · status: done

**As built:** on `pugsley-w5` (`60f4c3a592`), with 3g and gomez phase 14 (`530ceb9c7e`) merged. A caller with no staff row keeps the legacy review route; `/astra_review` text is as on main; a job runs in the selected account home with no credential copy; `staff.runtime_id` and `_profile_edit` behave as on main. A job gets one reminder after a turn end without `DONE`, then a time limit that records an interruption and keeps the transcript. Retries refuse changed input content; one open designer job for each plan path. The job code is in `scripts/production/document_job.py`; names use `DOCUMENT_JOB` and `document-jobs`.

### Phase 5s — Document job repairs, round 2  · status: done

**As built:** on `pugsley-w5` (`a06725ff5a`), with Phase 3h merged. `/astra_review` reads the caller once. The retry digest keeps plan paths and excludes their content. `document_job` is imported only on job paths. `document_job_idle_limit_minutes` in `config/design_roles.conf` counts from the last transcript change. The lens rule and the `test_astra_review` setUp are as on main. Each document job refusal states its reason.

### Phase 5b — Live cutover and removal of the old design roles (specs 13–15)  · status: in progress

**Depends on:** Phase 5a. nate's go: List 2450, natedev alone.

Fresh document jobs are the only form on main. Three real proofs passed on natedev on 2026-12-17 (main `66c31ca760`): a design job, a review job and a split behavior review of a unit land. Specs 10–12 (cutover ID, drain receipts, generation check) are dropped (brain, 2026-12-16): no row has an active pass, and the Mac has no row.

**Step c — retire.** familyplan sends one notice to the caller of each open held role. Then end each open held role with `design_roles.py end <design>/<role>`, and end each old designer and reviewer row with `worker.py end <name>`. Briefs and replies stay readable.

**Step d — one change.**
1. Remove the held-role runtime (spec 13): `scripts/astra/design_roles.py`, `scripts/astra/astra_roles.py`, their tests and test support, the placement configuration, the old role guide and the Lasting roles instructions. Remove `DesignWorkerClaim`, `DurableDesignRole`, `--target durable-design-role`, `--design-role`, `design_claim` and `held_review`, with claim recovery, adoption, release actions, the census and the role queues. Keep ordinary worker roles, phase holds and review locks. Both jobs use the `worker` status line.
2. Remove `--resume` from `assign.sh`, `/astra_review`, the docs, the command files and the tests. Keep `ASTRA_REVIEW_HELP` as it is.
3. Map `designer` to `writes the design` on the units board (spec 14, `docs/plans/units-board-readable.md`).
4. Add one small test that fails unless `astra_review.run_review` holds `staff_open_lock` while `fresh_review` runs.
5. An account move restarts an open document job on the new account (`pane_moves.py`); it does not end the job.
6. Bound the transcript reads in `behavior_review.prepare_review_evidence`.
7. Give pending-pointer recovery an end when the caller row is gone (`document_job.py`).
8. Keep `document_job_idle_limit_minutes`. Add no config key. No tracked file, installed command or skill uses a removed entry.

**Spec 15.** The SDLC live guide is outside Git and has its own owner. After the merge, send the owner the replacement text for its held-role lines.

**Mac.** The Mac has no old row. It gets the change at its next update.

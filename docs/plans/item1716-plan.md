# Item 1716. Switch the model family for any staff role

Astra design, round 6. December 4, 2026. Ready for independent review.

One command changes a role's family, model, and effort. The Accounts page uses the same operation. A family switch opens a new native conversation with immediate access to the full prior transcript. **The destination resumes from verified work records as soon as ownership and history access are proved.** Reading the whole history is optional.

Moving half the unit workload could release **2.247 billion Claude cache-read tokens per day**. The build estimate is **eight phases, 51.9 worker-hours, and 78.2 elapsed hours with one unit running the phases in sequence**. The estimate includes queue time and repair rounds. Native pilot costs require two measured switches.

## Role and account selection

| Operation | Contract |
|---|---|
| First launch | Resolve the role, task, host, and optional staff ID from one configuration snapshot. A new member inherits its role settings. Register its staff ID after native identity proof. Reuse the same snapshot through registration and opening delivery. |
| Existing member | Resolve a member override first, then an exact task, then its role default. A producer uses the one saved producer profile. A member account pin only applies within its family and selection revision. |
| Model or effort change within a family | Update the eligible live session during a turn or while idle. Confirm the model and effort from its footer. Keep its native conversation. |
| Account move within a family | Preserve the native conversation. An admitted hand move interrupts immediately and restarts the last unfinished work. |
| Live family switch | Move an eligible busy or idle session immediately. The source host must protect user input through the stop. A draft, open menu, uncertain input, or unproved terminal keeps the source active. Report the member by name. |
| Pause, exit, or hold | Save the desired settings. Apply them at the next authorized start. A held worker between assignments receives no new turn. Its holder still controls the assignment. |

Extend `scripts/agents/member_launch.py:109,140,150,168,181` with a resolver that accepts a role before a staff ID exists. Keep the existing entry points as callers. A durable launch intent identifies the parent, job, host, role, and snapshot revision. A retry reuses that intent. An unexpected existing member or changed enrollment returns a conflict. Reject unsupported models or efforts before publication. Never create a provisional staff row to select a model. See `scripts/production/staff.py:2737,2778`.

Use `config/models.conf:10–77,79–116` for these six roles. Keep `producer_defaults.model` for all producers. Use `production.showrunner` and `production.director` for showrunners and units. Use `direct.impl`, `direct.test`, `direct.fix`, and `direct.review` for ordinary worker assignments. Select `design_roles.designer` and `design_roles.reviewer` independently for held roles. Keep explicit task assignments, catalog checks, effort defaults, aliases, and the Codex service tier. Store a named member override in `[member_assignments]` under its stable staff ID. Keep existing defaults when new rows are absent. A persistent producer exception requires Nate's decision under commit `ed95602e50`. Use family-compatible pool selection behind the same resolver. The estimate assumes Codex directors use the existing workers pool.

For example, `agents set-model units sol high` selects Codex for units. `agents set-model astra-reviewer opus high` selects Claude for held reviewers. An explicit `/astra_review` uses the exact profile specified by that command. Add `--member STAFF_ID` for eligible named members and `--dry-run` to show actual sources and destinations. The console, CLI, and next launch read the same registry. Direct publication selects the next launch. The live command also reconciles the selected members. A group result lists each member, destination, and outcome. Retry incomplete members under the original request. Each native adapter owns its arguments, home, instruction format, session proof, and tool policy.

Build native environments from the selected home. Remove inherited source identity variables before launch. Keep producer jobs and the original unit checkout. The launch gate verifies the actual account, native ID, process lifetime, and model footer. See `scripts/agents/member_launch.py:89–145,181–201` and `docs/as-built/agent-registry.md:383`.

### Publication and pins

1. Capture the expected value or absence of each affected configuration row in the preview.
2. Include the fallback, alias, catalog, member override, and account selection used in resolution.
3. Compare the expected row values or revisions under the registry writer lock before writing.
4. Reject a changed dependency and return a fresh preview. Merge unrelated edits.
5. Recheck the relevant rows during publication retries against the fetched base.
6. Record the published commit, relevant row digest, target profile, and account selection revision.
7. Have the destination host resolve those values from its effective launch configuration.
8. Recheck the destination receipt and member generation at admission before stopping the source.

The current writer rereads and replays rows under its lock. Local rows can take effect before publication finishes. A local save, deferred push, or stale destination leaves the move pending with its source active. Retry publication or host synchronization under the same request ID. A newer change supersedes a request only before admission. After admission, save the newer revision as pending for that member. Keep current local-only configuration behavior for ordinary callers. The cross-host move requires confirmed shared settings. Source references are `scripts/lib/models_registry.py:587–645,700–749` and `scripts/agents/set_model.py:493–516`.

Store pins as `member_pins[staff_id][family]` under the existing groups lock. Keep each pin's group, selection revision, and numbered account. Read an old flat pin by parsing its account family. Validate its saved group and revision. Migrate that pin on the next locked write. A move to the default Codex pool clears only the Codex pin. Leaving Claude preserves its pin. Returning to Claude uses that pin while its selection remains current. A changed Claude selection invalidates only the stale pin. Update local and remote readers before enabling writers. Test existing records, concurrent group changes, rollback, and the Claude → Codex → Claude round trip. `scripts/accounts/moves.py:56–70,101–165`

## Transfer, history, and reservations

Reuse the account move claim, worker switch receipt, and staff publication transaction. Give each operation one ID and each native owner one generation. Keep the staff ID, parent, checkout, open phases, dispatches, permissions, and approved work.

1. Verify capacity, role permissions, history access, and the destination revision.
2. Guard source input and verify the composer, terminal, and owner under that guard.
3. Journal the admitted operation, its frozen profile, original owner, work order, receipts, holds, notices, and phase mappings.
4. Fence the source generation and commit its guarded stop under the member claim.
5. Seal the source transcript and locate or start one destination under the admitted profile.
6. Verify its native owner, footer, permissions, history access, and restored phase mappings.
7. Publish the new generation with a conditional staff transaction.
8. Reconcile pending revisions and work receipts under the published generation.

**Concurrent requests.** Admission assigns the member claim to one operation before any stop. Keep its operation ID across process restarts. A later request may update the desired profile but cannot cancel or replace that claim. Under the claim, keep the latest pending revision and its request ID. Release filesystem locks during remote waits. Compare the admitted operation and generation on return.

After a stop, recover the first destination under its saved profile, even if the desired revision changes. Recheck live authority, capacity, and role access. If that destination cannot run, restore the original session under a new verified generation. Verify that each superseded process stopped or lost its authority before publishing the recovered owner. Uncertain reach keeps the claim and pending work. Watchdogs use the same claim. Complete the admitted operation by publishing exactly one verified owner. Then re-resolve the pending revision from that owner. Reuse the original dispatch and message IDs. Check build, push, and worker receipts before issuing work.

**Input at the stop boundary.** Patch the Herdr 0.9.5 attached client, wire protocol, and server. The client reads the terminal in `src/client/input.rs:38` and sends pane events through `src/client/shell.rs:70–90`. Add a guard acknowledgment with the client ID, terminal, generation, and last input sequence in `src/protocol/wire.rs:476,580`. Wait for all writable attachments to acknowledge prior input. Route new attachments through the same guard. A disconnect with unconfirmed input keeps the source active.

Serialize guarded stop and input at the server's pane writer. Cover raw input, keyboard events, paste, and API writes. Use `src/server/client_transport.rs:1043,1196`, `src/server/pane_input.rs:187–229`, and `src/app/api/panes.rs:1912,1959,2035` in the pinned source. Bind the stop to the terminal and process lifetime. Require proof that the composer reflects earlier input. See `docs/as-built/agent-registry.md:383–391`. The source tag is https://github.com/herdrdev/herdr/tree/v0.9.5

If any enabled remote input can bypass the guard, defer the move. If input wins, cancel the stop and preserve the draft on the verified source. If the stop wins, retain later typing privately through reconnects. Return it to the user as an unsent draft. Never replay Enter or paste automatically. The Python adapter calls one guarded stop. A missing capability or unknown client leaves that member running.

**Phase 4 package delivery.** Add `herdr-switch-input.patch` beside the mouse patch in `/etc/nixos/modules/common/pkgs/herdr.nix:24–35`. Both hosts consume that package through `modules/linux/herdr.nix:14` and `modules/darwin/herdr.nix:11` under `/etc/nixos`. Evaluate both targets. Use `rebuild-ready` to identify the revision on each host. Schedule an upgrade window for each host with Nate. Obtain his approval before stopping, restarting, or upgrading either shared server. Use the target’s `rebuild` workflow and the approved upgrade procedure in each authorized window. Until then, the existing server continues to serve its sessions. A package installation alone does not upgrade the running server. See `/etc/nixos/README.md:56–90` and `/etc/nixos/modules/common/herdr-skill-local.md:6–9`.

On each upgraded host, create one disposable tab in the existing `agents` session. Attach with `herdr session attach agents` and select that tab. Verify the server and writable clients negotiated the guard. Type a marked character through the attached terminal immediately before stop commitment. Verify the source retains the draft. In a second trial, type immediately after commitment. Verify the retained draft, one owner, and zero submissions. Repeat with paste, Enter, and a second attachment. An old attachment must prevent admission. Close only the test tab. All live probes use the shared server. See `docs/as-built/herdr-adoption.md:12,442–445,480`.

**History access.** The framework maintains a seekable index as the original history grows. Before the fence it can index an unindexed prefix while the source runs. After stop it indexes only the final extent. Bind the manifest to source host, native family, ID, extents, digests, and predecessor manifests. Cover every original record, including tool bodies, long lines, compaction, attachments or references, and unknown record types. Record missing or torn extents explicitly. Required missing history prevents a successful switch. Preserve the existing short `catch_up.py` and ordinary worker dispatch behavior.

The takeover packet contains the current role contract, verified work and receipt IDs, a readable manifest, and locations of relevant passages. Check first, middle, and last page access on the destination before work starts. The role can read any passage, or the entire history, in order. This proof does not require full model ingestion. Include index preparation and source sealing in the end-to-end timer. A cold index must meet the same long-history test.

The framework fetches source pages over the existing host transport. Expose an immutable, read-only file view on the destination, with stable page paths and a manifest. Split long records into readable lines or pages within native tool limits. Leave the original bytes available by offset. A local source can use its original file. For a remote reviewer, the framework stages immutable pages in a private destination directory before admission. It can stage an active prefix while the source runs. It seals the final pages before publication. Reuse verified pages by digest within the same access scope. Every page exists before the reviewer starts. A restricted Claude reviewer uses only `Read`, `Grep`, and `Glob`. It needs no shell, external tool, network permission, or writable notes. The framework persists verified offsets and read receipts outside the reviewer's files. Record fetched pages separately from pages the reviewer actually requested. Test the oldest, middle, and final records through native `Read` after compaction and restart. `scripts/herdr/worker_panes.py:56–60,1544–1560`

**Retention.** Keep every predecessor extent while any unretired member, held design, or recoverable switch references that lineage. Holds, moves, adoption, and a successful takeover preserve those references. Store the reference before source identity replacement. Transfer or retire it under the same owner transaction. Release the final reference only after retirement and closure of dependent transfers or holds. Then apply the existing age rules. A shared predecessor survives until its last reference ends. Recheck the reference under the cleanup lock before deletion. A compressed file remains eligible for lossless reading. Explicit user deletion follows its existing authority. Record the resulting history gap. Test a reverse switch on day 61 and final cleanup after retirement. `scripts/usage/transcript_retention.py:92–129,160`, `scripts/lib/transcripts.py:70–92`, `config/transcript_retention.conf:3–7`

**Berth.** Enumerate recorder-open and held phases before the source stops. For each phase, save its instance ID, repository, checkout, original Berth session key, reservation ID, coordination run ID, baseline, and lifecycle. Include bare-session fallback mappings and pending checkpoint releases. Verify all pairs against the Berth map. Distinguish an unenrolled phase from a missing mapping.

Keep the original Berth key as the stable key for each existing reservation. After native identity proof, bind the destination generation to those saved keys under the member claim. Route phase edits, sibling checks, repair, checkpoint, and release through the same lookup. Pass the correct key through `CARGO_BERTH_SESSION_ID`. Keep the original native ID out of the destination's agent identity variables. New phases derive a distinct key once. Never reacquire a reservation or add a second phase suffix during recovery. If any mapping conflicts, keep all work fenced. Retry without releasing either reservation.

Test two active phases with different reservations. Switch the director and edit one file in each phase. Checkpoint both, merge and release them in reverse order, then retry release. Verify each original reservation and run ID and exactly one release per reservation. Repeat with one pending release and a crash after restoring the first mapping. `scripts/direct/phase_reservation.py:253–299,322–328,352–365,409–421,675–703,985–1019,1237` and `scripts/production/merge_checkpoint.py:754,2144`

**Held roles.** Keep the document binding, output paths, reviewer access, holder, adoption fence, prompt, reply, and pending message IDs. A transfer uses the current holder, including after adoption. Queue a peer message without waking the member. Clear its ID only after the authorized destination turn proves acceptance. `scripts/astra/design_roles.py:869–891,917,1172,1304–1346`

**Explicit Astra review.** The command requires Codex, literal model ID `gpt-6-astra`, and reasoning effort `xhigh`. Its standalone launcher already passes `MODEL` and `REASONING`. Pass the same values through held resume and assignment. Under the holder's claim, verify all three observed values on the sole reviewer's current generation immediately before dispatch. The catalog maps the alias `astra` to `gpt-6.2-astra`. That model fails this command's check.

If evidence differs or is unavailable, report the required and observed profile before creating a worker, submitting a prompt, or consuming pending IDs. The holder can change the same reviewer to the exact profile and retry. A generic review follows its configured profile. See `commands/astra_review.md:7,25–33`, `scripts/astra/astra_review.py:38–39,130–135,189`, `scripts/astra/design_roles.py:935–940`, and `config/models.conf:86,94,98`.

**Backup and return to service.** The existing backup selects AWS history. Its restore command requires an empty directory outside the source. Add a separate switch profile with its own export root, archive name, and peer destination. Keep the AWS selection and restore checks. See `config/state_backup.conf:3–16` and `scripts/backup/state_backup.py:162–175,206,384–414`.

1. Export one consistent revision under the claim, including the operation, pending request, staff generations, and owner proofs.
2. Include the work order, frozen profiles, recorder pass, delivery record, prompt digests, receipts, messages, holder binding, and phase mappings.
3. Include predecessor manifests, retention references, and digests for the required history extents.
4. Persist the local journal before stopping the source. Copy revisions and receipts to the peer in order.
5. Restore and validate the archive in a private scratch directory outside the source tree.
6. Acquire the live member claim and fence dispatch, watchers, and stale generations on both hosts.
7. Compare the staged records with current staff, native processes, recorder receipts, and the latest peer revision.
8. Import through the service transaction, preserving newer records. Publish one verified owner before enabling dispatch.

Mark a peer revision recoverable after verifying its files and all required history extents on surviving hosts. Report the latest recoverable revision and replication lag. Keep the member fenced if process ownership or dispatch acceptance remains uncertain. The backup excludes account homes, credentials, and private drafts.

**Restored Herdr assignments.** For both Claude and Codex, ordinary `assign.sh` calls `execute_herdr`, then `worker.py assign`. The recorder pass identifies the work. Its completion ID identifies the delivery stage. The hash in `worker_panes.py:2374` identifies a native family switch. The older `claude_worker.py:367` prompt hash applies only to its legacy launcher. Preserve that launcher’s saved key for legacy records. See `scripts/direct/assign.sh:5`, `scripts/direct/assign.py:806–809,832–834,1290`, and `scripts/herdr/worker_panes.py:2374–2377`.

1. Export the run, phase instance, staff ID, slot, recorder pass `instance_id`, stage, and `delivery.completion_id`.
2. Save the original launcher arguments, immutable prompts and their digests, exact delivery line, artifact paths, and confirmed delivery IDs.
3. Resolve the saved pass under the member claim and recorder lock, including retained passes.
4. Verify its owner, phase, stage, prompt digest, and authorized destination paths before changing its binding.
5. Reconcile existing receipts against the original delivery line and saved IDs. Preserve that line as evidence after relocation.
6. Rebind the recorder’s `prompt_file` and corresponding launcher path arguments in one transaction. Map any separate stage-two prompt independently.
7. Regenerate the pending `delivery.line` with the relocated prompt, any final diff path, and the original completion marker.
8. Remap relocated reply, early-ready, status, and completion-action paths in the same transaction. Preserve stage instructions and transcript references.
9. Pass the saved pass UUID and stage completion ID through `assign.sh` to `worker.py assign` under the restore claim.
10. Match that pass before pane startup. Require `MatchedDispatch` or its matching stage-two form on recovery.

Use the saved UUID in place of the new UUID at `scripts/direct/assign.py:832–834`. Use the worker’s existing `--dispatch-id` for the saved completion ID. A failed match leaves the dispatch pending without allocating a new pass. A confirmed stage produces zero new sends. A proven unsent stage reads the restored file and sends once. Uncertain delivery keeps its fence. Stage two retains its `<instance>-2` ID. Ordinary dispatch keeps its existing matching rules. See `scripts/direct/pass_record.py:1000–1046,1274–1296`, `scripts/direct/progress_history.py:2091–2117,2185–2204`, and `scripts/production/worker.py:1861–1864,1909–1924,1941–1954,4242–4249`.

**Two-stage reviews.** The hook derives `final_diff_<pass>.diff` from the recorded `.ready` path. It names the diff separately from the unchanged prompt in the stage-two delivery line. After the ready sentinel appears, archive the exact final diff bytes and their SHA-256 digest. Bind both artifacts to the run, phase instance, reviewer pass, and `<instance>-2` completion ID. Preserve the stage-one reply and the observed ready state. A snapshot taken before readiness remains pending. See `docs/direct/early_review.md:28,42–53` and `scripts/herdr/turn_end.py:1849–1862`.

On restore, stage the archived diff at its authorized destination and verify its bytes against the saved digest. Publish the relocated sentinel only after verification. Use the relocated diff and prompt paths in the pending stage-two line. Preserve the original prompt bytes. The reviewer must have read access to the relocated diff. A missing or changed diff keeps stage two pending with zero sends. The hook still requires both the stage-one reply and the ready sentinel.

## Change map

Each row gives the owning phase, source lines, and a regression test. Paths are relative to `~/.claude` at `6099578c786a0630ff01119f1cc272af2510f2f3`. Installed files use their local line numbers. Directory prefixes in a cell apply to every filename in that cell.

| Phase | Behavior and source | Test through the normal entry |
|---:|---|---|
| 1 | CLI and registry. `commands/set_model.md:6–11`, `commands/default_models.md:19–50`, `scripts/agents/{set_model.py:76,358,493, models_config.sh:287,844, default_models.sh:190, shutdown.py:1065}`, `scripts/lib/{models_registry.py:199,264,709, registry_rows.py:68,132}`. | Compare old defaults and mixed selections for every role. Reject invalid effort, stale preview, failed publication, and stale Mac configuration before stopping a source. |
| 1 | New versus existing staff and account pins. `scripts/agents/{member_launch.py:89,109,140, member_account.py:24,31}`, `scripts/production/staff.py:2737,2778`, `scripts/accounts/{role_map.py:30,72, moves.py:101,132}`. | First launch without an ID, retry with its intent, then apply a member override. Return to an old Claude pin through the default Codex pool. |
| 2 | Unit, child showrunner, producer, clone, and restore launch. `scripts/production/{add_unit.py:522,785,883,903,1048, add_showrunner.py:189,229,237, session_labels.py:30}`, `scripts/agents/{producer_lifecycle.py:105, producer_transfer.py:21,73, pane_record.py:259,307}`, `commands/agents.md:44–79,166–178`. | Launch both families with only the selected home, correct startup command, verified native ID, and original job instructions. Include standby, style, merge, and child units. |
| 2 | Showrunner registration and discovery. `scripts/production/{update_registration.py:906,929, showrunners.py:134,236,298,307,425, broadcast.py:334,355}`. `commands/showrunner/produce.md:502` and `~/.codex/skills/generated-from-claude/showrunner-produce/SKILL.md:515` repeat the Claude variable requirement. | Register a Codex showrunner without `CLAUDE_CODE_SESSION_ID`. Resolve legacy timer targets as staff IDs. Derive live reach from the current owner. Discover it on both hosts and deliver one scheduled notice and one broadcast. |
| 2 | Parent and worker reach. `scripts/production/{staff.py:2007–2030, session_staff.py:139, live_units.py:36,154, session_pane.py:78, worker_admission.py:132}`, `scripts/message/{roster.py:1548–1592, send.py:3754,5513}`, `scripts/herdr/turn_end.py:435,502,698`. | A newly started Codex director dispatches one ordinary worker. Its first result reaches that director exactly once. Keep direct native addresses scoped to their original sessions. |
| 2 | Watchdog and stall recovery. `scripts/accounts/unit_watchdog.py:329,453` and `scripts/production/stall_watch.py:1420,1469`. | Recognize a live Codex owner, downtime, an active fence, and unknown reach. Start no duplicate director on missing evidence. |
| 3 | Role instructions and generated skills. `CLAUDE.md:1,12,34`, `codex/AGENTS-messaging.md:1`, `scripts/message/install_codex_agents.py:97`, `scripts/claude_to_codex/sync.py:126,132,242`. `commands/{producer/produce.md:15,215, unit/direct.md:112,632, unit/worker.md:66, astra_review.md:7,33}`. | Enumerate all command sources and generated `SKILL.md` files. Verify arguments, required imports, native tools, and the selected role's opening. Preserve producer jobs, style ownership, and explicit Astra assignments. |
| 3 | Native hooks, compact reload, pause, hold, and access. `settings.json:111,332,403,415,448,482,509`. Under `scripts/hooks/` use `hook_dispatch.py:133–155`, `codex_hooks.py:118–145`, `session-start-direct-resume.py:49–66`, `session-start-pane-record.py:34`, `session-start-review-hold.py:19`, `showrunner-compaction.py:35`, and `stop-direct-continue.py:59`. | Replay native start, compact, prompt, and stop events. Prove full command reload, pane evidence, keep-workers pause, and hold release. Exercise allowed and denied operations for shell and edit tools on both hosts. |
| 3 | Runtime policy. `~/.codex/{AGENTS.md:60, config.toml:3,491, hooks.json:3,71,138,150, rules/default.rules:1}`, `hooks/herdr-agent-state.sh:3–5`, `scripts/herdr/worker_panes.py:56–60,1456,1752,1942`. | Verify hook trust per account. Prove reviewer read-only access and bound designer writes. Cover Git, checkpoint, build, push, scratch, and review guards without widening permissions. |
| 4 | Switch, transcript reader, retention, and completion evidence. `scripts/agents/{catch_up.py:62,149,170,213, stop_resume.py:164,2264, restart.py:1368}`, `scripts/production/{worker_admission.py:215,290,331,432,481, worker.py:1918}`, `scripts/herdr/{herdr.py:3307,3690, turn_end.py:698,1456}`. | Interrupt each journal step in both directions with an ordinary worker. Test input at stop, torn history, archived files, stale processes, an unreachable host, and a day-61 reversal. |
| 4 | Native input and deployment. Herdr v0.9.5 `src/client/input.rs:38`, `src/protocol/wire.rs:580`, `src/server/pane_input.rs:211`, Python adapter `scripts/herdr/herdr.py:3307,3690`, and both Nix targets in the package delivery section. | After Nate approves each server upgrade, run both stop-order tests in a disposable tab of `agents` on that host. Verify old clients leave the source intact. Apply the same approval rule to any server rollback. |
| 5 | Berth, restart, and hierarchy. `scripts/direct/{prepare_session.sh:19–33, phase_reservation.py:285,409,985,1237}`, `scripts/production/{merge_checkpoint.py:754,2144, unit_move.py:280, promote_showrunner.py:163, demote_showrunner.py:116, unit_effort.py:196}`, `scripts/agents/{shutdown.py:632, reboot.py:301}`. | Test the two-phase reservation case above. Promote, demote, rename, transfer, pause, reboot, and restore a switched director without changing its parent or detached work. |
| 5 | Held reviewer identity, access, and command profile. `scripts/astra/{design_roles.py:880,935–940,1041,1172,1304,1324, astra_roles.py:135,200, astra_review.py:38–39,135,189,242}`, `config/design_roles.conf:4,9`. | Test Claude, Codex `gpt-6.2-astra:xhigh`, and Codex `gpt-6-astra:high` separately. Each refusal leaves zero new turns and one reviewer. After an authorized change, verify one read-only turn on `gpt-6-astra:xhigh` under the same binding. Test missing effort evidence and a generation change before dispatch. |
| 6 | Account placement, automatic moves, credits, and stopping. `scripts/accounts/{accounts.py:3081,3165,3209,3244,4006, next_moves.py:262,290, unit_watchdog.py:453}`, `scripts/production/{codex_hard_stop.py:640,812, worker_capacity.py:215,647}`, `docs/as-built/accounts.md:610–622,645–684,1092`. | Compare preview and actual members in mixed pools. Test credits off, zero weekly allowance, quota refusals, no room, a hand move, stop-move, and a host loss racing a family switch. |
| 7 | Accounts role counts, Models, Tokens, Moves, Faults, and quota badges. `scripts/accounts/accounts.py:6502,8057`, `scripts/review_links/{accounts_page.py:374,909,1084,1262,1403,1468,1546,1856,1907, console.py:444,474}`, `scripts/lib/session_footer.py:27,36`. | Show desired and observed profiles separately. Check live footer, busy and idle states, absent members, stale peers, pins, mixed accounts, and stale form submissions. Count each held member once. |
| 7 | Studio, List, Org Chart, Review, questions, changes, and For you. Under `scripts/review_links/` use `studio_page.py:78`, `list_page.py:454,4602`, `org_chart.py:84,150`, `review_page.py:133`, `change_page.py:908,913`, `investigations_page.py:68`, `for_you.py:563–595`, and `serve.py:1908,3378`. | Preserve displayed owners by staff ID. Send a question to a switched Codex owner. Check the List redirect, reply, retry, recipient, and deciding user. |
| 7 | Change-page staff actions and Mac New item filings. `scripts/review_links/change_page.py:2556–2568` builds a Claude address at line 2562. `scripts/review_links/new_item.py:855–861,875–880` clears the Codex thread ID. | Send a keyed staff action to a switched Codex member and retry. Verify one delivery at its current address. File from a Codex member on the Mac through normal SSH forwarding. Resolve the family-qualified caller and generation on natedev. Verify one item, the original author, the correct assignee, and the return route. Reject stale caller proof. |
| 7 | Branches, Rebuilds, Alerts, Mockups, Placement disk, Settings, and common owner controls. Under `scripts/review_links/` use `branch_page.py:137`, `change_browser.py:203`, `alerts_page.py:226`, `images.py:356,457`, `placement_disk.py:26`, `settings_page.py:385`, `page_frame.py:67,98`, `review_submissions.py:1646,1856`, and `serve.py:184,2055,2070`. | Follow every configured and server-only route. Check desktop and mobile, deep links, unavailable pages, the New item recipient, and a card left open during transfer. |
| 7 | AWS, AWS Machines, Builds, Disks, usage, and status. `config/console.conf:24–57`, `scripts/aws_target/{aws_page.py:814, machines_page.py:15}`, `scripts/build_queue/memory_feed.py:88,363`, `scripts/disks/disks_page.py:101`, `scripts/usage/{rollouts.py:134–149, usage_report.py:40,128}`, `scripts/statusline/adhoc_items.py:52`. | Keep the same build owner and page owner. Attribute historical usage to the role at event time. Deduplicate shared files. Keep local counts distinct from peer counts. |
| 4, 5 | Backup and Herdr dispatch recovery. `config/state_backup.conf:3–9`, `scripts/backup/state_backup.py:384–432`, `scripts/direct/{assign.py:832–834,1290, pass_record.py:1017–1039}`, `scripts/production/worker.py:1909–1924,1941`, `scripts/astra/design_roles.py:312,361`. | Archive a recorded, unsent stage. Remove its original prompt in the fixture. Restore identical bytes to a different path and timestamp. Run the normal `assign.sh` entry against a Herdr worker. Verify the pane reads the restored path with the original pass UUID and completion ID. Repeat import and retry with the watchdog active. Count one pass, one send, and one acceptance. A restored accepted stage sends nothing. Changed bytes or an uncertain owner block delivery. |
| 4 | Stage-two final diff. `docs/direct/early_review.md:28,42–53`, `scripts/herdr/turn_end.py:1852–1862`, `scripts/herdr/test_turn_end.py:1781,4036`. | Use different partial and final diffs with a unique changed line. Archive a pending stage two. Remove the entire original phase directory from the fixture. Restore elsewhere and run `assign.sh` with the normal hook. Have the reviewer read the file named in the delivered line under its read-only permissions. Compare the bytes and SHA-256 with the original final diff and check the unique line. After a repeated import, require one stage-two send with the original pass and completion IDs. Repeat with a missing or modified archived diff and require zero sends. |

Existing suites supply the regression fixtures. For configuration, extend `scripts/lib/test_models_registry.py:227` and `scripts/agents/test_set_model.py:301`. For launch, extend `scripts/production/test_add_showrunner.py:54` and `scripts/accounts/test_unit_watchdog.py:61`. For hooks, use `scripts/hooks/test_codex_hooks.py:289`. For held work and reservations, use `scripts/astra/test_design_roles.py:71` and `scripts/direct/test_phase_reservation.py:166`. Extend the held-review command test at `scripts/astra/test_astra_review.py:128,165`. Extend `scripts/backup/test_state_backup.py:436` through `assign.sh`, the recorder, and Herdr pane delivery. Console suites include `scripts/review_links/test_accounts_page.py:143` and `scripts/review_links/test_new_item.py:532`.

The source scan covered 2,960 files, including commands, installed skills, hook registrations, configuration, scripts, and tests. It found 1,493 files with candidate matches. The table groups changes by behavior. Check the full maintained trees at phase 1 and again before release. Follow callers of the role resolver, address formatter, hook dispatcher, and transcript reader. Search literal `session:` addresses, environment variables, and native tool names. Enumerate dynamic pages from `config/console.conf:13–116` and `scripts/review_links/console.py:95,457–470`. A marker-free page or hook can still depend on family behavior.

## Delivery order and milestones

The table uses measured analogues from the next section. Hours are rounded. “Worker” sums recorded pass durations. “Elapsed” measures one unit's phase wall time, including waits. The two measures overlap.

| Phase | Depends on | Delivered result and gate | Cost basis | Worker h | Elapsed h |
|---|---|---|---|---:|---:|
| 1. Configuration | — | One role resolver, compare-before-write publication, first-launch snapshot, and family-specific pin migration. Prove conflicts and old configurations. | G + F | 2.27 | 3.08 |
| 2. Launch and routing | 1 | Both owner types, top-level and child registration, addresses, notices, results, and watchdog recognition. Prove startup and one worker result in fixtures. | R + T | 7.48 | 7.57 |
| 3. Rules and hooks | 1, 2 for integration | Port five event groups covering startup, compaction, pause, tool access, and completion. Run the standby proof with disposable accounts. | 5H + T | 3.90 | 4.79 |
| 4. History and transfer | 1–3 | Schedule both approved server upgrades. Verify guarded input in each shared `agents` session. Restore a relocated dispatch and its stage-two final diff through `assign.sh`. Test a newer revision after source shutdown, service restart, destination failure, and original-owner restoration. Verify one owner before the queued request runs. | 3D + G + H | 5.45 | 6.14 |
| 5. Preserve role work | 4 | Transfer reservations, held roles, parent operations, and open work. Run the six-role functional matrix after these paths exist. | B + T + F | 9.80 | 10.35 |
| 6. Account lifecycle | 4, 5 for integration | Reconcile all eligible members before existing quota stops. Verify immediate hand moves, rollback, exhausted directors, and Mac recovery. | L + G | 10.60 | 33.81 |
| 7. Console and reporting | 1, 2, 6 | Route console actions through the move operation. Pass the route, permission, count, and attribution tests in the change map. | M + V | 10.48 | 9.89 |
| 8. Pilot and release | 1–7 | Calibrate one native switch each way. Price the remaining trials. Run paired trials and two 24-hour observation windows. Verify rollback before expansion. | 2T for harness and checks | 1.94 | 2.59 |
| **Total before native pilot and observation** | | **197 completed passes plus one interrupted pass** | | **51.91** | **78.21** |

The first standby proof follows phase 3. It includes showrunner registration, worker assignment, result delivery, and hook parity. Its cumulative estimate is **73 passes, 13.65 worker-hours, and 15.44 elapsed hours**. It uses no fleet account moves. A rollback restores the prior selections and reverses admitted operations through their journals. Retain both readers and both adapters until every affected member returns.

## Build cost from completed phases

The estimate uses ten completed phases with similar code and tests. Each letter refers to one measured phase. The delivery table shows where each one applies.

| Basis | Completed work | Run and lines | Codex passes | Worker seconds | Elapsed seconds | Codex input M | Claude director input M |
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

Run ledgers are under `~/.local/state/plan-delegate/runs/`.

| Run | Ledger |
|---|---|
| A | `21e184f7-e493-4580-b218-17ae74e731ef.jsonl` |
| N | `60a40851-7760-4e6c-93c7-e35feb2691e4.jsonl` |
| J | `cb0d1a76-2229-4106-b2a6-82f417bd7a47.jsonl` |
| K | `21ce2f3b-3c43-425b-96e4-b0c7fde57bd4.jsonl` |

The ledger records pass outcomes and phase start and finish times. Run N, line 2423, records a 24,077-second interrupted fix. Its 6.69 worker-hours count in phase 7 and the build total. Worker seconds sum pass durations. Concurrent passes can exceed the phase's elapsed time. The lock phase includes a long wait. No record measures human labor. Sources are `scripts/direct/progress_history.py:7285–7286,7645` and the ledger ranges above.

I matched natedev worker threads to top-level turns during all recorded pass intervals in `~/.local/state/usage-model/usage.db`. Each thread's overlapping intervals count once for tokens. Codex input includes cache reads and other input. Director input includes cache reads, cache writes, and other input for its Claude session during the phase. That session can also contain unrelated director work. See `scripts/usage/rollouts.py:134–149`.

The earlier eight-phase estimate used **190 completed passes plus one interrupted pass**, 782.906M Codex worker input, and 540.767M Claude director input. Phase 4 now includes the earlier H + D allowance. H covers the native input path, package delivery, and attached-client checks. D covers persisted assignment identity and restore tests. These analogues add seven passes, 1.65 worker-hours, and 1.81 elapsed hours. Record actual package build and activation time on each host.

The revised forecast is **834.810M Codex worker input** (809.903M cached and 24.907M other) and **2.325M output**. If Claude directors coordinate the build, add **567.405M input and 1.656M output**. Reprice director work when its family changes. This design and its reviews use Astra on Codex. They require zero Claude design tokens.

The weights count five hook groups in phase 3 and separate retry paths in phases 1, 4, and 6. Repeating phase 6 adds 10.60 worker-hours, 33.81 elapsed hours, 129.83M worker input, and 76.23M director input. Substituting the 2.11-hour retry phase for the 31.70-hour lock phase reduces sequential elapsed time to 48.63 hours. These scenarios show sensitivity to waiting and rework.

### Measured replay and pilot budget

I replayed fixed byte ranges from two real transcripts on natedev. Each replay decoded 64 KiB pages, framed them as destination tool results, and recovered the original bytes. The recovered SHA-256 matched the source in each direction. The table shows its first 16 hex digits. Both measurements used a warm local file.

| Direction | Source bytes | Pages | Framed bytes | SHA-256 prefix | Wall seconds | CPU seconds |
|---|---:|---:|---:|---|---:|---:|
| Claude → Codex | 93,472,092 | 1,427 | 98,995,413 | `25352ac14a0da7f3` | 0.4758 | 0.4537 |
| Codex → Claude | 1,003,820 | 16 | 1,059,318 | `c8822e43f52c0ec9` | 0.0053 | 0.0049 |

The measured byte ranges start at byte zero in these files.

1. `~/.claude/projects/-home-natepiano-worktrees-claude-chana-worktree/c1608874-f0b6-4c9e-a8bd-db6a365c7b81.jsonl:1`
2. `~/.codex/sessions/2026/12/04/rollout-2026-12-04T00-06-07-01a23f72-0843-70b2-a5f6-f17b485c604b.jsonl:1`

The offline replay measures transport framing only. Remote transfer, native client startup, model input, and time to first safe work require live measurements. A 16 KiB takeover packet at four bytes per token illustrates about 4,096 input tokens before instructions and retrieved pages. Native token counters take precedence.

1. Measure one authorized native family switch and one matched account move in each direction before setting the pilot budget.
2. Record destination family, host, history size, cache state, transferred bytes, requested pages, token categories, and time to first safe work.
3. Price remaining pairs by family and matching workload using measured switch plus control costs times remaining pair counts.
4. Add measured cold, remote, and long-history trials as those classes enter the pilot.
5. Report observed trials separately from forecasts and ordinary fleet work.

### Pilot acceptance

Start the timer at the operator's request. Include publication, host confirmation, indexing, input protection, journal writes, source shutdown, destination startup, and ownership verification. Stop at the first verified action on the assigned work. Use the same action receipt for the control. Examples include a worker result accepted by its director or an edit accepted under the original phase reservation. Record time to a ready pane separately.

| Gate | Required evidence |
|---|---|
| Coverage | At least 20 paired trials per direction. Match role, assigned work, host, history length, and starting state. Cover both hosts, local and remote history, warm and cold indexes, and idle and busy sessions. |
| Normal speed | One operator action. Both median and nearest-rank p95 times to first safe work must equal or beat the respective matched account controls in each direction. Report counts and ranges for each host and size. |
| Long histories | Every long trial must reach first safe work within its own matched control time. Include the p90 and largest measured histories in each direction, on each host, with warm and cold indexes. Include remote cases. For 20 trials the p95 is result 19. The maximum has its own gate. |
| Correctness | Verify all six roles in both directions, same-family moves, old and new owners, receipt counts, and full history access. A missing, failed, or unproved trial fails its gate. Report every attempt. |
| Rollout | Run two 24-hour windows after the functional pilot. Compare accepted work, retries, quota use, and resource costs. Keep the rollout limited until every gate passes. |

The 37 main Claude transcripts in `~/.claude/projects/*worktrees-claude*` modified since December 3 at 09:20 EST had a median of 89.14 MiB, a p90 of 238.69 MiB, and a maximum of 1,626.66 MiB. Use equivalent content sizes for both families. The existing account sample had 33 successes, with a 31.9-second median and 116.1-second p95. Its timer ends at the move result. Collect new controls with the actual work receipt. The historical sample covers 15 producer and 18 showrunner moves.

Account records are under `~/.local/state/accounts/move-progress/`, each at line 1. Their IDs are `17f544a30e275def94eed7d37f05772e`, `1c19fbc157345a56b7f1563c7dbe11ef`, `4fdb9846a1e647139e29eaf3e10c9ff9`, `47ab32ea207a4f5f897c43a42258cb2e`, `9865fa07111b545f88f7280847b019fa`, and `abc2edb517214c878f1d6b5b40451888`. Each filename ends in `.json`.

### Build resources

| Resource | Estimate and assumptions |
|---|---|
| Disk | Three checkouts × 84.24 MiB tracked files = 252.72 MiB. Eight trace allocations × 64 MiB = 512 MiB. One isolated maximum fixture and one remote replica add 2 × 1,626.66 MiB. Allow 2 GiB for native logs until the first measured pair. This totals about 5.9 GiB before Nix builds. For package builds, allow another 16 GiB on natedev and 16 GiB on the Mac. Per host, assume 4 GiB of missing store inputs, 10 GiB of temporary build files, and 2 GiB of new outputs. |
| CPU | 36 focused batches × 313.5 CPU-seconds = 3.14 core-hours. Eight gates × 16 busy cores × 10 minutes = 21.33 core-hours. Clients add (51.91 + 78.21) hours × 0.04 busy cores = 5.20 core-hours. Two assumed package builds × 4 busy cores × 15 minutes add 2.00 core-hours. Total is about 31.67 core-hours. See `docs/as-built/verify-test-cost.md:29–45`. |
| Memory | Four Codex clients × 148.1 MiB plus one Claude client × 478.6 MiB ≈ 1.05 GiB. Eight test processes × 128 MiB add 1 GiB. Allow 2.05 GiB for focused work. A 16-process gate at 128–512 MiB each adds 2–8 GiB to client use. For one four-job Herdr package build, allow an additional 10 GiB peak RAM on natedev and 10 GiB on the Mac. |
| AWS | Local execution adds $0. Eight cloud gates × 10 minutes ÷ 60 × $0.483 per box-hour = $0.64 compute. Thirty minutes each costs $1.93. The existing $76.21 monthly inventory floor has zero delta. Measure storage and traffic separately. See `config/aws_target.conf:29,33` and `scripts/aws_target/run_cost.py:236`. |
| Time | One unit needs an estimated 78.21 elapsed hours, plus native pilot trials and 48 hours of observation. Worker time overlaps the 78.21 hours. Add any wait for Nate’s server upgrade windows and host activation outside the phase windows. |

Memory values use natedev p90 process RSS for 18 Codex processes and 54 Claude processes from `/proc/<pid>/status`. Measure peak PSS or cgroup memory during the pilot. RSS can count a shared page twice.

The package allowances assume cached toolchains and four concurrent jobs per host. For RAM, two release compiler processes at 3.1 GiB plus two at 0.67 GiB and 2 GiB for helpers total 9.54 GiB. The compiler figures come from a different natedev workload in `/etc/nixos/modules/linux/jobserver.nix:116–123`. The package builds Rust and Zig inputs under `/etc/nixos/modules/common/pkgs/herdr.nix:19–45`. On each host’s first build, measure peak temporary and new store bytes on each affected volume. Sample peak memory for the build process tree on that host. Replace that host’s allowances with its measured peaks.

## Daily effects

The 24-hour baseline ends December 4 at 09:20 EST. Claude had 6,912,884,611 cache reads, 100,405,242 cache writes, 145,434 other input, and 21,842,767 output. Codex had 7.095B local input, including 6.883B cached, and 18.6M output across 279 threads. The estimated role shares use project folders. Sources are `~/rust/hanadocs/dwight/token-split-2026-12-04.txt:1–66` and `~/rust/hanadocs/dwight/open-for-nate.md:5456–5457`.

Released Claude cache reads equal 6.912884611B × role share × migrated workload fraction. The last column assumes one extra Codex input token per released Claude cache read. The data gives no provider quota conversion.

| Work moved | Claude reads released/day | Claude reads remaining/day | Codex input/day at 1:1 |
|---|---:|---:|---:|
| None | 0 | 6.913B | 7.095B |
| Quarter of unit work | 65% × 25% × baseline = 1.123B | 5.790B | 8.218B |
| Half of unit work | 65% × 50% × baseline = 2.247B | 4.666B | 9.342B |
| All unit work | 65% × baseline = 4.493B | 2.420B | 11.588B |
| All showrunner work alone | 21% × baseline = 1.452B | 5.461B | 8.547B |
| All producer work alone | 14% × baseline = 0.968B | 5.945B | 8.063B |

For half the unit workload, Codex input ranges from **8.780B to 10.465B/day** at conversion factors of 0.75 to 1.5. Add measured transfer turns by destination family. The source gives no separate workload shares for workers, reviewers, or designers.

| Resource | Daily effect under stated conditions |
|---|---|
| Disk | Ten switches × 16 KiB metadata = 160 KiB/day per copy, or 320 KiB with one peer backup. Ten distinct 89.14 MiB sources could add 891.4 MiB of remote replicas. Deduplicate shared extents. Retention defers another 891.4 MiB of cleanup per such daily cohort once its files would otherwise expire. Local reading reuses the source. Recovery needs at least one accessible copy on a surviving host. Measure native log growth. |
| CPU | Ten measured 89.14 MiB warm transport passes × 0.4537 CPU-seconds ≈ 4.54 CPU-seconds/day. Add indexing, remote transport, client work, and retries. Actual CPU savings require paired measurements. |
| Memory | Sample medians were 280.7 MiB for Claude and 61.6 MiB for Codex. Ten concurrent replacements could release 10 × 219.1 MiB = 2.14 GiB, or 51.4 GiB-hours over 24 hours. Different roles and hosts can reverse this estimate. |
| AWS | Equal builder use gives $0 saving per day. Each billed builder-hour avoided or added changes the estimate by $0.483 at the repository fallback rate. |
| Time | Net minutes reclaimed equal avoided quota-blocked minutes minus added switch and repair minutes on the critical path. Ten switches with five extra seconds each cost 50 aggregate seconds. The baseline gives no blocked-time duration. |

Measure both hosts over equal accepted work. Record actual quota, credits, input categories, output, repairs, physical disk growth, CPU, peak memory, and AWS charges. Apply `scripts/usage/weights.py:74–83` only when the selected model has a coefficient.

## Risks and operator decisions

Keep the producer → showrunner → unit director → worker hierarchy. Keep reviewer independence, bound designer writes, account controls, and the holder's authority. See `docs/as-built/hierarchy.md:11–33` and `docs/direct/restart_takeover.md:14–33`. Item 1716 extends the earlier units proposal in `~/rust/hanadocs/morty/item-1716-units-on-codex-analysis.md:47–71,208–240`. Nate rejected removal of directors in `~/rust/hanadocs/morty/item-2349-no-unit-directors-steps.md:88–117`.

Try an eligible same-family move before applying the existing credits-off stop. Check eligibility again immediately before stopping an exhausted role. Record its unfinished work. Keep the current worker fallback and the director's authorized no-worker behavior. Preserve manual family selection when a quota expires. See `docs/as-built/accounts.md:610–622,645–684,1092`.

A missing native permission or required hook prevents admission. Identify the missing capability and preserve the source. A failed long-history gate limits rollout to the pilot. The holder obtains a separate Astra review of this revision before requesting a build decision.

## Open questions for Nate

1. May an individual producer override the shared profile established by `ed95602e50`?
2. Should Codex directors use the workers account pool or a separate pool?
3. When a director exhausts its pool, may it switch families automatically?
4. May a role that requires Claude Remote Control switch to Codex with console and roster access only? See `scripts/agents/remote_control.py:194,213`.

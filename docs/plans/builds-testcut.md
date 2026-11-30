# testcut

## Source

2026-11-30 00:09 EST

List 643 test time reduction (nate go, bob tab 00:08 EST Nov 30: "builds can start a new unit to work on this - and it can assign workers in parallel - to work on the improvements so we can get traction").
Goal: one green full test run on AWS uses the CPU seconds of Nov 19 or less. Plan and file limits: ~/rust/hanadocs/bob/study/test-time-plan.md and test-time-shares.md (read only; never cd into hanadocs).
Your files (natest split, median natedev CPU s now):
A. Browser pages: review_links/test_review_page.py 166, build_queue/test_memory_feed.py 57, and browser_test_support.py. Add review_links/test_list_page.py only after unit-board 14afcc2564 is on main.
C. Mac route: build_targets/test_mac_linux.py 90, production/test_gate_suites_mac.py 60, production/test_mac_run.py 60, mac_test/test_offload.py 40, mac_test/test_mac_gate.py 36.
E. Copies and folders: worktree/test_worktrees.py 87, copies/test_review_remote_copies.py 57, copies/test_copies.py 52, copies/test_copy_guard_sources.py 36, copies/test_copy_order.py.
F. Gate and hooks: style/test_style_sync.py 65, statusline/test_statusline.py 61, hooks/test_hook_dispatch.py 50, production/test_gate.py 47, test_gate_suites.py 46, test_merge_checkpoint_batch.py 39, test_fast_track.py 36, test_gate_promotion.py 35.
Not yours: natest has AWS/guest files and the direct/test_verify_* files (List 80). report has review_links/test_page_frame.py, test_new_item_dialog.py, test_images.py. Ask builds before you edit a file outside your list, a shared support file included.
Rules:
1. Run workers in parallel, one part or file per worker, with no file overlap.
2. Each test and each assertion stays. No skip mark, no weaker check, no config change, no product behavior change.
3. A gain line is an AWS pair: gate.py --tests-only --module <files>, no --targets, before and after. Keep a change only with a gain of 3 CPU s or more.
4. Whole module runs go through the queue. Direct runs name single test functions only.
5. Send each finished change as a /unit:checkpoint to builds, with a green --affected log and its exit line.
First: send builds the first change you start, its expected gain in CPU s, and your first end time.

From the user (via builds, 00:13 EST Nov 30): "remember we did a divide and conquer earlier - the new unit director can look across all tests and divide them (or their support file) across multiple workers." builds: read all tests, divide the test files or their support files into groups with no shared file, and give each group to one worker in parallel. Files that natest (AWS/guest, direct/test_verify_*) and report (test_page_frame, test_new_item_dialog, test_images) already hold stay with them. Send builds the full group list first.

builds, 00:14 EST: read the branches natedev-testtime-b1..b5r, natedev-efficiency-testtime and natedev-typesafe-testtime before you redo a file; tell builds when done.
builds, 00:16 EST: review_links/test_list_page.py goes to report. testcut owns review_links/browser_test_support.py; report asks builds before an edit there.

builds, 00:22 EST: "Plan approved; start /unit:direct. Your three calls stand: 1. W (shared helpers) is yours; natest keeps aws_target/* and direct/test_verify_* with their support files. 2. Files under another unit's open change wait, yes. 3. Any product file change comes to me first with its measured gain."

User, via builds, 00:44 EST: "okay that's clear they should be proceed - and if they hit the goal they should just keep going and try to reduce even further - we truly need lower costs." builds note: the Nov 19 number is no longer the end; keep cutting after it. No check removed or made weaker; each gain counts only with its AWS pair.

builds, 00:56 EST: origin/builds holds the held natest deferral 2905da6353. testcut works on a branch from origin/main only, and never merges origin/builds. Before each send, `git merge-base --is-ancestor 2905da6353 <tip>` must exit 1.

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** Each phase is one round: 11 writers, one for each group, at the same time in one worktree. Each round ends in one AWS measure pair, one --affected run and one checkpoint.

## Delegation Context

- **Project:** `~/.claude` — the scripts, commands and config that run the user's productions. This plan lowers the AWS CPU of one full test run to the Nov 19 value or less.
- **Project started:** 2026-11-30T05:28:52.635+00:00
- **Stack:** Python 3.13, standard library (`unittest`); shell scripts; `.conf` files read through `scripts/lib/conf.py`.
- **Layout:** `scripts/<folder>/test_*.py` — the test modules; `scripts/<folder>/*_test_support.py`, `*fixture*.py` — their support files. The groups below give each file one owner slot.
- **Key files:**
  - `scripts/test_times/show.py` — `module <folder>/<file> --runs 20` shows the history of one module; `top --host aws` ranks modules by AWS CPU.
  - `scripts/production/gate.py` — the gate; `--tests-only --module <files>` measures, `--affected` proves a tip.
  - `scripts/copies/copies.py run` — puts a run in the build queue.
  - Earlier test-time work: the linus branches `natedev-testtime-b1`..`b5r`, `natedev-efficiency-testtime`, `natedev-typesafe-testtime` (commit list below).
- **Test lanes:** none as `tests/` folders. Each test module sits beside its code.
- **Build:** none (Python).
- **Test:** a worker runs named single test functions only: `./scripts/lib/py -m unittest scripts.<folder>.<module>.<Class>.<test_name>` from the worktree root. One function in each run, one run at a time, in one process. No loop or script over many names. A whole module runs only through the queue, and only the director submits it.
- **Scoping:** code reading, and cProfile of one named test function: `./scripts/lib/py -m cProfile -s cumtime -m unittest scripts.<folder>.<module>.<Class>.<test_name>`. No timing loop, no hand CPU wrapper, no `-X importtime` run, no `module_cost.py` run by a worker (bob via builds, 2026-11-29).
- **Lint:** `basedpyright <changed Python files>` passes when its output has the `0 errors, 0 warnings, 0 notes` line; the exit status says nothing.
- **Invariants:**
  - Each test and each assertion stays. No skip mark, no test moved out of the full run, no weaker check, no config change, no product behavior change (user, List 643).
  - A lower test count in a file needs a reason in the commit message that names where each assertion is now (bob plan).
  - A product file (not a test or support file) changes only after builds says yes. The worker reports the change and its cause; the director asks builds (builds, 00:22 EST).
  - A file that another unit changes now waits (table below).
  - Tests use fixtures. They never read or write live state: `~/.claude` main, `~/.local/state/`, `/tmp/claude`, the hanadocs vault.
  - Python is typed throughout, with no `Any` and no file-level type ignores (user, `~/.claude/CLAUDE.md`). All text uses Simplified Technical English (user, 2026-10-18).
  - One place for each thing (user, 2026-10-30): reuse a shared fixture; never copy a helper into a second file.

### Numbers

- AWS now (`show.py top --host aws`, 00:10 EST Nov 30): 948 modules, 7,258 median CPU s. Record target: 5,596.7 CPU s (bob, 2026-11-29 14:35). The cut needed: 1,661 CPU s. The record target is a step, not the end: the rounds continue past it while files still gain 3 CPU s or more (user, 00:44 EST).
- Held by natest: direct/test_verify_* (152 files, 1,590 s), aws_target/ (173 s), production/test_hand_made_guest.py, lib/test_session_move.py, and the support files of these. Held by report: review_links/test_page_frame.py, test_new_item_dialog.py, test_images.py, test_list_page.py; test_times/test_module_run.py and buildlog/test_memory_records.py (builds, 01:09 EST); test_times/test_show.py, test_gate_record.py, test_module_cost.py and gate_record_test_support.py (builds, 02:14 EST). Held by resources: lib/test_build_folders.py, disks/test_cleanup_old_folders.py, lint/test_removal_bwrap.py (builds, 01:11 EST; lint/test_sweep.py stays in round 1, builds 01:13 EST). Resources slice 2 (builds, 03:29 EST; about 284 AWS s): production/merge_checkpoint_test_support.py with test_merge_checkpoint.py, test_merge_checkpoint_promotion.py, _bump, _rerun, _receipts, _validation, _history, _handoff, _ledger, _tree_cancel and _base_red; production/gate_suites_test_support.py with test_gate_suites_reruns.py, _resources, _admission, _types and _tripwires; production/test_checkpoint_gate.py. test_merge_checkpoint_batch.py, test_fast_track.py, test_production_lifecycle.py, test_gate_suites.py and test_gate_suites_mac.py stay with testcut.
- Open to testcut: 748 test files, 5,285 AWS s. A group's goal is the computed cut that brings each grown file back to its Nov 19 ratio (Nov 19 s / now s in test-time-shares.md, applied to AWS s; new files: 30%). The sum is 1,765 AWS s.

### Ownership rules

1. A test file belongs to the group of its folder, by the table below. Explicit names win over folders.
2. A support file (name has `support` or `fixture`) has one owner group, named below. A support file not named below belongs to the group of its folder.
3. A test file that other tests import (for example `lib/test_hang_guard.py`, `console_text/test_support.py`, `herdr/test_worker_panes.py`, `agents/test_support.py`) belongs to the group of its folder.
4. A worker edits only the files of its slot in the current phase. A worker that needs a change in another file posts it on the board and tells the director. The director sends it to the owner slot.

### Groups

| Slot | Test files | Files | AWS s | Goal s | Owned support files |
| --- | --- | ---: | ---: | ---: | --- |
| browser | review_links/ (not the 4 report files); build_queue/test_memory_feed.py, test_memory_hover.py | 30 | 499 | 262 | review_links/browser_test_support.py, review_links/server_test_support.py, lib/fsync_test_support.py, buildlog/mac_idle_test_support.py, production/change_review_test_support.py |
| gate | production/test_gate*.py (not test_gate_suites_mac.py), test_merge_checkpoint*.py, test_fast_track*.py, test_ci_points.py, test_affected_modules.py | 30 | 592 | 205 | production/gate_test_support.py, gate_handoff_test_support.py, gate_suites_test_support.py, merge_checkpoint_test_support.py, extraction_worker_test_support.py |
| macroute | mac_test/, build_targets/, build_hold/; production/test_gate_suites_mac.py, production/test_mac_run.py, build_queue/test_mac_run.py | 40 | 504 | 147 | mac_test/offload_test_support.py, mac_test/offload_cleanup_test_support.py, build_hold/build_hold_test_support.py, lib/process_start_test_support.py |
| staff | all other production/ tests | 99 | 493 | 164 | direct/recorder_fixture.py, herdr/fake_herdr_test_support.py, production/add_unit_test_support.py, bind_staff_test_support.py, codex_hard_stop_test_support.py, fixture_conf_keys.py, production_lifecycle_test_support.py, rename_rerun_test_support.py, rename_test_support.py, rename_unit_test_support.py, staff_rows_test_support.py, transfer_unit_test_support.py, unit_config_format_test_support.py, unit_config_test_support.py, unit_status_test_support.py, update_registration_test_support.py, worker_compaction_fixture.py |
| copies | copies/, worktree/, worktree_delete/, disks/, maintenance/, backup/ | 23 | 361 | 183 | copies/workspace_test_support.py, lib/fork_test_support.py |
| hooks | hooks/, statusline/, settings/ | 45 | 398 | 81 | hooks/build_hold_guard_test_support.py, hooks/conversation_pause_test_support.py |
| agents | agents/, herdr/, message/, accounts/, whoami/, usage/, notify/, astra/, nightly_review/, shot_report/, adhoc_review/ | 150 | 751 | 246 | accounts/home_test_support.py, move_test_support.py; agents/codex_test_support.py, restart_support.py, unit_staff_test_support.py; astra/design_role_test_support.py; lib/fixture_test_support.py, signal_test_support.py, stop_injection_test_support.py, unit_runs_test_support.py; message/codex_test_support.py, recipient_test_support.py, relay_test_support.py, repeat_guard_test_support.py, session_send_test_support.py, sessions_test_support.py; notify/push_test_support.py; usage/collect_test_support.py; whoami/credit_accounts_test_support.py, notes_state_test_support.py, quota_alert_test_support.py |
| direct | direct/ (not test_verify_*); berth/, bevy_migration_plan/, bevy_upgrade/, claude_to_codex/, console_text/, exclude/, feature_log/, for_you/, hana_instances/, hana_shot/, history/, issue_score/, new_rust_project/, nix_env/, prioritize/, rebuild/, release/, screen_record/, validate_and_push/ | 107 | 533 | 141 | bevy_upgrade/cli_test_support.py; direct/assign_claude_native_test_support.py, assign_claude_test_support.py, assign_launcher_test_support.py, findings_test_support.py, memory_kill_test_support.py, review_launcher_test_support.py, tree_watch_test_support.py |
| queue | build_queue/ (rest), buildlog/, lint/, test_times/ | 100 | 507 | 187 | build_queue/admission_protocol_v1_fixture.py, program_start_test_support.py, queue_fixture.py; buildlog/cgroup_test_support.py, cli_probe_test_support.py, mac_natedev_test_support.py, step_outputs_test_support.py|
| style | style/ | 50 | 385 | 88 | style/ledger_test_support.py, style_child_test_support.py, style_plan_test_support.py, style_reader_test_support.py |
| shared | lib/ (not test_session_move.py) | 73 | 262 | 61 + shared | build_queue/admission_test_support.py, placement_test_support.py; copies/copies_test_support.py, remote_test_support.py; lib/build_copies_test_support.py, cargo_output_test_support.py, checkout_test_support.py, conf_fixture.py, git_test_support.py, helper_tree_test_support.py, main_push_lock_test_support.py, nix_env_test_support.py, py_floor_test_support.py, removal_bwrap_test_support.py, rerun_test_support.py, shell_test_support.py, socket_test_support.py, state_home_test_support.py, transcript_test_support.py; lint/memory_test_support.py; message/process_test_support.py; production/add_showrunner_test_support.py, cli_fixture.py, staff_test_support.py; whoami/account_test_support.py |

Held support files (no slot edits them): aws_target/*_test_support.py and direct/verify_*_test_support.py.

The shared slot owns the support files that 3 or more groups use with no group at half of their cost. Its lever is a per-test cost that many files share.

### Files that wait for another unit

| File | Slot | Changed now by |
| --- | --- | --- |
| build_queue/test_memory_feed.py, build_queue/test_kill_action.py, agents/test_detached_runs.py | browser, queue, agents | report (killfix afe548b3d9) |
| lib/test_build_folders.py, disks/test_cleanup_old_folders.py, lint/test_removal_bwrap.py, production/test_gate_folder_helper.py, test_gate_suites_signals.py, test_gate_test_times.py, buildlog/test_gate_index.py, test_times/test_gate_record.py | shared, copies, queue, gate | resources |
| build_queue/test_admission_client.py | queue | queue |
| build_targets/test_build_targets.py, test_targets.py, mac_test/offload_test_support.py, test_copy_watch.py, test_mac_test.py, direct/test_step_record.py, lib/test_process_start.py | macroute, direct, shared | verify (natedev-verify) |

### Earlier work to read first (commits on the linus branches, not on main)

Read each commit with `git show <hash>` before you change its file. A reverted commit is a failed try: read the revert message before you try the same lever.

- gate: 15ab4f81f5 (test_affected_modules).
- staff: 0f2712a222 (test_staff); 1685811a4a, ea2597f955 (test_change_review); 50d60613ac, 85ae2f893c and their reverts 46bceba8b7, 4bbe5e4fe3 (production_lifecycle_test_support); 8acce5c6a9 and revert cd6d18c80f (test_staff_test_support).
- copies: 63c3051554, ccb250228f, da44bb7fe7 (copies.py, copy_guard.py: product); 7943139111 and revert 8b4038fc63 (test_perform_deletion_rerun); 8c4ca5bb6b (worktrees.py: product).
- hooks: 2345d6ccff (test_codex_hooks); 5bbc6a70ab (test_stop_direct_continue); 5cf39c18e3 (hook_dispatch.py: product), 6f54b02b0e (test_hook_dispatch); d4cea4534c (test_scratch_guard).
- agents: 2be9541d98 (worker_panes.py: product); a251d6502b (models_config.sh: product); bb06ee7920 (detached_run_process.py: product); 9566edc18e (test_session_send); e85a688f43 (send.py: product); f1cf5a0d71 (astra_roles.py: product); ff664792a1 (test_worker_usage).
- style: 7552d35ca5 (style_footprint.py: product).
- shared: b2c0483174 (environment patches; also touches files of staff and agents, the shared slot coordinates); fafd2d1894 and revert 5594557ea0 (conf.py: product); 363c758d36 and revert 1756f81270 (test_build_folders).

### Round flow (the director, at each phase end)

1. Commit each changed file as its own commit. The message gives the cause and the test count before and after.
2. Push the branch.
3. Queue the after side: `copies.py run --repo "$PWD" --commit <tip> -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <files>`, no `--targets`. The before side of the same files runs on the phase base while the workers write. Add the 13 control modules (no changed file or import) to both sides.
4. Compare the pair by bob's method (bob, 01:27 EST): best, both sides on the same machine; else the same instance type and region; else divide each after value by the control ratio and mark the line "normalized". A normalized gain is an estimate until a same-box pair confirms it.
5. Keep each file with a gain of 3 CPU s or more. Revert each other file change, with the pair line in the revert message.
6. Merge origin/main with `git merge --no-ff`, never origin/builds (builds, 00:56 EST). `git merge-base --is-ancestor 2905da6353 <join>` must exit 1. Push the join.
7. Run `gate.py --affected` on the join as one detached run, and `fixture_conf_keys.py --base origin/main --tip <join>`.
8. Send builds the round as one /unit:checkpoint: one gain line for each file, the green --affected log and its exit line, git cherry, and merge-tree against origin/main, origin/natedev and each owner branch. Name each file owner unit.
9. Write the next round from each group's next files by AWS s.

## Phases

### Phase 1 — Round 1: the first two files of each group  · status: done

#### As-built

Ten test files and one browser support file use less AWS CPU. Each test, subTest case and assertion stays (AST count: 1,762 tests, 11,679 assertion calls, 505 subTest calls, the same before and after). The kept set of 27 modules gains about 82 CPU s (normalized by control modules, estimate).

- A class builds its Git or file fixture once; each test gets a private copy.
- One driver process or forked children replace many interpreter starts.
- The browser data clear covers only the origins of each ordinary probe; a fresh tab stays for each probe.
- Retry-delay fixtures run with a zero pause, except the List question tests in `test_serve.py`, which keep the fixture pause so the retry delay path runs.
- `test_merge_checkpoint_batch.py` copies the first fixture for later cases; each restore runs in its own subtest, so a failed restore skips only its case.

**Files:**
- `scripts/review_links/test_serve.py`, `scripts/review_links/test_review_page.py`, `scripts/review_links/browser_test_support.py` — one-origin data clear; zero retry delay where the delay is not under test
- `scripts/production/test_merge_checkpoint_batch.py` — first fixture copied for later cases (`batch_cases`, `restored_fixture`)
- `scripts/build_targets/test_mac_linux.py` — two-commit Git fixture once per class
- `scripts/worktree/test_worktrees.py`, `scripts/copies/test_copies.py` — private copies of a class fixture; forked children
- `scripts/hooks/test_codex_hooks.py` — one real CLI call per policy batch, one driver process
- `scripts/agents/test_shutdown_cli.py`, `scripts/style/test_style_proposals.py` — snapshot or packed seed copied per test

**Gotchas:**
- A fake director transcript stays at `Path.home()/.codex/sessions`; `pass_record` reads only that folder.
- Two control modules (`aws_target/test_control.py`, `review_links/test_setting_controls.py`) import `browser_test_support.py`; a ratio leaves out each control that imports a changed file.
- A raw AWS pair measures the box as much as the change (control ratios 1.42 and 1.36).

**Ruled out:** 15 changes under 3 CPU s, among them disk-sync skips and lighter stubs alone, reverted in 02117388b9.

### Phase 2 — Round 2: the next two files of each group  · status: done

#### Work Order

**Goal:** the next two open files of each group use less AWS CPU, with each test and each assertion kept.

**Spec:** the Phase 1 Spec, steps 1 to 8, on the files below.

**Files:**
- `scripts/review_links/test_change_page.py`, `scripts/review_links/test_answer_sources.py` — browser
- `scripts/production/test_gate_suites.py`, `scripts/production/test_fast_track.py` — gate
- `scripts/mac_test/test_offload.py`, `scripts/mac_test/test_offload_lifecycle.py` — macroute
- `scripts/production/test_change_review.py`, `scripts/production/test_add_unit.py` — staff
- `scripts/copies/test_copy_order.py`, `scripts/copies/test_review_remote_copies.py` — copies
- `scripts/statusline/test_statusline.py`, `scripts/hooks/test_showrunner_guard.py` — hooks
- `scripts/agents/test_stop_resume.py`, `scripts/message/test_send.py` — agents
- `scripts/direct/test_assign_claude_follow.py`, `scripts/direct/test_assign_claude.py` — direct
- `scripts/lint/test_memory_admit.py`, `scripts/build_queue/test_placement.py` — queue
- `scripts/style/test_style_ledger_findings.py`, `scripts/style/test_style_ledger_tickets.py` — style
- `scripts/lib/test_source_scans.py`, `scripts/lib/test_process_failure.py` — shared (test_live_state_tests.py is natedev-verify work, not on main; lint/test_origin_deletion_guard.py waits for phases-sr761)
- `scripts/review_links/browser_test_support.py`, `scripts/review_links/server_test_support.py`, `scripts/lib/fsync_test_support.py`, `scripts/buildlog/mac_idle_test_support.py`, `scripts/production/change_review_test_support.py` — browser support, edited only when needed
- `scripts/production/gate_test_support.py`, `scripts/production/gate_handoff_test_support.py`, `scripts/production/gate_suites_test_support.py`, `scripts/production/merge_checkpoint_test_support.py`, `scripts/production/extraction_worker_test_support.py` — gate support, edited only when needed
- `scripts/mac_test/offload_cleanup_test_support.py`, `scripts/build_hold/build_hold_test_support.py`, `scripts/lib/process_start_test_support.py` — macroute support, edited only when needed
- `scripts/direct/recorder_fixture.py`, `scripts/herdr/fake_herdr_test_support.py`, `scripts/production/add_unit_test_support.py`, `scripts/production/bind_staff_test_support.py`, `scripts/production/codex_hard_stop_test_support.py`, `scripts/production/fixture_conf_keys.py`, `scripts/production/production_lifecycle_test_support.py`, `scripts/production/rename_rerun_test_support.py`, `scripts/production/rename_test_support.py`, `scripts/production/rename_unit_test_support.py`, `scripts/production/staff_rows_test_support.py`, `scripts/production/transfer_unit_test_support.py`, `scripts/production/unit_config_format_test_support.py`, `scripts/production/unit_config_test_support.py`, `scripts/production/unit_status_test_support.py`, `scripts/production/update_registration_test_support.py`, `scripts/production/worker_compaction_fixture.py` — staff support, edited only when needed
- `scripts/copies/workspace_test_support.py`, `scripts/lib/fork_test_support.py` — copies support, edited only when needed
- `scripts/hooks/build_hold_guard_test_support.py`, `scripts/hooks/conversation_pause_test_support.py` — hooks support, edited only when needed
- `scripts/accounts/home_test_support.py`, `scripts/accounts/move_test_support.py`, `scripts/agents/codex_test_support.py`, `scripts/agents/restart_support.py`, `scripts/agents/unit_staff_test_support.py`, `scripts/astra/design_role_test_support.py`, `scripts/lib/fixture_test_support.py`, `scripts/lib/signal_test_support.py`, `scripts/lib/stop_injection_test_support.py`, `scripts/lib/unit_runs_test_support.py`, `scripts/message/codex_test_support.py`, `scripts/message/recipient_test_support.py`, `scripts/message/relay_test_support.py`, `scripts/message/repeat_guard_test_support.py`, `scripts/message/session_send_test_support.py`, `scripts/message/sessions_test_support.py`, `scripts/notify/push_test_support.py`, `scripts/usage/collect_test_support.py`, `scripts/whoami/credit_accounts_test_support.py`, `scripts/whoami/notes_state_test_support.py`, `scripts/whoami/quota_alert_test_support.py` — agents support, edited only when needed
- `scripts/bevy_upgrade/cli_test_support.py`, `scripts/direct/assign_claude_native_test_support.py`, `scripts/direct/assign_claude_test_support.py`, `scripts/direct/assign_launcher_test_support.py`, `scripts/direct/findings_test_support.py`, `scripts/direct/memory_kill_test_support.py`, `scripts/direct/review_launcher_test_support.py`, `scripts/direct/tree_watch_test_support.py` — direct support, edited only when needed
- `scripts/build_queue/admission_protocol_v1_fixture.py`, `scripts/build_queue/program_start_test_support.py`, `scripts/build_queue/queue_fixture.py`, `scripts/buildlog/cgroup_test_support.py`, `scripts/buildlog/cli_probe_test_support.py`, `scripts/buildlog/mac_natedev_test_support.py`, `scripts/buildlog/step_outputs_test_support.py` — queue support, edited only when needed
- `scripts/style/ledger_test_support.py`, `scripts/style/style_child_test_support.py`, `scripts/style/style_plan_test_support.py`, `scripts/style/style_reader_test_support.py` — style support, edited only when needed
- `scripts/build_queue/admission_test_support.py`, `scripts/build_queue/placement_test_support.py`, `scripts/copies/copies_test_support.py`, `scripts/copies/remote_test_support.py`, `scripts/lib/build_copies_test_support.py`, `scripts/lib/cargo_output_test_support.py`, `scripts/lib/checkout_test_support.py`, `scripts/lib/conf_fixture.py`, `scripts/lib/git_test_support.py`, `scripts/lib/helper_tree_test_support.py`, `scripts/lib/main_push_lock_test_support.py`, `scripts/lib/nix_env_test_support.py`, `scripts/lib/py_floor_test_support.py`, `scripts/lib/removal_bwrap_test_support.py`, `scripts/lib/rerun_test_support.py`, `scripts/lib/shell_test_support.py`, `scripts/lib/socket_test_support.py`, `scripts/lib/state_home_test_support.py`, `scripts/lib/transcript_test_support.py`, `scripts/message/process_test_support.py`, `scripts/production/add_showrunner_test_support.py`, `scripts/whoami/account_test_support.py` — shared support, edited only when needed

**Workers:** 11 writers — the Phase 1 slots, with the files above.
- `browser`, `gate`, `macroute`, `staff`, `copies`, `hooks`, `agents`, `direct`, `queue`, `style`, `shared` — each opens as impl on its files above and its owned support files.

**State:** none.

**Constraints from prior phases:**
- Round 1 kept 11 of 26 changes; 15 gained under 3 CPU s and were reverted (02117388b9). The levers that paid: a Git or file fixture made once per class with a private copy for each test (worktrees, copies, mac_linux, shutdown_cli, style_proposals); fewer interpreter starts, through one driver process or forked children (codex_hooks); a browser data clear for one origin only (serve, review_page, browser_test_support).
- Disk-sync skips and lighter stubs alone gained under 3 CPU s in each file where they were the only lever.
- A fake director transcript stays at `Path.home()/.codex/sessions`: `pass_record._main_identity_from_codex` reads only that path (fb47d306f0).
- lib/test_source_scans.py: the round 1 skip of ASCII sources without both stream names gained under 3 CPU s. A second try needs a different lever.

**Acceptance gate:** the Phase 1 gate, on these files.

### Phase 3 — Round 3: the third two files of each group  · status: done

#### Work Order

**Goal:** the third two open files of each group use less AWS CPU, with each test and each assertion kept.

**Spec:**
1. Read the commits listed for your slot under "Earlier work to read first".
2. Take your first file. Read its history: `./scripts/lib/py scripts/test_times/show.py module <folder>/<file> --runs 20`.
3. Find where the CPU goes: code reading, and cProfile of one named test function (Delegation Context → Scoping).
4. Change the test code at the cause. The usual causes: a process start for each test, a real wait or poll, a browser start for each test, a git repository for each test, the same setup again for each test, data larger than the check needs. Share setup per class (`setUpClass`) only where the tests stay independent.
5. Each test and each assertion stays. A test that calls a CLI to check the CLI keeps one real CLI call; logic checks may call the function directly.
6. Run the changed tests as named single functions, and one test of each caller of a changed support function.
7. Then take your second file and do the same.
8. Report for each file: the cause, the change, the test count before and after (count `def test_` and subTest cases), the named checks with their results, and each product change you think pays (with its cause). Make no product change.

A file skipped in this round is a control module (`production/test_staff.py`, `hooks/test_brp_launch_gate.py`, `buildlog/test_record.py`), held by another unit, or waits for another unit's change.

**Files:**
- `scripts/review_links/test_accounts_page.py`, `scripts/review_links/test_review_repairs.py` — browser
- `scripts/production/test_merge_checkpoint.py`, `scripts/production/test_gate_promotion.py` — gate
- `scripts/production/test_mac_run.py`, `scripts/mac_test/test_failed_probe_mark.py` — macroute
- `scripts/production/test_unit_move.py`, `scripts/production/test_stall_watch.py` — staff
- `scripts/copies/test_copy_guard_sources.py`, `scripts/worktree_delete/test_perform_deletion_rerun.py` — copies
- `scripts/settings/test_settings_local_keys.py`, `scripts/hooks/test_showrunner_guard_proof.py` — hooks
- `scripts/agents/test_models_conf_publish.py`, `scripts/agents/test_restart.py` — agents
- `scripts/direct/test_review_launcher_style.py`, `scripts/direct/test_review_launcher_records.py` — direct
- `scripts/buildlog/test_report.py`, `scripts/buildlog/test_index.py` — queue
- `scripts/style/test_style_ledger_sites.py`, `scripts/style/test_style_footprint.py` — style
- `scripts/lib/test_models_registry.py`, `scripts/lib/test_scratch.py` — shared
- `scripts/review_links/browser_test_support.py`, `scripts/review_links/server_test_support.py`, `scripts/lib/fsync_test_support.py`, `scripts/buildlog/mac_idle_test_support.py`, `scripts/production/change_review_test_support.py` — browser support, edited only when needed
- `scripts/production/gate_test_support.py`, `scripts/production/gate_handoff_test_support.py`, `scripts/production/gate_suites_test_support.py`, `scripts/production/merge_checkpoint_test_support.py`, `scripts/production/extraction_worker_test_support.py` — gate support, edited only when needed
- `scripts/mac_test/offload_cleanup_test_support.py`, `scripts/build_hold/build_hold_test_support.py`, `scripts/lib/process_start_test_support.py` — macroute support, edited only when needed
- `scripts/direct/recorder_fixture.py`, `scripts/herdr/fake_herdr_test_support.py`, `scripts/production/add_unit_test_support.py`, `scripts/production/bind_staff_test_support.py`, `scripts/production/codex_hard_stop_test_support.py`, `scripts/production/fixture_conf_keys.py`, `scripts/production/production_lifecycle_test_support.py`, `scripts/production/rename_rerun_test_support.py`, `scripts/production/rename_test_support.py`, `scripts/production/rename_unit_test_support.py`, `scripts/production/staff_rows_test_support.py`, `scripts/production/transfer_unit_test_support.py`, `scripts/production/unit_config_format_test_support.py`, `scripts/production/unit_config_test_support.py`, `scripts/production/unit_status_test_support.py`, `scripts/production/update_registration_test_support.py`, `scripts/production/worker_compaction_fixture.py` — staff support, edited only when needed
- `scripts/copies/workspace_test_support.py`, `scripts/lib/fork_test_support.py` — copies support, edited only when needed
- `scripts/hooks/build_hold_guard_test_support.py`, `scripts/hooks/conversation_pause_test_support.py` — hooks support, edited only when needed
- `scripts/accounts/home_test_support.py`, `scripts/accounts/move_test_support.py`, `scripts/agents/codex_test_support.py`, `scripts/agents/restart_support.py`, `scripts/agents/unit_staff_test_support.py`, `scripts/astra/design_role_test_support.py`, `scripts/lib/fixture_test_support.py`, `scripts/lib/signal_test_support.py`, `scripts/lib/stop_injection_test_support.py`, `scripts/lib/unit_runs_test_support.py`, `scripts/message/codex_test_support.py`, `scripts/message/recipient_test_support.py`, `scripts/message/relay_test_support.py`, `scripts/message/repeat_guard_test_support.py`, `scripts/message/session_send_test_support.py`, `scripts/message/sessions_test_support.py`, `scripts/notify/push_test_support.py`, `scripts/usage/collect_test_support.py`, `scripts/whoami/credit_accounts_test_support.py`, `scripts/whoami/notes_state_test_support.py`, `scripts/whoami/quota_alert_test_support.py` — agents support, edited only when needed
- `scripts/bevy_upgrade/cli_test_support.py`, `scripts/direct/assign_claude_native_test_support.py`, `scripts/direct/assign_claude_test_support.py`, `scripts/direct/assign_launcher_test_support.py`, `scripts/direct/findings_test_support.py`, `scripts/direct/memory_kill_test_support.py`, `scripts/direct/review_launcher_test_support.py`, `scripts/direct/tree_watch_test_support.py` — direct support, edited only when needed
- `scripts/build_queue/admission_protocol_v1_fixture.py`, `scripts/build_queue/program_start_test_support.py`, `scripts/build_queue/queue_fixture.py`, `scripts/buildlog/cgroup_test_support.py`, `scripts/buildlog/cli_probe_test_support.py`, `scripts/buildlog/mac_natedev_test_support.py`, `scripts/buildlog/step_outputs_test_support.py` — queue support, edited only when needed
- `scripts/style/ledger_test_support.py`, `scripts/style/style_child_test_support.py`, `scripts/style/style_plan_test_support.py`, `scripts/style/style_reader_test_support.py` — style support, edited only when needed
- `scripts/build_queue/admission_test_support.py`, `scripts/build_queue/placement_test_support.py`, `scripts/copies/copies_test_support.py`, `scripts/copies/remote_test_support.py`, `scripts/lib/build_copies_test_support.py`, `scripts/lib/cargo_output_test_support.py`, `scripts/lib/checkout_test_support.py`, `scripts/lib/conf_fixture.py`, `scripts/lib/git_test_support.py`, `scripts/lib/helper_tree_test_support.py`, `scripts/lib/main_push_lock_test_support.py`, `scripts/lib/nix_env_test_support.py`, `scripts/lib/py_floor_test_support.py`, `scripts/lib/removal_bwrap_test_support.py`, `scripts/lib/rerun_test_support.py`, `scripts/lib/shell_test_support.py`, `scripts/lib/socket_test_support.py`, `scripts/lib/state_home_test_support.py`, `scripts/lib/transcript_test_support.py`, `scripts/message/process_test_support.py`, `scripts/production/add_showrunner_test_support.py`, `scripts/whoami/account_test_support.py` — shared support, edited only when needed

**Workers:** 11 writers — the Phase 1 slots, with the files above.
- `browser`, `gate`, `macroute`, `staff`, `copies`, `hooks`, `agents`, `direct`, `queue`, `style`, `shared` — each opens as impl on its files above and its owned support files.

**State:** none.

**Constraints from prior phases:**
- Phase 1 As-built: the levers that paid and the gotchas.
- Round 2 levers that paid (normalized, estimate): the first real launch per case kind, then forked children for repeated policy cases (`hooks/test_showrunner_guard.py`); a private state folder for each randomized case, so a case does not scan rows of earlier cases (`review_links/test_answer_sources.py`); recorder and state helpers in the launcher's own process (`direct/test_assign_claude_follow.py`); runtime files shared per suite layout (`production/test_gate_suites.py`); a private copy of the initial config in place of many config writes (`agents/test_stop_resume.py`); a transport prepared once per class (`copies/test_review_remote_copies.py`).
- A `cp -a` copy of a Git checkout gets new inodes and ctimes, so its index is stat-dirty. A later Git command rewrites that index. Refresh the index of each copied checkout before a test reads it (`test_copy_order.py` failed on AWS in round 2).
- A whole module of under 3 CPU s cannot pass the bar (`lib/test_process_failure.py` costs 0.12 CPU s). Take files by AWS cost.

**Acceptance gate:** the Phase 1 gate, on these files.

### Phase 4 — Round 4: the heaviest single tests and the next two files of each group  · status: done

#### Work Order

**Goal:** the files below use less AWS CPU, with each test and each assertion kept.

**Spec:** the Phase 3 Spec, steps 1 to 8, on the files below, with these changes:
1. A file cut in an earlier round is a second pass. Start at its slowest test in `show.py top --host aws` and use a lever that the earlier round did not use. Read the earlier commit for that file first.
   - `hooks/test_codex_hooks.py`: `test_cleanup_preserves_trusted_custom_handlers_at_new_keys` costs 87.4 AWS CPU s.
   - `copies/test_copy_order.py`: `test_waiting_steps_take_numbered_copies_after_admission` costs 41.0 AWS CPU s.
   - `hooks/test_showrunner_guard.py`: `test_git_writes_and_publication_use_both_fronts` costs 37.5 AWS CPU s.
   - `review_links/test_serve.py`: `test_exhausted_list_question_saves_failure_for_the_team` costs 18.8 AWS CPU s.
2. A test that names a shell, CLI, editor or helper start keeps that real start. An in-process call may replace only a start that the test does not name.
3. A fixture value that the test checks, or whose effect it checks, stays the same (a deadline, a pause, a role's model).
4. One batched call for many cases keeps each case's own reference: a fresh shell or process where the old case had one.

**Files:**
- `scripts/review_links/test_serve.py`, `scripts/review_links/test_branch_page.py` — browser (after its F009 repair)
- `scripts/production/test_ci_points.py`, `scripts/production/test_gate_ledger.py` — gate
- `scripts/mac_test/test_mac_gate.py`, `scripts/mac_test/test_offload_cleanup_leftovers.py` — macroute (`test_mac_test.py` waits for verify)
- `scripts/production/test_unit_status_decisions.py`, `scripts/production/test_roles_audit.py` — staff
- `scripts/copies/test_copy_order.py`, `scripts/copies/test_remote_copies.py` — copies
- `scripts/hooks/test_codex_hooks.py`, `scripts/hooks/test_showrunner_guard.py` — hooks
- `scripts/agents/test_agent_exec.py`, `scripts/whoami/test_quota_alert.py` — agents
- `scripts/direct/test_progress_history.py`, `scripts/direct/test_assign_claude_records.py` — direct
- `scripts/buildlog/test_mac_report.py`, `scripts/buildlog/test_vault_pull.py` — queue
- `scripts/style/test_style_plan_gate.py`, `scripts/style/test_style_plan_selection.py` — style
- `scripts/lib/test_waiting_rows.py`, `scripts/lib/test_build_copies.py` — shared
- `scripts/review_links/browser_test_support.py`, `scripts/review_links/server_test_support.py`, `scripts/lib/fsync_test_support.py`, `scripts/buildlog/mac_idle_test_support.py`, `scripts/production/change_review_test_support.py` — browser support, edited only when needed
- `scripts/production/gate_test_support.py`, `scripts/production/gate_handoff_test_support.py`, `scripts/production/extraction_worker_test_support.py` — gate support, edited only when needed
- `scripts/mac_test/offload_cleanup_test_support.py`, `scripts/build_hold/build_hold_test_support.py`, `scripts/lib/process_start_test_support.py` — macroute support, edited only when needed
- `scripts/direct/recorder_fixture.py`, `scripts/herdr/fake_herdr_test_support.py`, `scripts/production/add_unit_test_support.py`, `scripts/production/bind_staff_test_support.py`, `scripts/production/codex_hard_stop_test_support.py`, `scripts/production/fixture_conf_keys.py`, `scripts/production/production_lifecycle_test_support.py`, `scripts/production/rename_rerun_test_support.py`, `scripts/production/rename_test_support.py`, `scripts/production/rename_unit_test_support.py`, `scripts/production/staff_rows_test_support.py`, `scripts/production/transfer_unit_test_support.py`, `scripts/production/unit_config_format_test_support.py`, `scripts/production/unit_config_test_support.py`, `scripts/production/unit_status_test_support.py`, `scripts/production/update_registration_test_support.py`, `scripts/production/worker_compaction_fixture.py` — staff support, edited only when needed
- `scripts/copies/workspace_test_support.py`, `scripts/lib/fork_test_support.py` — copies support, edited only when needed
- `scripts/hooks/build_hold_guard_test_support.py`, `scripts/hooks/conversation_pause_test_support.py` — hooks support, edited only when needed
- `scripts/accounts/home_test_support.py`, `scripts/accounts/move_test_support.py`, `scripts/agents/codex_test_support.py`, `scripts/agents/restart_support.py`, `scripts/agents/unit_staff_test_support.py`, `scripts/astra/design_role_test_support.py`, `scripts/lib/fixture_test_support.py`, `scripts/lib/signal_test_support.py`, `scripts/lib/stop_injection_test_support.py`, `scripts/lib/unit_runs_test_support.py`, `scripts/message/codex_test_support.py`, `scripts/message/recipient_test_support.py`, `scripts/message/relay_test_support.py`, `scripts/message/repeat_guard_test_support.py`, `scripts/message/session_send_test_support.py`, `scripts/message/sessions_test_support.py`, `scripts/notify/push_test_support.py`, `scripts/usage/collect_test_support.py`, `scripts/whoami/credit_accounts_test_support.py`, `scripts/whoami/notes_state_test_support.py`, `scripts/whoami/quota_alert_test_support.py` — agents support, edited only when needed
- `scripts/bevy_upgrade/cli_test_support.py`, `scripts/direct/assign_claude_native_test_support.py`, `scripts/direct/assign_claude_test_support.py`, `scripts/direct/assign_launcher_test_support.py`, `scripts/direct/findings_test_support.py`, `scripts/direct/memory_kill_test_support.py`, `scripts/direct/review_launcher_test_support.py`, `scripts/direct/tree_watch_test_support.py` — direct support, edited only when needed
- `scripts/build_queue/admission_protocol_v1_fixture.py`, `scripts/build_queue/program_start_test_support.py`, `scripts/build_queue/queue_fixture.py`, `scripts/buildlog/cgroup_test_support.py`, `scripts/buildlog/cli_probe_test_support.py`, `scripts/buildlog/mac_natedev_test_support.py`, `scripts/buildlog/step_outputs_test_support.py` — queue support, edited only when needed
- `scripts/style/ledger_test_support.py`, `scripts/style/style_child_test_support.py`, `scripts/style/style_plan_test_support.py`, `scripts/style/style_reader_test_support.py` — style support, edited only when needed
- `scripts/build_queue/admission_test_support.py`, `scripts/build_queue/placement_test_support.py`, `scripts/copies/copies_test_support.py`, `scripts/copies/remote_test_support.py`, `scripts/lib/build_copies_test_support.py`, `scripts/lib/cargo_output_test_support.py`, `scripts/lib/checkout_test_support.py`, `scripts/lib/conf_fixture.py`, `scripts/lib/git_test_support.py`, `scripts/lib/helper_tree_test_support.py`, `scripts/lib/main_push_lock_test_support.py`, `scripts/lib/nix_env_test_support.py`, `scripts/lib/py_floor_test_support.py`, `scripts/lib/removal_bwrap_test_support.py`, `scripts/lib/rerun_test_support.py`, `scripts/lib/shell_test_support.py`, `scripts/lib/socket_test_support.py`, `scripts/lib/state_home_test_support.py`, `scripts/lib/transcript_test_support.py`, `scripts/message/process_test_support.py`, `scripts/production/add_showrunner_test_support.py`, `scripts/whoami/account_test_support.py` — shared support, edited only when needed

**Workers:** 11 writers — the Phase 1 slots, with the files above.
- `browser`, `gate`, `macroute`, `staff`, `copies`, `hooks`, `agents`, `direct`, `queue`, `style`, `shared` — each opens as impl on its files above and its owned support files. `browser` opens when its Phase 3 repair ends.

**State:** none.

**Constraints from prior phases:**
- Phase 3 levers that paid (normalized, estimate): a class seed copied per test (`settings/test_settings_local_keys.py`, `production/test_unit_move.py`, `production/test_mac_run.py`); one linked checkout per class restored with `cp -Rp` (`direct/assign_claude_native_test_support.py`, +19 CPU s over five users); fewer shell calls (`hooks/test_showrunner_guard_proof.py`, `style/test_style_footprint.py`).
- Phase 3 blind reviews refused: a batched model matrix (lost role and fresh-shell checks); a Python call in place of the shell editor or Bash confirmation; a first CLI tick made in-process; a smaller first import; a fixture deadline cut from 6.25 s to 0.04 s; prepared launch inputs. Each was reverted.
- Resources holds the merge checkpoint and gate suites files (Numbers). Report holds its files (Numbers).
- Product modules copy_guard.py and record_store.py change in Phase 3; their AWS pair runs. Do not edit them.

**Acceptance gate:** the Phase 1 gate, on these files.

### Phase 5 — Round 5: shared costs first, then the next files of each group  · status: done

#### Work Order

**Goal:** the files below use less AWS CPU, with each test and each assertion kept.

**Spec:** the Phase 3 Spec, steps 1 to 8, and the Phase 4 Spec, items 1 to 4, on the files below, with these changes:
1. Look first for a cost that many tests or modules share: a tool or Python start, an import, a fixture copy, a setup that repeats (builds, 04:11 EST). Give its cost per start and its starts per module run.
2. A shared cost in a product file goes to the director as a proposal with that estimate. Do not change the product file.
3. A test that checks a lock, a wait or a stand-in on PATH keeps the same probe or stand-in. A faster read that can miss a short change is a weaker check (Phase 4 review).
4. A file with an earlier testcut commit is a second pass. Read that commit first and use a different lever.
5. `review_links/test_answer_sources.py`: give each random case of `test_random_reply_claims_and_review_receipts` a fresh List (builds, 04:33 EST). Keep the 64 cases and each check. Do not change a product file. A shared List makes each filing read all earlier rows: one run parsed 56,752 List records.

**Files:**
- `scripts/production/test_fast_track.py`, `scripts/production/test_gate_targeted.py` — gate
- `scripts/build_targets/test_mac_linux.py`, `scripts/production/test_gate_suites_mac.py` — macroute
- `scripts/production/test_worker.py`, `scripts/production/test_unit_move.py` — staff
- `scripts/copies/test_copy_guard.py`, `scripts/disks/test_disks_page.py` — copies
- `scripts/hooks/test_berth_hook.py`, `scripts/hooks/test_stop_direct_continue.py` — hooks
- `scripts/herdr/test_turn_end.py`, `scripts/astra/test_design_roles.py` — agents
- `scripts/direct/test_assign_launcher.py`, `scripts/direct/test_review_launcher.py` — direct
- `scripts/buildlog/test_report.py`, `scripts/test_times/test_coverage_overlap.py` — queue
- `scripts/style/test_style_ledger_findings.py`, `scripts/style/test_style_ledger_tickets.py` — style
- `scripts/lib/test_source_scans.py`, `scripts/lib/test_nix_env_launches.py` — shared
- `scripts/review_links/test_answer_sources.py` — browser
- Each slot keeps its Phase 4 support files, edited only when needed.

**Workers:** 11 writers — the Phase 4 slots. Each opens as impl on its files above and its owned support files.
- `browser` has one file this round, by builds' 04:33 order. Each other browser file of 20 AWS CPU s or more is under another unit's open change, and the rest gained under 3 CPU s in round 3.

**State:** none.

**Constraints from prior phases:**
- Phase 4 levers that paid (normalized, estimate): stub starts with standard-library isolation and a shared bytecode cache (`hooks/test_codex_hooks.py` +13.63); in-process registry edits for cleanup cases that do not name the shell editor (`whoami/test_quota_alert.py` +12.07); one class config copied per test (`review_links/test_serve.py` +9.17); one shared checkout with private state per test (`production/unit_status_test_support.py` +14.79 over four users); no unused tool runtime copy (`production/test_gate_ledger.py` +4.55); a four-worker scan pool (`production/test_roles_audit.py` +3.26); the fake SSH runs the received fence command (`mac_test/test_offload_cleanup_leftovers.py` +3.19).
- Phase 4 review refused: a NO_WAIT lock probe in place of `build_folders.build_folder_state` (`copies/test_copy_order.py`, fixed: the product probe is back); a `git()` shell function in place of the executable stand-in on PATH (`buildlog/test_vault_pull.py`, reverted); the Codex front loaded in the parent (`hooks/test_showrunner_guard.py`, reverted).
- Files under another unit's open change wait (builds, 00:22 EST). This round skips `review_links/test_serve.py`, `test_review_page.py`, `test_change_page.py`, `test_console.py`, `build_queue/test_memory_hover.py`, `test_admission_service.py`, `lint/test_sweep.py`, `lint/test_memory_admit.py`, `hooks/test_codex_hooks.py`, `hooks/test_hook_dispatch.py`, `worktree/test_worktrees.py`, `copies/test_copies.py`, `production/test_gate.py`, `test_production_lifecycle.py`, `test_add_unit.py`, `test_change_review.py`, `accounts/test_accounts.py`, the `herdr/` tests other than `test_turn_end.py`, `style/test_style_sync.py` and `style/test_add_style.py` for that reason.
- Product modules copy_guard.py and record_store.py changed in Phase 3. Do not edit them. bob rejected the List row cache in record_store.py (04:33 EST: "13-14 CPU s do not justify a new cache and two keys in production code"); it is out of the branch.

**Acceptance gate:** the Phase 1 gate, on these files.

### Phase 6 — Build log index: one parse per repeated folder and build command  · status: todo

#### Work Order

**Goal:** `buildlog/test_mac_report.py` and `buildlog/test_report.py` use less AWS CPU through a product change in `scripts/buildlog/index.py` that keeps its behavior.

**Spec:**
1. `index.folder_name` and `index.build_keys` run once per record of an index update. The `test_mac_report` growth test makes 45,578 `build_keys` calls (1.49 s in a profile); the `test_report` growth test imports 67,607 rows. Repeated inputs repeat the same work.
2. Reuse the result for a repeated input. Bound the saved results. Add no config key.
3. Each caller gets the same value as before. A cached value must be one no caller can change.
4. Change no test file unless a test must name the cache. Each test and each assertion stays.
5. Profile both growth tests before and after. Give the calls, the time in the two functions and the test CPU.
6. Builds approved this change at 05:05 EST, on the count that only these two modules index a large log (05:09 EST: "go as planned").

**Files:**
- `scripts/buildlog/index.py` — queue

**Workers:** 1 writer — `queue`, as impl.

**State:** none.

**Constraints from prior phases:**
- bob rejected a List row cache in record_store.py (04:33 EST): "13-14 CPU s do not justify a new cache and two keys in production code". This cache adds no key; its AWS pair decides if it stays (3 CPU s bar).
- Resources keeps the origin detector lever (builds, 05:09 EST).

**Acceptance gate:** the Phase 1 gate, on `buildlog/test_mac_report.py`, `buildlog/test_report.py` and `buildlog/test_index.py`, plus an AWS pair with the 10 control modules.

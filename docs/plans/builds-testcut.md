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

## Plan

> **Status: PLAN — waits for builds' approval.** 11 parallel phases, one worker group each. No file is in two groups.

### Numbers

- AWS now (`show.py top --host aws`, 00:10 EST Nov 30): 948 modules, 7,258 median CPU s. Record target: 5,596.7 CPU s (bob, 11-29 14:35). The cut needed: 1,661 CPU s.
- Held by natest: direct/test_verify_* (152 files, 1,590 s), aws_target/ (173 s), production/test_hand_made_guest.py, lib/test_session_move.py (bob plan share). Held by report: review_links/test_page_frame.py, test_new_item_dialog.py, test_images.py, test_list_page.py.
- Open to testcut: 748 test files, 5,285 AWS s. The goal of each group is the computed cut that brings each grown file back to its Nov 19 ratio (Nov 19 s / now s in test-time-shares.md, applied to AWS s; new files: 30%). The sum is 1,765 AWS s.

### Ownership rules

1. A test file belongs to the group of its folder, by the table below. Explicit names win over folders.
2. A support file (name has `support` or `fixture`) has one owner group, named below. A support file not named below belongs to the group of its folder.
3. A test file that other tests import (for example `lib/test_hang_guard.py`, `console_text/test_support.py`, `herdr/test_worker_panes.py`, `agents/test_support.py`) belongs to the group of its folder.
4. A worker edits only the files of its group. A worker that needs a change in a file of another group tells the director. The director sends it to the owner group.
5. A product file (not a test or support file) changes only after builds says yes. The director asks builds with the measured gain.
6. A file that another unit changes now, not yet in builds, waits (list below). The worker takes it after that change is in builds and the director merged builds.

### Groups

| Group | Test files | Files | AWS s | Goal s | Owned support files |
| --- | --- | ---: | ---: | ---: | --- |
| A browser | review_links/ (not the 4 report files); build_queue/test_memory_feed.py, test_memory_hover.py | 30 | 499 | 262 | review_links/browser_test_support.py, review_links/server_test_support.py, lib/fsync_test_support.py, buildlog/mac_idle_test_support.py, production/change_review_test_support.py |
| B gate | production/test_gate*.py (not test_gate_suites_mac.py), test_merge_checkpoint*.py, test_fast_track*.py, test_ci_points.py, test_affected_modules.py | 30 | 592 | 205 | production/gate_test_support.py, gate_handoff_test_support.py, gate_suites_test_support.py, merge_checkpoint_test_support.py, extraction_worker_test_support.py |
| C macroute | mac_test/, build_targets/, build_hold/; production/test_gate_suites_mac.py, production/test_mac_run.py, build_queue/test_mac_run.py | 40 | 504 | 147 | mac_test/offload_test_support.py, mac_test/offload_cleanup_test_support.py, build_hold/build_hold_test_support.py, lib/process_start_test_support.py |
| D staff | all other production/ tests | 99 | 493 | 164 | direct/recorder_fixture.py, herdr/fake_herdr_test_support.py, production/add_unit_test_support.py, bind_staff_test_support.py, codex_hard_stop_test_support.py, fixture_conf_keys.py, production_lifecycle_test_support.py, rename_rerun_test_support.py, rename_test_support.py, rename_unit_test_support.py, staff_rows_test_support.py, transfer_unit_test_support.py, unit_config_format_test_support.py, unit_config_test_support.py, unit_status_test_support.py, update_registration_test_support.py, worker_compaction_fixture.py |
| E copies | copies/, worktree/, worktree_delete/, disks/, maintenance/, backup/ | 23 | 361 | 183 | copies/workspace_test_support.py, lib/fork_test_support.py |
| F hooks | hooks/, statusline/, settings/ | 45 | 398 | 81 | hooks/build_hold_guard_test_support.py, hooks/conversation_pause_test_support.py |
| G agents | agents/, herdr/, message/, accounts/, whoami/, usage/, notify/, astra/, nightly_review/, shot_report/, adhoc_review/ | 150 | 751 | 246 | accounts/home_test_support.py, move_test_support.py; agents/codex_test_support.py, restart_support.py, unit_staff_test_support.py; astra/design_role_test_support.py; lib/fixture_test_support.py, signal_test_support.py, stop_injection_test_support.py, unit_runs_test_support.py; message/codex_test_support.py, recipient_test_support.py, relay_test_support.py, repeat_guard_test_support.py, session_send_test_support.py, sessions_test_support.py; notify/push_test_support.py; usage/collect_test_support.py; whoami/credit_accounts_test_support.py, notes_state_test_support.py, quota_alert_test_support.py |
| H direct | direct/ (not test_verify_*); berth/, bevy_migration_plan/, bevy_upgrade/, claude_to_codex/, console_text/, exclude/, feature_log/, for_you/, hana_instances/, hana_shot/, history/, issue_score/, new_rust_project/, nix_env/, prioritize/, rebuild/, release/, screen_record/, validate_and_push/ | 107 | 533 | 141 | bevy_upgrade/cli_test_support.py; direct/assign_claude_native_test_support.py, assign_claude_test_support.py, assign_launcher_test_support.py, findings_test_support.py, memory_kill_test_support.py, review_launcher_test_support.py, tree_watch_test_support.py |
| I queue | build_queue/ (rest), buildlog/, lint/, test_times/ | 100 | 507 | 187 | build_queue/admission_protocol_v1_fixture.py, program_start_test_support.py, queue_fixture.py; buildlog/cgroup_test_support.py, cli_probe_test_support.py, mac_natedev_test_support.py, step_outputs_test_support.py; test_times/gate_record_test_support.py |
| S style | style/ | 50 | 385 | 88 | style/ledger_test_support.py, style_child_test_support.py, style_plan_test_support.py, style_reader_test_support.py |
| W shared | lib/ (not test_session_move.py) | 73 | 262 | 61 + shared | build_queue/admission_test_support.py, placement_test_support.py; copies/copies_test_support.py, remote_test_support.py; lib/build_copies_test_support.py, cargo_output_test_support.py, checkout_test_support.py, conf_fixture.py, git_test_support.py, helper_tree_test_support.py, main_push_lock_test_support.py, nix_env_test_support.py, py_floor_test_support.py, removal_bwrap_test_support.py, rerun_test_support.py, shell_test_support.py, socket_test_support.py, state_home_test_support.py, transcript_test_support.py; lint/memory_test_support.py; message/process_test_support.py; production/add_showrunner_test_support.py, cli_fixture.py, staff_test_support.py; whoami/account_test_support.py |

Held support files (no group edits them): aws_target/*_test_support.py and direct/verify_*_test_support.py.

W owns the support files that 3 or more groups use with no group at half of their cost. Its lever is a per-test cost that many files share: lint/memory_test_support.py (192 users), production/staff_test_support.py (220), production/cli_fixture.py (72), lib/test_hang_guard.py (336), lib/git_test_support.py (57), lib/py_floor_test_support.py (40). bob's plan gave shared causes to natest. builds moves W to natest in one line if natest holds that work now.

### Files that wait for another unit

| File | Group | Changed now by |
| --- | --- | --- |
| build_queue/test_memory_feed.py, build_queue/test_kill_action.py, agents/test_detached_runs.py | A, I, G | report (killfix afe548b3d9) |
| lib/test_build_folders.py, disks/test_cleanup_old_folders.py, lint/test_removal_bwrap.py, production/test_gate_folder_helper.py, test_gate_suites_signals.py, test_gate_test_times.py, buildlog/test_gate_index.py, test_times/test_gate_record.py | W, E, I, B | resources |
| build_queue/test_admission_client.py | I | queue |
| build_targets/test_build_targets.py, test_targets.py, mac_test/offload_test_support.py, test_copy_watch.py, test_mac_test.py, direct/test_step_record.py, lib/test_process_start.py | C, H, W | verify (natedev-verify) |

### Earlier work to read first (commits on the linus branches, not on main)

- B: 15ab4f81f5 (test_affected_modules).
- D: 0f2712a222 (test_staff); 1685811a4a, ea2597f955 (test_change_review); 50d60613ac, 85ae2f893c and their reverts 46bceba8b7, 4bbe5e4fe3 (production_lifecycle_test_support); 8acce5c6a9 and revert cd6d18c80f (test_staff_test_support).
- E: 63c3051554, ccb250228f, da44bb7fe7 (copies.py, copy_guard.py: product); 7943139111 and revert 8b4038fc63 (test_perform_deletion_rerun); 8c4ca5bb6b (worktrees.py: product).
- F: 2345d6ccff (test_codex_hooks); 5bbc6a70ab (test_stop_direct_continue); 5cf39c18e3 (hook_dispatch.py: product), 6f54b02b0e (test_hook_dispatch); d4cea4534c (test_scratch_guard).
- G: 2be9541d98 (worker_panes.py: product); a251d6502b (models_config.sh: product); bb06ee7920 (detached_run_process.py: product); 9566edc18e (test_session_send); e85a688f43 (send.py: product); f1cf5a0d71 (astra_roles.py: product); ff664792a1 (test_worker_usage).
- S: 7552d35ca5 (style_footprint.py: product).
- W: b2c0483174 (environment patches; touches files of D and G, W coordinates); fafd2d1894 and revert 5594557ea0 (conf.py: product); 363c758d36 and revert 1756f81270 (test_build_folders).
- natest: 751cae3433 and revert f2c0a58503 (test_aws_trial); fbee36e919 (hana_runtime.files).

A reverted commit is a failed try. The worker reads the revert reason before it tries the same lever.

### How each phase works

All 11 phases run at the same time in this worktree (`/home/natepiano/worktrees/claude/testcut/worktree`, branch `testcut-worktree`). The groups have no shared file, so the workers do not touch the same files. Workers do not commit; the director commits.

1. The worker reads the earlier commits for its files.
2. The worker takes the largest file of its group that does not wait.
3. The worker finds where the CPU goes: code reading, and cProfile of one named test function. No timing loop. No hand CPU wrapper.
4. The worker changes the test code at the cause: a process start for each test, a real wait, a browser start for each test, a git repository for each test, the same setup for each test, data larger than the check needs.
5. Each test and each assertion stays. No skip mark, no weaker check, no config change, no product behavior change.
6. The worker runs named single test functions only, one at a time, in one process.
7. The worker reports the file, the cause, the test count before and after, and the named checks. Then it takes the next file.
8. The director commits each file as its own commit. The message gives the cause and the test count before and after.

### Rounds: measure and checkpoint

The queue keeps one run for each unit, so the director folds the ready commits of all groups into rounds.

1. Push the branch.
2. Queue the before side: `copies.py run --repo "$PWD" --commit <base> -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <changed files>`. No `--targets`.
3. Queue the after side with the same form on the tip.
4. Keep each file with a gain of 3 CPU s or more. Revert each other file change, with the pair line in the revert message.
5. Queue `copies.py run --repo "$PWD" --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected` on the tip.
6. Send builds the round as a /unit:checkpoint: one gain line for each file, the green --affected log and its exit line, git cherry, and merge-tree against origin/main and origin/builds. Name each file owner unit in the notice.
7. Merge origin/builds at the start of the next round.

### Phases

Each phase below runs the steps of "How each phase works" on its group. Status of each: todo. The first file and its computed gain come first.

#### Phase browser — group A  · status: todo
First file: review_links/test_serve.py, 141 AWS s, computed gain 101 s. Then review_links/test_review_page.py (99 s, gain 45 s).

#### Phase gate — group B  · status: todo
First file: production/test_merge_checkpoint_batch.py, 42 AWS s, computed gain 28 s. Then test_gate.py, test_gate_suites.py.

#### Phase macroute — group C  · status: todo
First file: build_targets/test_mac_linux.py, 117 AWS s, computed gain 35 s. Then production/test_gate_suites_mac.py, mac_test/test_offload.py.

#### Phase staff — group D  · status: todo
First file: production/test_worker.py, 50 AWS s, computed gain 37 s. Then test_production_lifecycle.py.

#### Phase copies — group E  · status: todo
First file: worktree/test_worktrees.py, 86 AWS s, computed gain 65 s. Then copies/test_copies.py, copies/test_copy_order.py.

#### Phase hooks — group F  · status: todo
First file: hooks/test_codex_hooks.py, 96 AWS s (201 s wall), computed gain 24 s. Then hooks/test_hook_dispatch.py.

#### Phase agents — group G  · status: todo
First file: herdr/test_turn_end.py, 36 AWS s, computed gain 29 s. Then agents/test_shutdown_cli.py. agents/test_detached_runs.py (107 s, gain 57 s) waits for report.

#### Phase direct — group H  · status: todo
First file: direct/test_assign_launcher.py, 44 AWS s, computed gain 17 s. Then direct/test_review_launcher.py.

#### Phase queue — group I  · status: todo
First file: build_queue/test_admission_service.py, 43 AWS s, computed gain 26 s. Then lint/test_sweep.py, lint/test_memory_admit.py.

#### Phase style — group S  · status: todo
First file: style/test_style_sync.py, 32 AWS s, computed gain 21 s. Then style/test_style_proposals.py.

#### Phase shared — group W  · status: todo
First step: find a per-test cost in lint/memory_test_support.py, production/staff_test_support.py, production/cli_fixture.py and lib/test_hang_guard.py. One saved second in a helper with 192 users is worth more than one file. Then lib/test_source_scans.py (45 s) and lib/test_live_state_tests.py (35 s).

First round: the computed gain of the 10 first files is 383 AWS s. First checkpoint to builds: 04:30 EST Nov 30.

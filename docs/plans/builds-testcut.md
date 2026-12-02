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
builds, 00:16 EST: review_links/test_list_page.py goes to report (overtaken: builds 14:41 EST gives the split to testcut, phase 16). testcut owns review_links/browser_test_support.py; report asks builds before an edit there.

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
- Held by natest: direct/test_verify_* (152 files, 1,590 s), aws_target/ (173 s), production/test_hand_made_guest.py, lib/test_session_move.py, and the support files of these. Held by report: review_links/test_page_frame.py, test_new_item_dialog.py, test_images.py, test_list_page.py (split overtaken by phase 16, builds 14:41 EST); test_times/test_module_run.py and buildlog/test_memory_records.py (builds, 01:09 EST); test_times/test_show.py, test_gate_record.py, test_module_cost.py and gate_record_test_support.py (builds, 02:14 EST). Held by resources: lib/test_build_folders.py, disks/test_cleanup_old_folders.py, lint/test_removal_bwrap.py (builds, 01:11 EST; lint/test_sweep.py stays in round 1, builds 01:13 EST). Resources slice 2 (builds, 03:29 EST; about 284 AWS s): production/merge_checkpoint_test_support.py with test_merge_checkpoint.py, test_merge_checkpoint_promotion.py, _bump, _rerun, _receipts, _validation, _history, _handoff, _ledger, _tree_cancel and _base_red; production/gate_suites_test_support.py with test_gate_suites_reruns.py, _resources, _admission, _types and _tripwires; production/test_checkpoint_gate.py. test_merge_checkpoint_batch.py, test_fast_track.py, test_production_lifecycle.py, test_gate_suites.py and test_gate_suites_mac.py stay with testcut.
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

#### As-built

Five test files and one product file use less AWS CPU, about 64 CPU s together (normalized by control modules, estimate). Each test, subTest case and assertion stays.

- The showrunner guard tests make the first real launch for each case kind. Repeated policy cases then run in forked children.
- The gate suite fixtures share the runtime files of each suite layout.
- The Mac offload cleanup cases start a fresh admission service after each restore. The Python caches stay private to the class.
- The stop and resume tests copy a private initial config in place of many config writes.
- The review copy tests prepare the remote transport once per class.

**Files:**
- `scripts/hooks/test_showrunner_guard.py` — first real launch per case kind, then forked children
- `scripts/production/test_gate_suites.py`, `scripts/production/gate_test_support.py` — runtime files shared per suite layout
- `scripts/mac_test/offload_cleanup_test_support.py` — fresh admission service after each restore
- `scripts/agents/test_stop_resume.py` — private copy of the initial config
- `scripts/copies/test_review_remote_copies.py` — transport prepared once per class
- `scripts/worktree/worktrees.py` — product: imports `scratch` and `land_main` where they are used (9 users)

**Gotchas:**
- A `cp -a` copy of a Git checkout gets new inodes and ctimes, so its index is stat-dirty. Refresh the index of each copied checkout before a test reads it.
- A whole module of under 3 CPU s cannot pass the bar (`lib/test_process_failure.py` costs 0.12 CPU s). Take files by AWS cost.
- A bytecode seed in `lib/helper_tree_test_support.py` costs CPU: each copied source is hashed again to check its bytecode.

**Ruled out:** 16 changes under 3 CPU s, reverted; one List per random case in `review_links/test_answer_sources.py` (lost the shared List check; Phase 5 repairs it); in-process recorder helpers in `direct/test_assign_claude_follow.py` (skipped the real `pass_record.py` check-launch start); helper tree seed bytecode (-44.37 CPU s over 45 users); a lazy `style_plan` import in `style/style_sync.py` (+0.86 CPU s); `copies/test_copy_order.py` (+1.09 CPU s).

### Phase 3 — Round 3: the third two files of each group  · status: done

#### As-built

Ten test files and support files use less AWS CPU, about 57 CPU s together. One product change gains about 14 CPU s over 14 users. All gains are normalized by control modules (estimate). Each test, subTest case and assertion stays.

- A class seed is copied for each test (settings local keys, unit move, Mac run, restart).
- The Claude launcher tests use one linked checkout per class. Each test restores it with `cp -Rp`.
- The guard proof and style footprint tests make fewer shell calls.
- The report growth test indexes the quarter-size rows once and appends the rest. All six CLI measurements and their checks stay.
- The index isolation children share a private bytecode cache. Each module still runs in its own child.
- The copy guard evaluates each Python callable once.

**Files:**
- `scripts/settings/test_settings_local_keys.py`, `scripts/production/test_mac_run.py`, `scripts/agents/test_restart.py` — class seed copied per test
- `scripts/production/test_unit_move.py`, `scripts/production/rename_rerun_test_support.py`, `scripts/production/rename_unit_test_support.py` — recovery matrix prepared once; fixture configuration copied per test (also used by `agents/test_shutdown_cli.py`)
- `scripts/direct/assign_claude_native_test_support.py` — one linked checkout per class (5 users)
- `scripts/hooks/test_showrunner_guard_proof.py`, `scripts/style/test_style_footprint.py` — fewer shell calls
- `scripts/buildlog/test_report.py`, `scripts/buildlog/test_index.py` — growth rows indexed once; shared bytecode cache for isolation children
- `scripts/copies/copy_guard.py` — product: each Python callable evaluated once (14 users)

**Gotchas:**
- A test that names a shell, CLI, editor or helper start keeps that real start. An in-process call may replace only a start that the test does not name.
- A fixture value that the test checks, or whose effect it checks, stays the same (a deadline, a pause, a role's model).
- One batched call for many cases keeps each case's own reference: a fresh shell or process where the old case had one.

**Ruled out:** 12 changes under 3 CPU s, reverted; a batched model matrix (lost the role and fresh-shell checks); a Python call in place of the shell editor or the Bash confirmation; a first CLI tick made in-process; a smaller first import; a fixture deadline cut from 6.25 s to 0.04 s; prepared launch inputs for the review launcher; a List row cache in `production/record_store.py` (bob, 04:33 EST: "13-14 CPU s do not justify a new cache and two keys in production code").

### Phase 4 — Round 4: the heaviest single tests and the next two files of each group  · status: done

#### As-built

Eight test and support files use less AWS CPU, about 64 CPU s together (normalized by control modules, estimate). Each test, subTest case and assertion stays.

- The unit status fixture shares one checkout per class. Each test gets a private state folder.
- The Codex hook children run `python -IS` with a shared bytecode folder.
- The review server writes its configuration once per class. Each test copies it.
- The quota alert cases keep the shell registry editor for routing and recovery. Other cases write the registry through a fixture editor.
- The roles audit full scan runs with 4 worker processes.
- The offload cleanup stub runs the received fence settlement command.
- The gate ledger fixture installs only the tool fakes it uses.
- The numbered-copy test skips disk syncs. It reads held locks with the product probe.

**Files:**
- `scripts/production/unit_status_test_support.py` — shared checkout per class, private state per test (4 users)
- `scripts/hooks/test_codex_hooks.py` — isolated children with a shared bytecode folder
- `scripts/whoami/test_quota_alert.py` — fixture registry editor outside the shell editor cases
- `scripts/review_links/test_serve.py` — server configuration once per class
- `scripts/production/test_gate_ledger.py` — no unused tool runtime install
- `scripts/production/test_roles_audit.py` — full scan with 4 worker processes
- `scripts/mac_test/test_offload_cleanup_leftovers.py` — stub runs the received fence command
- `scripts/copies/test_copy_order.py` — disk syncs skipped (+3.14 CPU s; a second sample gives about +2.7)

**Gotchas:**
- A lock probe with `NO_WAIT` accepts a lock that is released for a short time. Held checks must use `build_folders.build_folder_state`.
- A `git()` shell function in a test lets a retry test pass when `git` does not resolve on `PATH`.
- A raw AWS pair can have a control ratio of 1.42. Normalize by the control modules.

**Ruled out:** 10 changes under 3 CPU s, reverted; `review_links/test_branch_page.py` and `lib/test_waiting_rows.py` (failed); the `git()` shell function in `buildlog/test_vault_pull.py` (review); the `NO_WAIT` lock probe in `copies/test_copy_order.py` (review); the Codex front loaded in the parent process.

### Phase 5 — Round 5: shared costs first, then the next files of each group  · status: done

#### As-built

Three test files use less AWS CPU, about 28 CPU s together (normalized by control modules, estimate). Each test, subTest case and assertion stays.

- `test_random_reply_claims_and_review_receipts` runs each of its 64 random cases under its own `SHOWRUNNER_STATE_DIR`, so each filing reads only its own List. One shared-List check of identical I2 and I4 replies stays: for each key, `confirmed_exchanges` returns the filed exchange and the review handoff hides the card.
- The gate suite fixtures in `test_gate_suites_mac.py` and `test_gate_targeted.py` omit the unused tool runtime copy.

**Files:**
- `scripts/review_links/test_answer_sources.py` — reply claim and receipt tests, with a fresh List per random case
- `scripts/production/test_gate_suites_mac.py`, `scripts/production/test_gate_targeted.py` — gate suite tests without the unused runtime copy

**Gotchas:**
- A shared-List check must prove each receipt. A compare of reply fields passes a receipt with a wrong destination.
- `style/ledger_test_support.py` `binding_ticket` with `commit --all` skips a new file, and `test_style_ledger_sites` fails.
- Fixture reuse in `production/test_worker.py`, `direct/test_assign_launcher.py`, `herdr/test_turn_end.py` and `build_targets/test_mac_linux.py` gains under 3 CPU s each: their cost is in the code under test.

**Ruled out:** 18 changes under 3 CPU s, reverted; reuse in `style/ledger_test_support.py` (broke a test, gain inside the noise); the queue origin detector lever (resources keeps it); a `copies/copy_guard.py` split; a List row cache in `production/record_store.py` (bob, 04:33 EST: "13-14 CPU s do not justify a new cache and two keys in production code").

### Phase 6 — Build log index: one parse per repeated folder and build command  · status: done

#### As-built

Nothing changed. Two private LRU caches for `folder_name` and `build_keys` in `scripts/buildlog/index.py` gained +2.27 CPU s over 8 modules on AWS (control ratio 0.999), under the 3 CPU s bar. The change is reverted, and `index.py` is the same as before the phase.

**Files:**
- `scripts/buildlog/index.py` — unchanged

**Gotchas:**
- cProfile adds cost to each small call. A profile cut of 21.6 s to 11.2 s became about 1 CPU s on AWS, where `test_mac_report.py` costs 13 CPU s. Size a lever by the AWS module cost first.
- A cache that a `ContextVar` holds for one update loop adds a layer. A bounded `lru_cache` on a private pure function gives the same reuse.

**Ruled out:** LRU caches for `folder_name` and `build_keys` in `scripts/buildlog/index.py` (+2.27 CPU s over 8 modules).

### Phase 7 — Round 6: the next open files by AWS cost  · status: done

#### As-built

Two test fixtures use less AWS CPU, about 10.3 CPU s together (AWS pairs with control ratios near 1.0). One test reads its own behavior review switch. Each test, subTest case and assertion stays.

- The waiting tests copy config, staff and Git files from one class seed. The ETA lock test runs the real command handler in two forked children that contend for the real lock.
- The style plan fixture makes its staff rows, class catalog and copies config once per class. It looks up `PATH` only for formatter names.
- The PR review rerun test writes `behavior_check.conf` with `enabled = true` in a private `CONF_DIR`. A direct `unittest` run had read the checkout file, which has `enabled = false`.

**Files:**
- `scripts/production/test_waiting.py` — class seed, forked ETA lock children (+3.45 CPU s)
- `scripts/style/style_plan_test_support.py` — staff rows, catalog and config once per class (27 users; +6.83 CPU s in a back-to-back pair, control ratio 0.999)
- `scripts/validate_and_push/test_rerun.py` — private behavior review config (isolation fix, no gain claimed)

**Gotchas:**
- A test that a direct `unittest` run fails can pass in the gate, because the gate runner sets config overrides. Read `conf_fixture.py` before you call a local failure a regression.
- A before-run on a slow box gives a control ratio of 0.75 to 0.85, and dividing by it overstates the gain. Pairs at 0.75 and 0.85 gave +13.1 and +15.8 for the style fixture; the back-to-back pair gave +6.83. Count only a pair with a control ratio near 1.0.

**Ruled out:** 9 changes under 3 CPU s, reverted: `direct/test_end_session.py` (+2.62), `hooks/test_scratch_guard.py` (+1.10), `validate_and_push/test_rerun.py` stub `-IS` starts (+0.62), `production/test_gate_default_placement.py` (+0.55), `message/test_repeat_guard.py` (+0.07), `direct/test_review_launcher_trees.py`, `direct/test_assign_claude_workers.py` and `direct/test_simplify_lens.py` (0 or less), `build_hold/build_hold_test_support.py` (−0.96 over 4 users). A product change in `message/repeat_guard.py` `drain` (sync wait, not CPU) and a real-index skip in `style/style_footprint.py` (about 0.04 CPU s) were not built.

### Phase 8 — Round 7: one walk of each parsed file in the source scans  · status: done

#### As-built

The source scan pass walks each parsed file once: about 5.9 CPU s less on AWS (back-to-back pair, control ratio 1.004). Each test and assertion stays.

- `module_nodes(tree)` returns `tuple(ast.walk(tree))` in the same order. A bounded `lru_cache(maxsize=1)` keeps the nodes of the last tree, keyed by the tree's identity.
- Six whole-module walk sites read it: `group_signal_findings`, `file_violations`, `python_tree_mutations`, `tree_stream_fallbacks`, `module_lease_uses` and `module_unheld_readers`. Nested walks of a statement or a function and the selection checks are unchanged.
- `lib/test_claude_launch_scan.py` is unchanged; `natedev-typesafe-l747-r16` changes it.

**Files:**
- `scripts/lib/source_scan_test_support.py` — `module_nodes`
- `scripts/lib/test_source_scans.py` — two walk sites (+5.73 CPU s)
- `scripts/lib/test_process_group.py`, `scripts/lib/test_one_hang_guard.py`, `scripts/lib/test_process_failure.py`, `scripts/lint/test_origin_deletion_guard.py` — one walk site each

**Gotchas:**
- The 120 s direct test limit stops `lib/test_source_scans.py`. It runs only through the AWS pair and `--affected`.
- Parsing the 1,852 scanned files (66.8 MB) is most of the remaining cost of the scan pass.

### Phase 9 — Round 8: the private admission loop wakes on events, not on a 50 ms tick  · status: done

#### As-built

The private admission loop in the test fixture sleeps up to 1.0 s on an idle turn, not 0.05 s. Each test and each assertion stays. The 237 modules that start the loop use about 19.5 CPU s less on AWS (back-to-back pair, 28 controls of 343.65 CPU s, control ratio 1.012).

- `SERVING_POLL_SECONDS` is `1.0`. `run_once` still wakes for each scheduled pass and each socket, eventfd or watch event. `loop_turn` wakes it for a test thread.
- `loop_access` is a `LoopAccess`. Each entry is a new `loop_turn`, so a sleeping loop wakes at once. A per-thread stack pairs each exit with its entry. The loop keeps its `RLock` as `loop_lock`.

**Files:**
- `scripts/build_queue/admission_test_support.py` — `SERVING_POLL_SECONDS`, `LoopAccess` and `loop_lock`. The `loop_access` callers (`production/test_gate_suites_types.py`, `mac_test/test_offload.py`, `mac_test/offload_test_support.py`, `copies/test_copy_order.py`) are unchanged.

**Gotchas:**
- A thread that takes `loop_lock` without a wake waits up to one idle turn: `mac_test/test_offload.py` went from 47.7 s to 82.3 s wall. Every entry goes through `loop_turn`.
- A pair over a large user sum needs controls that scale with it. With 52.5 CPU s of controls against 3050 CPU s of users, a 0.8% control ratio swing moved the normalized gain by about 25 s.

### Phase 10 — Round 9: the Codex hook stub and the interrupted installer start with less work  · status: done

#### As-built

The stub `codex app-server` and the interrupted installer child start with less work. Each test and each assertion stays. The 5 hooks modules that use the stub use about 7.8 CPU s less on AWS (back-to-back pair, 28 controls, control ratio 0.9976). `hooks/test_codex_hooks.py` goes from 77.03 to 69.55 CPU s.

- `STUB` starts with `#!__PYTHON__ -IS` and uses `os.path`, not `pathlib`. Each stub reply, state file write and error is the same.
- `test_codex_hooks.py` uses `STUB` with no `-IS` replace. Its replace anchors match the base source once.
- `INTERRUPTED_REMOVAL` runs the installer with `runpy.run_module("scripts.hooks.codex_hooks", run_name="__main__", alter_sys=True)`. `sys.argv` is the installer arguments.

**Files:**
- `scripts/hooks/test_showrunner_guard.py` — `STUB`, the fake `codex app-server`. Users: `hooks/test_codex_hooks.py`, `test_showrunner_guard_proof.py`, `test_showrunner_guard_writes.py`, `test_hook_dispatch.py`.
- `scripts/hooks/test_codex_hooks.py` — the `STUB` replaces and the interrupted installer driver.

**Gotchas:**
- The gate sets `PYTHONDONTWRITEBYTECODE=1` and compiles each non-test module once. `runpy.run_path` compiles the source again in each child; `runpy.run_module` reads the compiled file.

### Phase 11 — Round 10: the Chrome tests of the review server share one fixture Chrome  · status: done

#### As-built

The ten Chrome tests of `review_links/test_serve.py` share one fixture Chrome in the module. Each test and each assertion stays; the module has 483 tests. The module uses about 12.1 CPU s less on AWS (back-to-back pair, 26 controls of 325 CPU s, control ratio 1.0007): 140.95 to 128.92 CPU s raw.

- `shared_chrome(case: unittest.TestCase) -> Chrome` returns the module's fixture Chrome. It starts the Chrome on first use, and again after the Chrome closed or its group leader exited. It registers `close_test_pages` as a cleanup of `case`. A module cleanup closes the Chrome and removes its folder.
- `close_test_pages` closes extra tabs, clears cookies, cache and storage, and resets history, device metrics and emulated media. Each test server listens on a new port, so each test page has a new origin.
- `Chrome` starts with `shared_browser_environment()`, as `PageChrome` does, because a shared browser outlives the test that starts it.
- A failed command or cleanup goes through `stop_on_error`, which closes the Chrome; the next `shared_chrome` call starts a new one.

**Files:**
- `scripts/review_links/browser_test_support.py` — `Chrome` and `shared_chrome`. Only `test_serve.py` uses `Chrome`.
- `scripts/review_links/test_serve.py` — the ten Chrome tests call `shared_chrome(self)`.

**Gotchas:**
- A test reads `browser.session` after `shared_chrome` returns. The cleanup of the earlier test can open a new fixture tab, so a session saved before the call is stale.

**Ruled out:** a shared Firefox for the version notice tests: three tests patch `Firefox` and check its close and exit watch.

### Phase 12 — Round 11: the statusline counts path loads only the modules it runs  · status: done

#### As-built

A statusline counts child of `assignment.py` loads 335 modules (128 repo modules), not 452 (205). Ten modules load only inside the functions that use them, and no render runs those functions. The statusline text and counts stay the same, and each test and each assertion stays. `statusline/test_statusline.py` uses about 15.1 CPU s less on AWS (back-to-back pair on claude-aws, 20 controls of 201 CPU s, control ratio 1.0022): 77.90 to 62.91 CPU s raw. Each live counts refresh uses about 24% less CPU.

- Deferred edges: `answer_sources` to `review_links.images`; `the_list` and `review_submissions` to `producer_map`; `the_list` to `change_page` and `page_question`; `change_review` to `lib.scratch`, `worktree.worktrees` and `direct.progress_history`; `proposals_table` to `phase_table`; `update_registration` to `production_admission` and `usage.agents_log`.
- `change_review.load_events(event_types, *, record)` is a module-level function that loads `progress_history` when a publication scan runs.
- `the_list` names `change_page`, `review_items` and `review_submissions` in annotations under `TYPE_CHECKING`.
- `CountsPathImportTests.test_the_counts_path_leaves_the_deferred_modules_unloaded` imports the counts path in `python -I` and names each module of `COUNTS_PATH_UNLOADED` that loads.

**Files:**
- `scripts/review_links/answer_sources.py`, `scripts/production/the_list.py`, `scripts/review_links/review_submissions.py`, `scripts/production/change_review.py`, `scripts/production/proposals_table.py`, `scripts/production/update_registration.py` — the deferred imports.
- `scripts/statusline/test_statusline.py` — `COUNTS_PATH_UNLOADED` and `CountsPathImportTests`.

**Gotchas:**
- `test_change_review.py` patches `change_review.load_events`, so the recorder import stays behind that module-level function.
- A new top-level import of a module in `COUNTS_PATH_UNLOADED` on the counts path fails the guard test.

**Ruled out:** deferring `console_text.check`, `message.sessions`, `models_registry` and `unit_config`: other loaded modules import them, and `pane_launch`, `herdr` and `session_staff` use two of them at module level.

### Phase 13 — Round 12: a config fixture merge runs each layer key search once  · status: done

#### As-built

`conf_fixture.config_lines` reads the defaults of its file name, then calls `_config_lines`, one `lru_cache(maxsize=256)` merge. The key holds only strings, the explicit flag and the two module-level readers, so no caller can change a cached input. The merge returns a tuple, and `config_lines` returns a new list on each call. The merge keeps one key for each line in a list, in step with the lines, so each layer key search is one `list.index` scan. The merged lines stay the same: a parity check of the old and new merge on 2490 inputs gives the same lines. Each test and each assertion stays. Nine config-fixture modules use about 4.7 CPU s less on AWS (back-to-back pair on claude-aws, 20 controls of 181 CPU s, control ratio 0.9947): 684.03 to 675.73 CPU s raw.

**Files:**
- `scripts/lib/conf_fixture.py` — `config_lines`, `_config_lines` and `_line_key`.

**Gotchas:**
- `lib/test_conf.py` patches `TEST_CONFIG_DEFAULTS`, so the merge key holds the defaults text, not the file name.
- cProfile showed 10.1 s in `config_lines` for `review_links/test_review_page.py`; AWS shows about 1.3 s. A profile of millions of small calls overstates the AWS gain.

### Phase 14 — Round 13: the live state walker reads names and calls with less work  · status: closed

#### Work Order

**Goal:** `lib/test_live_state_tests.py` (37.02 median AWS CPU s per run) uses less CPU. Each test and each assertion stays. The cost is `test_repository_uses_private_state_or_named_kept_places`: it parses 740 test files, then an AST walker reads each test. In the queued cProfile (165.9 s, 208.8M calls), `dotted` takes 23.9 s (15.9M calls) and `calls_in` takes 43.6 s.

**Spec:**
1. `dotted` walks an attribute chain in a loop: no recursion and no `lstrip`. The text stays the same for each node.
2. `calls_in` reads its cache with one lookup and builds its list without a generator. It does not visit child nodes that hold no call: a name, a constant, a load or store context, or an operator.
3. `TestSource.qualified(name)` does the import lookup of a dotted name. `target` calls it. `value` gives it the dotted key it has, so the key is not computed a second time.
4. The per-test helper analysis stays as it is: its result depends on the frame of each test.

**Files:** `scripts/lib/live_state_tests.py`.

**Workers:** none. The Codex workers have no capacity, so the director does the work as director activities.

**State:** none.

**Constraints from prior phases:**
- builds 12:41 EST: keep the walker as easy to read as now. If the AWS pair is under 3 CPU s, revert and close the lever.
- builds 12:34 EST: after List 845 is on main, builds runs the pair. Send builds the module, the two shas and the controls.

**Acceptance gate:** a parity check of the old and new walker on every node of every repo test file gives the same `dotted`, `target` and `calls_in` results, and the old and new `violations` and `findings` of the repository are the same. The module's 35 tests pass. `basedpyright` on the changed file prints `0 errors, 0 warnings, 0 notes`. An AWS pair (`--targets claude-aws` on both sides, run by builds) on `lib/test_live_state_tests.py` plus 20 controls shows a gain of 3 CPU s or more with a control ratio near 1.0. The Round flow `--affected` run on the tip is green.

#### Result

Closed: the AWS pair gains 0.80 CPU s, under the 3 CPU s bar (before gate-1a51339d97c14fe887ae8acf5cfedd8b 34.35 CPU s, after gate-7026a38a13364c3f93197685c1418452 33.55 CPU s, 20 controls ratio 1.002). The change (1994a0a535) is reverted. The parity check was clean: 959 files, 7,219,539 nodes, the same findings.

**Gotcha:** the cProfile showed about 40 s in `dotted` and `calls_in`; on AWS it was 0.8 s. Small-call walker work in a profile overstates the AWS gain far more than 7 times.

### Phase 15 — Round 14: a failed module reruns only its failed tests (List 887)  · status: done

#### As-built

`module_run.py <start_dir> <pattern> [<class>.<test> ...]` runs only the named tests of the one module that the pattern finds. With no names, it runs the whole module. A name that the module does not have fails the run through the loader. After the parallel pass, `gate.rerun_scope` reads the failed tests (`gate_record.FAILED_STATUSES`: `fail`, `error`, `unexpected_success`) from the first run's module times. When each failure is a `Class.test` row, the rerun request carries `FailedTests(names)`. Otherwise it carries `WHOLE_MODULE`: an import failure (`_FailedTest.<module>`), a fixture row, a module with no readable times and a memory-stopped module rerun whole. A failed test must pass alone. The limit of eight modules, one module at a time and all config keys stay. The record keeps both attempts. A partial rerun writes no CPU or peak record, so the module record keeps the whole first run. In `--affected` run gate-57214877 (748 of 960 modules, green), one failed test of `review_links/test_list_page.py` reran alone in 13.73 s, against 326.41 s for the whole module.

**Files:**
- `scripts/test_times/module_run.py` — the named tests.
- `scripts/production/gate.py` — `rerun_scope`, `WholeModule`, `FailedTests` and `GateJobRequest.tests`.
- `scripts/test_times/gate_record.py` — `FAILED_STATUSES`.
- `scripts/production/test_gate_suites_reruns.py` — the partial and whole-module reruns.
- `docs/as-built/merge-gate-and-test-speed.md` — the rerun scope.

**Gotchas:**
- A partial rerun loads the named tests directly, so the module's `load_tests` does not run.
- A partial rerun reads fewer files than the first attempt. A reader of the reads record joins the reads of all attempts, as `full_run_reads` does.
- A subtest failure records under its parent test, so the parent test reruns.

### Phase 16 — Round 15: test_list_page runs as three modules  · status: done

#### As-built

`review_links/test_list_page.py` runs as three modules, so the last module of each AWS gate ends sooner. The 500 tests and 3154 checks stay, and each test body is the same.
- `list_page_test_support.py` holds `ListPageFixture` (class setup, browsers, all helpers), the module constants and the test order (`load_tests`).
- A test that patches Chrome patches it in `ListPageFixture.__module__`.
- `lib/test_live_state_tests.py` `KEPT_PLACES` and `docs/as-built/staff-accessors.md` name the split modules.
- The AWS pair (c7a.8xlarge) shows 14 s less gate time. The gate keeps all 32 places full, so the module wall sum / 32 is the floor.

**Files:**
- `scripts/review_links/list_page_test_support.py` — the shared fixture, constants and test order
- `scripts/review_links/test_list_page_firefox.py` — 72 tests that start the shared Firefox
- `scripts/review_links/test_list_page_delivery.py` — 68 send, delivery, receipt and Not fixed tests
- `scripts/review_links/test_list_page.py` — the other 360 tests

**Gotchas:**
- A branch that edits the old `test_list_page.py` rejoins by a split of main's file with the current placements kept.

### Phase 17 — List 899: a daily basedpyright run through the queue, and no nightly test run of main  · status: todo

#### Work Order

**Goal:** the nightly run of all test modules on main ends. basedpyright on all of `scripts` runs once a day through the configured queue placement, AWS first by `config/build_targets.conf`.

**Spec:**
1. `copies.py basedpyright` is one more claude_commands verb. It fetches `origin/<branch>` and runs basedpyright over `NIGHTLY_TYPE_DIRS` under the configured placement. It has no placement rule of its own.
2. The AWS box runs the type check itself; today the gate runs AWS type checks on natedev after the box result.
3. Each type error goes to the unit that changed the code; a red goes to sdlc. A red or a failed start sends a message.
4. The 03:00 `claude-nightly` job calls the verb, not `gate.py --nightly`. That is one prepared `/etc/nixos` hand step for nate: a diff of `modules/linux/claude-nightly.nix`, then `rebuild`. The job keeps its name, because the not-run push reads the next run time from `claude-nightly.timer`.
5. The first run assigns the open errors.
6. Order: the tip with the verb keeps `gate.py --nightly` working. nate runs the hand step after that tip is on main. A second small tip then removes `gate.py --nightly` and `nightly_result_modules`. So no 03:00 run calls a removed flag.

**Files:**
- `scripts/copies/copies.py`
- `scripts/copies/test_copies.py`
- `scripts/production/gate.py`
- `scripts/production/test_gate.py`
- `scripts/aws_target/gate_box.py`
- `scripts/aws_target/test_gate_box.py`
- `docs/as-built/merge-gate-and-test-speed.md`

**Workers:** none.

**State:** none.

**Constraints from prior phases:**
- nate 15:33 EST via builds: List 899. nate 16:14 EST: no placement rule of its own; normal configured queue behavior.
- Each new or changed config key goes to builds for nate's go before it is written.
- Phase 20: basedpyright on main's scripts is 0/0 with `reportImportCycles` on (865a6eb8b8). A red on the first daily run is a new regression.

**Acceptance gate:** a fixture run of the verb places through the queue and reports type errors per unit. A red and a failed start each send a message. `basedpyright` 0/0/0 on the changed files. The Round flow `--affected` run on the tip is green.

### Phase 18 — List 929 step e: a pass of the same tree on AWS is reused, with no second AWS run  · status: done

#### As-built
Source: bob's go 18:45 EST Nov 30; builds "go 18" 03:25 EST Dec 2. Main waits until bob brings the rule to nate.

- Record: after a routed AWS run passes and `finalize_gate` finds the checkout clean on the tested tree, `PassedTreeLedger.append_aws_pass` appends one record per attempt (under `passed-trees.lock`, an attempt with a record is skipped). Each selected module needs exactly one execution in `run.executions`, with exit 0 and no stop, restart, memory stop or tripwire. A time limit report, a lost earlier box (`earlier_box_lost`), a named run or a reused run writes no record.
- Fields: the local fields with `host` set to the box host, plus `target: "aws"` and `attempt`. An affected record adds its sorted `modules`. A full record has no `modules`, because its tree fixes the module set.
- A merge gate or `--full` run takes its module list and suites from the tested Git tree (`cloud_gate.request_test_modules`). A listing or ledger error writes no record and keeps the verdict.
- `cloud_gate._complete_outcome` returns an `AwsGateRun` with the attempt and the box host, for new and saved results.
- Reuse: `PassedTreeLedger.reuse_aws` runs for a targeted, non-full, non-named run with an AWS assignment, after selection and before the box. It takes the newest record with the same tree and suites: full, or affected with each selected module. The gate returns before `cloud_gate.route`; the `finally` in `first_step.admitted_run` closes the unused claim. Merge gates, natedev and Mac runs never reuse.
- Output: `tests reused from AWS attempt <attempt> (<time>, full, all modules) for tree <12 characters>`, or `(<time>, affected, <N> modules)`. The gate run record has `selection: reused` and that reason. The Builds page has no gate result row, so the gate log and the run record carry the text.
- Local `reuse()` and `certified_base()` skip records with `target`.
- Review round 1 fixed 4 findings: the full path used the natedev file scan, empty executions certified a pass, 4 refusal rows passed for a second reason, and full records held every module path. Declined: a lost earlier box still blocks the record; a short ledger write and a stop between the checkout check and the append are older or cost-only edges; a full AWS pass certifies its tree like local reuse.
- Tip `testcut-passreuse` 22b6b25f76 (c441b4a127 and a merge of main 85d239befb). Green --affected: 427 of 991 modules, 0 Rerun alone. natedev then wrote the first live AWS record (affected, 427 modules, attempt 641bea143cd2). A second --affected run of the same tip printed the reuse line and started no box.

**Gotchas:**
- natedev's file scan can hold ignored test files that the tested Git tree does not hold. Compare box results with the tree's module list.
- A refusal row must have one cause. A row with a flag and a duplicate execution passes even when the flag check is gone.

### Phase 19 — List 943: remove the old route that ran test files on macOS itself  · status: done

#### As-built

The old macOS test route is gone. Each test run runs on natedev, Linux on the Mac, or AWS.
- Removed files: `scripts/mac_test/mac_gate.py`, `scripts/mac_test/test_mac_gate.py`, `scripts/production/mac_gate_process.py`, `scripts/production/mac_route_test_support.py`, `config/mac_gate_modules.txt`.
- Removed code: `NativeMacGateParent` and the Mac gate re-exports in `gate.py`; `MacGateRoute`, `MacGateCancellation`, `MacGateExclusions` and `MacGateExcludeFileMissing` in `gate_routes.py`; `copies.reconcile_remote_mirrors` with its helpers; the `cleanup-ended` callback in `mac_queue_run.py`.
- Removed config: the key `roots.gate.nates-macbook-pro-2023` in `config/build_folders.conf`.
- Removed tests: 54 (the 46 of `test_mac_gate.py`, 7 Mac child tests in `test_gate_suites_mac.py`, 1 in `test_remote_copies.py`). Tests that also cover natedev, mac-linux, AWS or `mac_queue_run.py` stay without their Mac part.

**Files:**
- `scripts/production/gate.py` — no Mac gate parent
- `scripts/production/gate_routes.py` — no Mac gate route
- `scripts/copies/copies.py` — no remote mirror reconcile
- `scripts/mac_test/mac_queue_run.py` — the Mac route for Rust work

**Gotchas:**
- The Mac route for Rust work stays: `mac_queue_run.py`, Mac claims, `config/mac_gate.conf`.

### Phase 20 — Main's type check is clean: the single errors and the import cycle set  · status: done

#### As-built

basedpyright 1.39.10 on main's scripts reports 0 errors and 0 warnings, with `reportImportCycles` on and no check made weaker.
- The single errors are fixed: the Herdr fake, `vault.project_rule_roots`, the `Pressure` assert, the `merge_lock` imports and an unused keyword parameter.
- Four moves of used code to modules below the cycle remove the cyclic set:
  - The producer clone admission is `producer_creation.admit_clone`. `staff.admit_producer_clone` keeps the staff write. The staff CLI verb runs through `producer_creation.cli_admit_clone`, so the remote protocol is the same as the move and live verbs.
  - The Claude flag parser is in `lib/claude_flags.py`.
  - `codex_thread_host` is in `lib/agent_program.py`.
  - The hold reads are in `hold_registry.py`. The `holds.py` command stays.
- `lib/session_folder.py` ships in the Hana guest and imports `lib/claude_flags.py`. The guest marks that import as not shipped, because the guest does not run `claude_launch`.

**Files:**
- `scripts/agents/producer_creation.py` — the producer clone admission and its CLI verb
- `scripts/lib/claude_flags.py` — the Claude flag parser
- `scripts/lib/agent_program.py` — `codex_thread_host`
- `scripts/production/hold_registry.py` — the hold reads

**Gotchas:**
- basedpyright counts an import inside a function and an import under `TYPE_CHECKING` as cycle edges.
- The whole check needs more node heap than the 2 GB probe cap gives on natedev. Prove it on the Mac.

### Phase 21 — The Firefox test helper waits for a complete Marionette port write  · status: done

#### As-built

`marionette_port(root, process, deadline)` in `browser_test_support.py` waits until `MarionetteActivePort` holds the port text, and returns the port. `Firefox` and `MarionetteFirefox` both use it. The deadline and the exit check stay, and each raises with the Firefox log. A test in `test_browser_test_support` starts with the empty file.

**Files:**
- `scripts/review_links/browser_test_support.py` — `marionette_port`
- `scripts/review_links/test_browser_test_support.py` — the empty-file start test

**Gotchas:**
- Firefox opens `MarionetteActivePort` with `O_CREAT|O_TRUNC` and writes the port in a separate write call. A wait for the file alone reads `''`.

### Phase 22 — Bug: copies.py imports no module that reaches back to it  · status: done

#### As-built
`nightly_run` imports no module that reaches `copies` again, so the cycle of 23 modules through `copies.py` is gone. The phone footer layout (`MESSAGE_MAX`, `SESSION_SOURCE`, `FREE_TEXT`, `sender_name`, `phone_footer` and `phone_message_limit`) is in `scripts/notify/phone_footer.py`, which imports only `scripts.lib.conf`. Each caller imports these names from it, with no `TYPE_CHECKING` import and no `import_module`.

**Files:**
- `scripts/notify/phone_footer.py` — the phone footer layout
- `scripts/notify/pushover.py`, `scripts/production/nightly_run.py`, `scripts/agents/stop_resume.py` — import the layout from `phone_footer`
- `scripts/lib/config_form_exceptions_test_support.py` — the `MESSAGE_MAX` literal exception moves with the name
- `scripts/notify/test_pushover.py`, `scripts/agents/test_stop_resume.py`, `scripts/production/test_gate_suites_types.py` — import from `phone_footer`

**Gotchas:**
- The `copies.py` edge to `nightly_run` stays. The `gate_pin` cycle in the same group is a separate fix of the aws unit.

### Phase 23 — List 643: a design that cuts the cost of tool starts, with a profile of the open 1604 CPU s  · status: done

#### As-built
The design below profiles the full AWS test run and names the levers that cut the CPU of Python process starts. It holds no code. Levers A, B and C are the List 643 phases after it; a forked start server is ruled out.

#### Design — profile and levers (to builds, Dec 1)

**Sources.** Each number comes from AWS gate records that already exist (the gate index), or from 428 saved `module_cost` tables of Nov 29 and Nov 30 (natedev). The design used no new run.

**1. Where the CPU went since Nov 19.** The median of 5 green full AWS runs on each side:

| | Test files | Tests | CPU s |
| --- | ---: | ---: | ---: |
| Nov 19 (16 vCPU) | 867 | 21,690 | 5,595 |
| Dec 1 (32 vCPU) | 978 | 28,988 | 8,962 (`show.py top`: 9,059) |

| Part of the rise | CPU s |
| --- | ---: |
| More tests in 325 old files | about +1,630 |
| 162 new files, less 51 removed files (moves and splits included) | about +690 |
| Fewer tests in 21 old files | about −30 |
| Each test costs more | about +1,090 |
| — of it: the used-read hook of List 780 | +1,094 (pair) |
| Machine size, 16 to 32 vCPU | about +1% (4 near pairs of Nov 17 and 18) |
| Total | +3,368 |

Without the hook, one test costs about the same as on Nov 19. The gap comes from 34% more tests and from the hook.

Largest growers since Nov 19 (CPU s on Nov 19 → now, tests on Nov 19 → now): `review_links/test_serve.py` 6.6 → 155.8 (111 → 511), `review_links/test_review_page.py` 5.7 → 132.3 (118 → 289), `agents/test_shutdown_cli.py` 33.6 → 114.6 (149 → 164), `build_queue/test_memory_feed.py` 24.8 → 104.0 (137 → 299), `production/test_merge_checkpoint_batch.py` 15.1 → 76.8 (8 → 49), `hooks/test_codex_hooks.py` 19.9 → 76.0 (36 → 44), `worktree/test_worktrees.py` 27.6 → 80.1 (11 → 191). New files: `build_targets/test_mac_linux.py` 163.0, `copies/test_copy_order.py` 99.8, `review_links/test_list_page_firefox.py` 76.0.

**2. The rise from 7,258 to 9,059 in one day (bob, 09:19 EST).** Windows: 5 green runs of Nov 30 near 00:00 EST against the 5 newest.

| Part | CPU s |
| --- | ---: |
| The used-read hook (List 780), on main since Dec 1 04:20 EST (69f80df0dd) | +842 to +1,121 (3 pairs) |
| More tests in 179 old files | +250 |
| 28 new files, less 2 removed files | +185 |
| Other slower tests | about +230 to +500 |
| Machine type | 0 |

- Hook pairs: 90d7d0d57b → e8cf2e17ea, where only the 5 hook commits differ (same region, same 958 files and test counts): +1,094, +14%. 3ecd5da3a3 → 5fefca8e62 (same region, 14 minutes apart): +842. f8f0a0354d → e8cf2e17ea (same region, 4 minutes apart): +1,121.
- Machine type: all runs since Nov 28 21:41 EST use c7a.8xlarge or m7a.8xlarge (32 vCPU, one CPU family). The 5 newest runs ran in eu-south-2, where the per-file cost was normal on Nov 30.
- Separate finding: 5 linus merge runs cost 40% to 50% more on each file than other runs of near-same code (d480796165 against a67b35d39a: +2,668, and d480796165 has no commit that a67b35d39a lacks). The cause is the box. The gate record does not name the instance type. These runs are not in the 7,258 or the 9,059 medians. This goes to the owner of List 775 and List 859.

**3. Process starts.** The 428 tables cover 79% of the AWS CPU. They are from before the hook.

| Kind | Starts | CPU per start | Share of module CPU | Scaled to AWS CPU s |
| --- | ---: | ---: | ---: | ---: |
| Python child (a tool or a fixture script) | 19,411 | 99 ms | 38% | about 2,500 |
| The test process itself | — | — | 37% | about 2,730 |
| Browser | 1,329 | 234 ms | 6% | about 430 |
| git | 242,713 | 1.2 ms | 6% | about 460 |
| Shell | 144,912 | 1.4 ms | 4% | about 310 |
| Other programs | 94,925 | 2.7 ms | 5% | about 370 |

A bare Python start costs about 10 ms (1,905 small starts in `hooks/test_hook_dispatch.py`: 21 CPU s). So about 90% of a Python child start is the imports and the work of its tool, not the interpreter start.

| Python child command | AWS CPU s | Starts | ms per start |
| --- | ---: | ---: | ---: |
| small `python3 -c` scripts | 549 | 6,608 | 83 |
| `scripts/direct/verify_helper.py` | 412 | 757 | 544 |
| `scripts/build_queue/admission_client.py` | 167 | 577 | 290 |
| `scripts/lib/models_registry.py` | 80 | 479 | 167 |
| `scripts/mac_test/mac_test.py` | 54 | 270 | 198 |
| `scripts/lib/build_folders.py` | 45 | 284 | 160 |
| `scripts/direct/assign.py` | 42 | 51 | 832 |
| `scripts/direct/pass_record.py` | 39 | 212 | 186 |
| `scripts/production/gate.py` | 35 | 35 | 1,006 |
| `scripts/copies/copies.py` | 26 | 36 | 717 |

`admission_client.py` uses 111 ms of each start for imports (import profile of Nov 29). `verify_helper.py` already runs programs with a top-level `main` inside its own process, so its 544 ms include the work of those programs.

**4. Levers.**

Lever A — the used-read hook (List 780, owner aws, nate's item).
- Cost: +1,094 CPU s in each full AWS run. It also runs in each natedev gate run.
- The hook runs a check for each file open in each test process and each Python child, and each import opens files.
- No code reads the record yet. The record is data for the List 780 test selection, which waits on nate's yes.
- A1: record the used reads in one full run of main each day, and in a run that asks for them. Other runs do not install the hook. Gain: about 1,094 in each other full run. Risk: the selection reads a record up to one day old. The selection keeps each file with no record, and the import rule still finds each importer.
- A2: keep the hook in each run and make it cheaper. Take imports from `sys.modules` at the end, not from each open. Do not walk the frames or read the working folder for each event. Gain: not known before a natedev `module_cost` pair.
- Recommendation: A1. A2 only if List 780 needs a record of each run. A1 changes behavior that nate asked for, so it needs nate's go through bob.
- Tests: no test or assert changes.
- Proof: one AWS pair of one tip with and without the hook, or the next green full run on main against the pair above.

Lever B — lighter imports in the most-started tools.
- Scope: the tools in the table above.
- Change: move an import that one command path uses into that path. Import names for type checks only under `TYPE_CHECKING`. What each tool does stays the same.
- Gain: about 250 to 400 CPU s (estimate: half of the import part of these starts). The same tools also start faster in production (`verify.sh`, the build queue).
- Risk: an import error shows only on its path. Each path keeps its test.
- Proof: an import profile of each tool before and after, for scope. One AWS `gate.py --tests-only --module` pair over the files that start these tools.

Lever C — one real start of each tool in each test file.
- Many tests start the same tool again and again to check one function. One test in each file keeps the real start of each tool (the rule of Nov 29 08:33). The other tests call the tool's `main` in the test process through one shared helper. The helper takes the arguments, environment, folder and input, and gives back the exit code, output and error output.
- Precedent: the List 80 changes of resources (13.8 and 7.83 CPU s), and `verify_helper.py`.
- Gain: about 300 to 500 CPU s over the 20 files with the most Python starts (estimate).
- Risk: a call in the test process can see a mock or a cache of the test. The helper refuses a call while a mock patch is active or another thread runs; that test keeps the real start. Each assert stays.
- Proof: one AWS pair for each batch of files.

Rejected — a forked start server. It saves only the interpreter start (about 10 ms of 99 ms) when it does not load the tools first. When it loads the tools, it has the risks of lever C and more: the parent process changes for process tree checks, a value that a module reads at import gets old, and each caller needs a new process client. It is not simple. Reconsider it only if A to C do not reach the goal.

**5. What A to C give.**
- After A: about 7,970 CPU s.
- After B and C (estimates): about 7,070 to 7,420.
- The goal is 5,597 with 28,988 tests. That is 0.193 CPU s for each test: 38% less than now, and 25% less than on Nov 19 (0.258).
- A to C close about half of the gap of about 3,460 CPU s. The next levers by size: the test process itself (37%: the imports of each test file and its setup), browser starts (one browser for each file; one Firefox process waits on nate), and git fixture repositories.

**6. Order and times (estimates).**
1. A1: the aws unit, after nate's go. About 2 hours of work.
2. B: testcut, Dec 1 to Dec 3.
3. C: testcut, Dec 3 to Dec 5.

List 643 estimate: Dec 5 18:00 EST for A to C (about 7,100 to 7,400 CPU s). For the full goal: Dec 10 18:00 EST, estimate. Basis: about 400 CPU s for each day of lever work after C.

**7. Runs.** Each lever proof is one AWS pair, on bob's order.

### Phase 24 — List 643: the List 780 used-read hook records in one merge gate each day  · status: done

#### As-built

The List 780 used-read hook runs only in AWS merge gate runs before the first green one of each user-zone day. Every other test run skips it and its cost (about 14% of the test CPU).

- `module_run.start_watch` starts the hook only when `RECORD_USED_READS=1`.
- `gate_record.used_reads_due(connection, day_start)` is true until a green, not aborted AWS merge gate run (`cloud-gate`, step `gate`, selection `full`, modules run > 0) has started since `day_start`. `gate.used_reads_due()` reads the report index with the user-zone day start.
- `cloud_gate.prepare_request` sets `record_used_reads` on a `SuiteMode.GATE` request when due. It prints "used reads: this run records them (no green merge gate run yet today)".
- The box `CANDIDATE_GUEST` sets `RECORD_USED_READS=1` for such a request. After its suites it prints "used reads: recorded for N of M modules".
- The `--affected` runs, the natedev runs and the pair runs skip the hook. A run that skips it writes no `used_reads`, so the last recorded day stays the newest record.
- No config key and no flag.
- The AWS pair 1134a25cf7 / 962cb8044c (two boxes) measured 92 CPU s less on the 8 hook-heavy modules, about 40 CPU s after the control normalization.

**Files:**
- `scripts/test_times/module_run.py` — `RECORD_USED_READS` and the `start_watch` switch
- `scripts/test_times/gate_record.py` — `used_reads_due`, the index query
- `scripts/production/gate.py` — `used_reads_due`, the index read
- `scripts/aws_target/cloud_gate.py` — the `record_used_reads` request field and the start line
- `scripts/aws_target/gate_box.py` — the box switch and the count line
- `scripts/test_times/test_used_reads.py`, `test_gate_record.py`, `scripts/aws_target/test_cloud_gate.py`, `test_gate_box.py` — the tests

**Binds later work:**
- The List 780 selection design (aws) states how old a record can be before a run falls back to all tests. The recommendation to aws is 3 days.

**Gotchas:**
- A test of the hook sets `RECORD_USED_READS=1`. Without it `start_watch` returns `NoChildReadWatch` and names no `USED_READS_LOG`.
- The box imports the candidate's own `gate_box.run_guest` and `module_run`, so the switch and the hook come from one tree.

**Ruled out:**
- A switch that turns the hook off until a new yes from nate: the List 780 log holds nate's yes to the measurement.

### Phase 25 — List 643: one shared test helper runs a tool's main in the test process (lever C)  · status: done

#### As-built
A test calls a tool's `main` in the test process and gets the result of a child start, at no start cost.
- `scripts/lib/in_process_test_support.py` has `call_main(main, argv, *, env=None, cwd=None, input=None) -> subprocess.CompletedProcess[str]`. The result equals `subprocess.run([python, *argv], env=env, cwd=cwd, input=input, capture_output=True, text=True)`. `argv` is the child's `sys.argv`: the tool path, then its arguments.
- During the call, `os.environ` is `env` only, `sys.argv` is `argv` and the working folder is `cwd`. `input` is on descriptor 0 and `sys.stdin`. Descriptors 1 and 2 go to private files, so the output of the tool's own children is kept too.
- After the call, the descriptors, `sys.argv`, the environment, the folder, `sys.path`, the umask and the signal handlers are restored.
- The exit code is the int that `main` returns, or 0 for `None`. A `SystemExit` gives its code; a text code goes to the error output with exit 1. Any other exception prints its traceback, with exit 1.
- `CallRefused` is raised while another thread runs, while a `scripts` module is or holds a mock, and when the tool leaves a thread running. Such a test keeps its real start.
- `mac_test/test_mac_queue_run.py` uses `call_main`.

**Files:**
- `scripts/lib/in_process_test_support.py` — `call_main`, `CallRefused`
- `scripts/lib/test_in_process_test_support.py` — its tests
- `scripts/mac_test/test_mac_queue_run.py` — uses `call_main`

**Binds later work:**
- One test in each file keeps the real start of each tool. The other tests may use `call_main`.

**Gotchas:**
- Module-level state of a tool stays between calls in one process. A tool that reads an environment value or a file at import can read the test runner's state.
- The tool's `__main__` block must be `raise SystemExit(main())`, `sys.exit(main())` or `main()`.
- verify.sh, mac_test.sh and the gate start their own Python tools, so `call_main` cannot reach those starts.

### Phase 26 — List 643: lighter tool imports (lever B) and part 3 of the in-process tool calls  · status: done

#### As-built
Two often-started tools import less at start, and six test files start 126 fewer Python processes in each run.
- `scripts/buildlog/record.py` imports `execution_identity`, `parse`, `step_context`, the cargo output names and `treekey` only in the functions that use them (about 10 ms less in each of 209 starts).
- `scripts/copies/copies.py` imports `message.sessions` and `process_table` only in `BusyCopy` (about 19 ms less in each of 122 starts).
- Python starts removed in each run: `hooks/test_hook_dispatch.py` 51 (`call_main` for the fake hooks), `agents/test_detached_runs.py` 66 (sh stand-ins for the supervisor and single commands), `agents/test_agent_exec.py` 4 (sh codex fake), `direct/test_review_launcher.py` 2 (printf for the stub registry write), `production/test_add_unit.py` 2 (in-process CLI), `message/test_send.py` 1 (sh claude fake).
- One test in each file keeps the real start of each tool.

**Files:**
- `scripts/buildlog/record.py`, `scripts/copies/copies.py` — lazy imports
- the six test files above

**Gotchas:**
- `hooks/test_codex_hooks.py`: the fake `codex` is a stateful JSON-RPC server, and the hooks it starts read the environment at import. Its starts stay.
- `direct/test_review_launcher_trees.py`, `_records.py` and `_delivery.py`: each start comes from `review.sh` or the shared stub agent, so only a shared helper change cuts them.
- `direct/test_end_session.py` and `production/test_staff.py` check what real processes do.

**Ruled out:**
- An in-process lint in `style/test_style_sync.py`: it checked the 15 s hang bound only after the verifier's 300 s sleep, a weaker check.
- A lazy import change in `mac_test.py` for its own start: the gain was inside the noise.

### Phase 27 — List 643: lighter imports on the verify.sh helper path (lever B)  · status: done

#### As-built
Each tool on the verify.sh helper path imports a module only in the function that uses it, and names only for types are under `TYPE_CHECKING`. The stored snapshot form is the same: `snapshot_codec` reads type hints and `__module__`, so each encoded class keeps its module.

**AWS gain of phases 25 to 27 together:** about 16.2 CPU s less on the 17 changed modules (pair on c7a.8xlarge in eu-north-1, 3 controls of 117.66 CPU s, control ratio 0.994): 648.50 to 628.71 CPU s raw. No changed module rose.

**Module counts (new `sys.modules` entries, probe of the helper calls):**
- `admission_client place-step`: 42 → 30. `cancel-placement` after it: 2 → 0.
- `build_targets constraints` and `reserve`, template registry: 156 → 99 (with the 57 of the helper load). `targets=mac,natedev` registry: 107 → 87.

**Files:**
- `scripts/build_queue/admission_client.py` — `_query` imports `admission_protocol` and `admission_records` after the wait branch
- `scripts/build_queue/admission_records.py` — `ZoneInfo` under `TYPE_CHECKING`; `state_root` in `family_owner`
- `scripts/buildlog/index.py` — `gate_record` names in `module_read_set_id` and `add_gate_run`
- `scripts/build_targets/build_targets.py` — `mac_linux` and `build_folders` only for an accepted guest step; `hana_placement` only for a Hana control target; `reserve` reads the assignment with `admission_wire`
- `scripts/aws_target/hana_placement_adapter.py` — `HanaUnprovisioned` and `HanaLifecycleUnavailable` from `hana_box`, so `configured_route` does not load it
- `scripts/mac_test/mac_test.py` — `user_zone`, `session_send` and `transfer_bytes` in the functions that use them

**Gotchas:**
- `reserve` with a view, explain or mine reply in its assignment file fails with "invalid admission envelope". Nothing writes such a reply there.

**Ruled out:**
- A small module for the memory config read: place-step uses `admission_records` in `step_request`, `process_start_time` and `_call`, and `step_estimator` imports it at the top, so a split saves no module; a move changes the `__module__` of encoded classes.
- Fewer imports in `step_estimator.py`: the path uses each of its imports.

### Phase 28 — List 643: lighter imports of the other tools, and shared test helpers  · status: done

#### As-built
Six often-started tools load each module only in the function or command path that uses it, and names only for types are under `TYPE_CHECKING`. The review launcher stub agent (`STUB_AGENT_EXEC`) is a bash script. It starts Python only for the `STUB_REVIEW_FINISH_FILE` wait and for a call record with an argument outside printable ASCII.

**AWS gain:** about 23.3 CPU s less on the 18 changed modules (pair on c7a.8xlarge in eu-north-1, 12 controls of 353.50 CPU s, control ratio 0.993): 443.34 to 417.32 CPU s raw. 17 of the 18 modules went down.

**Start costs before this phase (AWS CPU s / starts / ms per start):** `models_registry.py` 80 / 479 / 167; `build_folders.py` 45 / 284 / 160; `assign.py` 42 / 51 / 832; `pass_record.py` 39 / 212 / 186; `gate.py` 35 / 35 / 1,006.

**Module counts (new `sys.modules` entries or `-X importtime` lines, before → after):**
- `models_registry.py`: `shell`, `worker-window`, `changed-rows`, `catalog`, `store` 149 → 121; `cli-tier`, `cli-rows` 149 → 138.
- `build_folders.py`: `run-temp-path` 152 → 134; `stable --path`, `tool`, `unique` 151 → 143; library import 146 → 116.
- `mac_idle_alert.py` library import: 125 → 117.
- `assign.py`: help, argument errors and the live-director refusal 328 → 125; no-worker and start-hold refusals 276 → 216; dispatch paths 276 → 276.
- `pass_record.py`: worker launch `start-pass` 118 → 93; a run with a staffed owner 118 → 104.
- `gate.py`: import 288 → 264; a named `--module` run on natedev 335 → 273; a routed `--tests-only` or `--affected` run 335 → 312.
- Stub agent Python starts: `direct/test_review_launcher_trees.py` 12 → 0, `_records.py` 14 → 3, `_delivery.py` 10 → 3, `_style.py` 13 → 2, `_ux.py` 2 → 0, `test_review_launcher.py` 13 → 0 (from the code).

**Files:**
- `scripts/lib/models_registry.py` — `conf`, `names`, `autocompact` and `failure_detail` in the functions that use them
- `scripts/lib/build_folders.py` — `ctypes`, `json`, `secrets`, `tempfile` and `urlsplit` in the functions that use them
- `scripts/buildlog/mac_idle_alert.py` — `ZoneInfo` under `TYPE_CHECKING`
- `scripts/direct/assign.py` — each function loads its modules; `main` loads `worker_panes` and `quota_state` after argument parsing; the `launch` lock default is `None` (acquire at use)
- `scripts/direct/pass_record.py` — `transcripts`, `session_records`, `conf_reads`, `models_registry` and `remote` in their paths
- `scripts/production/gate.py` — nightly, promote and sweep modules in their routes; `cloud_gate` only in a routed or cloud run
- `scripts/direct/review_launcher_test_support.py` — bash stub agent

**Gotchas:**
- A name that a test patches, or that other code reads through the module, stays a top-level import.
- `build_folders.py` is in `scripts/aws_target/hana_runtime.files`, so a change to its imports needs `test_hana_render.py`.
- Almost every large test module imports `build_folders` and `models_registry`, so few clean AWS pair controls exist. A clean control loads the same modules on both shas, in its test process and in each tool it starts. Of 98 modules of 20 to 110 CPU s, 12 pass: 9 are `direct/test_verify_*`.
- With 3 controls, one 38 CPU s control (`lib/test_live_state_tests.py`) set the ratio to 0.914 and hid the gain. Use 6 or more controls, none over 30% of the control sum.

**Ruled out:**
- Fewer starts in `scripts/production/staff_test_support.py`: `production/test_staff.py` checks real processes, and `call_main` refuses there because `StaffTestCase.machine()` patches `remote` and `process_table` names.

### Phase 29 — List 643: a design that cuts the CPU of the test process itself  · status: done

#### As-built
The design below profiles the test process from existing records and names levers D1, D2 and D3. It holds no code. builds accepted D1 and D2 (12:54 EST Dec 1); D3 waits for bob's order; the first-wave wait went to aws.

#### Design — the test process itself (to builds, Dec 1)

**Sources.** The 5 newest green full AWS runs on 32 vCPUs (8,894 CPU s median sum, 980 modules), the gate index, the saved `module_cost` tables (326 modules, 72% of the AWS CPU), and a static import graph of `scripts`. No new run.

**1. Split of the profiled CPU (AWS-scaled).**
- Child processes: 3,716 s (58%). Python tools 2,249 s, git 478 s (228,708 starts), browsers 416 s, other 309 s, shell 264 s.
- The test process and its forks (`module_run.py`): 2,437 s (38%).
- Fixtures outside tests: 180 s (3%).

**2. The test process before and after its tests.** The AWS gate records the wall time of each module and the sum of its test times.
- After the first wave, a module spends a median 0.7 s outside its tests: interpreter start, imports, `setUpModule` and `setUpClass`. The sum is about 700 s in each full run.
- A test file loads a median 109 repo modules at import (p90 229, max 477). 176 test files load 200 or more.
- The shared support modules that bring the most loads: `staff_test_support` (384 test files × 61 modules), `admission_test_support` (229 × 97), `copies` (367 × 56), `admission_service` (250 × 78), `verify_mac_offload_test_support` (147 × 125), `herdr` (432 × 40), `copies_test_support` (227 × 73), `session_staff` (446 × 37), `pane_record` (392 × 41), `memory_admit` (338 × 43).

**3. The first wave on AWS.** The first 32 modules start together. Each one spends 26 to 30 s outside its tests; on a 16-vCPU box the first 16 spend about 12 s. On natedev the first wave spends 1 to 4 s. The CPU of most of these modules is the natedev CPU × 1.16, the same ratio as later modules, so the time is a wait, not CPU. It costs about 26 s of box time in each AWS run. The cause is not known: a lock that each module start takes, or a cold disk.

**4. Inside the tests.** The test process and its forks spend about 2,200 s inside tests (2,437 s less about 0.7 s for each of the 326 modules). The records do not split this part. The modules with the most test-process CPU: `review_links/test_serve.py` 89 s, `agents/test_shutdown_cli.py` 66, `production/test_worker.py` 58, `build_queue/test_admission_service.py` 52, `production/test_gate.py` 47, `lib/test_source_scans.py` 41, `herdr/test_turn_end.py` 40, `lint/test_sweep.py` 40, `message/test_send.py` 38, `copies/test_copies.py` 37. The top 25 hold about 1,000 s.

**5. Levers.**

Lever D1 — lighter imports in the shared test support.
- The support modules in item 2 import a module only in the function or fixture that uses it, as lever B did for the tools.
- A name that a test patches through the module stays a top-level import.
- Gain: 100 to 200 CPU s, estimate (part of the 700 s outside tests).
- Proof: one AWS pair of the test files that import the changed support modules.

Lever D2 — each git fixture repository is built once.
- The modules with the most git starts: `production/test_merge_checkpoint_batch.py` 14,852, `copies/test_copies.py` 11,771, `production/test_merge_checkpoint.py` 11,417, `agents/test_shutdown_cli.py` 9,905, `build_targets/test_mac_linux.py` 9,856, `production/test_merge_checkpoint_promotion.py` 9,216, `style/test_style_footprint.py` 7,536, `style/test_style_ledger_findings.py` 6,524, `style/test_style_proposals.py` 6,498, `production/test_fast_track.py` 6,295, `worktree/test_worktrees.py` 6,265.
- A fixture builds its repository once in each test process (`setUpClass` or a module cache) and gives each test a copy (`cp -a`). One `git fast-import` call replaces a chain of `git add` and `git commit` calls where a test needs many commits.
- Each test still gets its own repository, with the same commits, refs and config.
- Gain: about half of the 478 s of git CPU, plus the start cost in the test process: 200 to 250 CPU s, estimate.
- Proof: one AWS pair of these modules.

Lever D3 — a profile of the test process inside tests.
- The largest part (item 4) has no split in the records. One queued cProfile run of the top 20 modules by test-process CPU (about 900 AWS s) names the hot functions.
- It is a measure run, so it goes through the queue and only on bob's order. A cProfile share of a function called more than 1M times is an upper bound.
- The levers from this profile come to builds as a new design.

The first-wave wait (item 3) is box time, not CPU. It goes to the owner of the AWS gate runner: one probe of the module start on a box finds the wait.

**6. What D1 and D2 give.** About 300 to 450 CPU s together, estimate. With the List 643 gap of about 3,300 s (8,894 to 5,597), the lever B and C pairs and D3 decide the rest.

**7. Order.** D1 first, then D2. Each is about one day of work by testcut with subagents. D3 waits for bob's order.

### Phase 30 — List 643: lighter imports in the shared test support (lever D1)  · status: done

#### As-built
The shared test support, `copies.py` and `admission_service.py` load a module only in the function or fixture that uses it. Names only for types are under `TYPE_CHECKING`. Tip c34b82d28, sent to builds Dec 1.

**Module counts (`-X importtime` repo modules, before → after):**
- `verify_mac_offload_test_support.py` 137 → 11. The admission, copies, memory, checkout and hold helpers load in the fixture `setUp` or in the helper that uses them.
- `admission_test_support.py` 107 → 94. `mac_test`, `build_hold` and `build_targets` load in `private_provider_evidence`; the two local ones load only for a local provider.
- `admission_service.py` 88 → 84. `SuiteMode` loads in `_read_target_evidence`.
- `copies.py` 64 → 51; `copies_test_support.py` 82 → 62.
- `staff_test_support.py`: `fake_ssh`, `launch`, `process_group` and three test helpers load where they are used.
- All test files: repo module loads 120,494 → 110,887. 590 files load fewer modules. No file loads more.

**Gain:** about 14 s of natedev import CPU in each full run, priced by the baseline self times. About 5 s of it loads again in the `setUp` of 36 fixture test files, so the net is about 9 s. This is below the noise of an AWS pair, so the proof is the module count; builds decides on a pair.

**Files:**
- `scripts/direct/verify_mac_offload_test_support.py`
- `scripts/build_queue/admission_test_support.py`, `scripts/build_queue/admission_service.py`
- `scripts/copies/copies.py`, `scripts/copies/copies_test_support.py`
- `scripts/production/staff_test_support.py`

**Gotchas:**
- `pane_record` and `models_registry` read `HOME` at import. `StaffTestCase.setUp` patches `HOME`, so a first import inside a test binds a fixture path. `pane_launch` and `pane_record` stay at the top of `staff_test_support`, and `session_staff.py` stays as it was (finding F001).
- `TEST_HANG_GUARD_SECS` stays at the top of `verify_mac_offload_test_support.py`: a test patches it.
- `snapshot_codec` reads field annotations with `get_type_hints`, so the annotation names of codec classes stay at the top.
- `copies.py` is in `scripts/aws_target/hana_runtime.files`, so an import change needs `test_hana_render.py`.

**Ruled out:**
- `pane_record.py`, `herdr.py`, `memory_admit.py` and `queue_fixture.py`: each top-level import is used at module level, patched, or re-exported.
- The hub modules `admission_records`, `step_estimator` and `staff` are used at module level (base classes, constants, defaults), so they stay loaded. The phase 29 estimate of 100 to 200 s assumed that they could move.

**Next lever found:** dataclass creation is about half of the import time of the heavy modules (`admission_test_support`: 135 of 275 ms profiled; `admission_records`: 115 dataclasses). Sent to builds as an add-on.

### Phase 31 — List 643: merge_checkpoint makes fewer git calls (lever D2b)  · status: dropped

#### As-built
Dropped by builds (14:54 EST Dec 1): the gain is about 10 AWS CPU s, and the change needs a shared cache across five modules. No tip. The diff stays in the unit director's scratch folder.

**Measured (git calls, one process for each named test, before → after, all OK):**
- `test_merge_checkpoint_batch`: 1874 → 1706, 1519 → 1384, 194 → 180, 179 → 166, 297 → 272. Sum 4063 → 3708 (-8.7%).
- `test_merge_checkpoint`: 332 → 305, 306 → 279.

**Why the gain is small:** most repeats come from about 10 tool runs in one test at the same fixture path. A cache for one tool run only (builds' limit) keeps those repeats, and it must keep them.

**Ruled out:**
- D2 (fixture build-once): the merge_checkpoint family, copies, shutdown_cli and the style modules already build each fixture once in each class. About 5 AWS CPU s (builds, 14:12 EST Dec 1).
- D2b (a run-scoped git cache in `merge_checkpoint`, `main_push_lock`, `change_review`, `session_staff` and `worktree_records`, and a fetch skip that each later ref write clears by hand): about 10 AWS CPU s. Simple ranks before fast.

### Phase 32 — List 643: less dataclass creation at import (lever D4)  · status: dropped

#### As-built
Dropped by builds before code (14:56 EST Dec 1). No tip.

**Measured (natedev, Python 3.13.15, a timer on `dataclasses._process_class`):**
- One dataclass costs about 66 us. `admission_test_support` import: 864 dataclasses, 53 of 120 ms. `merge_checkpoint` import: 1603 dataclasses, 110 of 251 ms.
- The 967 test files create about 828,000 dataclasses at import: about 55 s natedev CPU in each full run. All test-process imports are 185 s; the full AWS run is 8,894 s.
- Of the 66 us: about 42% compiles the generated methods, about 15% is `inspect.signature` for the class `__doc__`, about 8% reads fields.

**Ruled out:**
- A class docstring skips the `__doc__` signature: thousands of edits for about 8 s.
- `eq=False`, `repr=False`, `NamedTuple` and late hub imports change behavior. `slots=True` makes creation slower.
- A fork parent that imports the common modules once (62 to 107 s ceiling): about 1% of the run, and it changes the test runner (builds, 14:56 EST Dec 1).

### Phase 33 — List 1095: linus merge runs can run outside the daily limit  · status: done

#### As-built
Tip 8674524f6 on branch `testcut-l1095` (from origin/main dbad92b372), sent to builds at 16:54 EST Dec 1. Source: nate (bob tab, about 14:37 EST Dec 1): "One other exception can be merge runs for the linus production - they should be allowed to break through the cap also".

- `merge_checkpoint.py` takes `--outside-daily-limit "<words>"` in a single run, a `--batch` run and a `--from-child` hand-off. Each gate.py command of the run's Merge tests gets the flag and the words, so reruns, base checks, batch module probes and bump gates carry them.
- A run whose Merge tests are not gate.py stops before any merge with a refusal. With no flag, each command word stays as it was.
- Only the linus production uses it; that is a showrunner rule, not a code check.
- Proof: `--affected` on AWS, 742 of 981 modules green, about 10 min on the box, with the override under nate's go.

**Gotcha:** a new copies.py submit replaces each waiting run of the same unit, repository and job kind (all test jobs are one kind) that has no grant and no current AWS assignment (`admission_service.py` `_take_place`). A replaced run's wrapper can still append its `exit=` line to a log path that a new submit reuses.

### Phase 34 — List 643: Python child processes for each test module (measurement)  · status: done

#### As-built
No repo change. The counts and scripts are in the unit director's scratch folder. The first result went to builds at 15:30 EST Dec 1; a correction followed.

**Method:** `strace -f` on `execve`, `clone`, `vfork` and `fork`, with each SIGCHLD for the child CPU, on up to 3 named tests of each of 971 modules. Each module count is scaled to its test count. The 7 queue-only modules are not measured.

**Result: upper bounds only.** The first figures (21,740 Python children, 974 s count x start-up, 1,952 s Python child CPU, git 376,641 calls and 2,315 s) are too high. Three errors cause it:
1. The scale by tests / sampled tests also multiplies the starts in class and module set-up.
2. The SIGCHLD CPU of a child includes the descendants that it reaped, so nested processes count two times.
3. The 10 ms tick with the 5 ms correction overstates git calls that use about 1 ms.

**Real starts of the 5 slowest-starting tools (phase 35):** `guest.py` 1 (not 98); `cli_driver.py` 10 (not 35); `receive.py` 3; `notice_fixture.py` 27; `cli_probe_test_support` call 6.

**Gotchas:**
- 16 modules fail when their named tests run directly from a unit worktree: the run folder is under the live build root, and the fixture refuses it (`LiveBuildRootInTest`). They pass in the AWS full runs.
- The `scripts/lib/py` shim version check starts about 745 times, about 5.5 s CPU. It is small.
- From 15:49 EST Dec 1 (builds), each new measure runs with the hook on one AWS box with `gate.py --outside-daily-limit`. Ask builds before each submit.

### Phase 35 — List 643: a design for the 5 slowest-starting tools, and a git call ranking  · status: done

#### As-built
No repo change. The design and the ranking went to builds at 15:51 EST Dec 1. The scripts and outputs are in the unit director's scratch folder. builds accepted no code for the 5 tools and gave no go for the `restore_fixture` template (15:49 EST Dec 1): it is below the bar on AWS.

**5 tools: no code.** Each change is under the 3 CPU s bar of this plan; all 5 together are about 3.5 natedev CPU s.
- `guest.py` (`aws_target/test_cloud_gate.py`): 1 start, the real candidate guest run that the rule keeps. Saving 0.
- `cli_driver.py` (`aws_target/test_real_aws_cli.py`): 10 starts in the aws CLI's own nix Python. The AWS module is 0.9 CPU s. Saving 0.
- `receive.py` (`herdr/test_turn_end.py`): 3 starts, 1.2 s. A sh stand-in for the 2 small payloads saves about 0.75 s.
- `notice_fixture.py` (`message/test_repeat_guard.py`): 27 starts, 5.9 s. The crash runs need the real chain. Draining the 6 ok and queued runs in the test process saves about 1.9 s.
- `cli_probe_test_support` call (`buildlog/test_mac_report.py`): 6 starts, 3.3 s; 2.6 s is CLI work that the tests keep. `call_main` refuses, because `setUpModule` mocks `scripts.agents.shutdown.local_machine`. Saving at most 0.6 s.

**Git ranking method:** the 49 modules with the most git calls in phase 34 (64% of its git calls), 582 sampled tests. A git wrapper on PATH times each call with ms resolution. A hook on `TestCase.run` and `Popen.__init__` joins each call to its test and fixture. Per module: the sampled sum plus the trimmed per-test mean times the tests not sampled, so one heavy test counts once.

**Git result (natedev CPU):** 49 modules: 134,219 calls, 172 s. Whole run: about 210,000 calls and 270 s, about 3% of a full run. By subcommand: `rev-parse` 42,877 calls 43.0 s (1.0 ms a call); `push` 1,598 calls 16.2 s (10.1 ms); `fetch` 2,600 calls 12.8 s (4.9 ms); `commit` 6.6 s; `cat-file` 6.3 s; `worktree` 6.3 s; `diff`, `merge-base`, `add`, `ls-tree` 5.0 to 5.6 s each; `init` 1.6 s. Calls that make a repository: 59 s of 172 s.

**Top 5 fixtures by git CPU, and the template repository answer:**
1. `test_merge_checkpoint_batch.py` `land_batch`: 20.6 s, 16,883 calls from the merge checkpoint code under test. Template: no.
2. `merge_checkpoint_test_support.py` `run_checkpoint`: 13.1 s, 9,633 calls from the code under test. Template: no.
3. `test_fast_track.py` `fast_track`: 5.6 s, 4,926 calls from the code under test. Template: no.
4. `git_test_support.py` `commit_repository`: 4.7 s. 3.6 s is one detached auto maintenance after one large commit in `test_cloud_gate.py`; the gate module CPU (`wait4`) does not count detached work. Template: no.
5. `gate_test_support.py` `restore_fixture`: 4.3 s, 32 git calls in each test set-up. Template: yes, about 3 to 4 s, at the bar.

**Gotchas:**
- Python test fixtures that route product git calls through a test-support runner (`merge_checkpoint_test_support.run`) hide the product call site. Classify set-up and product calls by the fixture, not by the innermost caller.
- The largest git pool is `rev-parse` in the code under test (merge checkpoint and style tools). Fewer calls need a change to that code, not to a fixture.

### Phase 36 — List 643: the remaining levers ranked by AWS CPU  · status: done

#### As-built
No repo change. The ranking went to builds at 16:25 EST Dec 1 (source: builds, 15:49 EST: "rank the remaining levers by AWS CPU, the largest first, and send me the top 3").

**Split of 49 modules (phase 35 hook data against the AWS median of the 5 newest full runs, 1,298 AWS s):** children about 250 natedev s (22%: git 172, Python tools 71, other about 9); the test process and its forks about 870 natedev s (78%). The phase 29 split (58% children) came from `module_cost` tables with the tick error of phase 34.

**Top 3 (estimated AWS saving):**
1. D3, the test process inside tests: one profile on one AWS box, then cuts of its hot spots. Pool about 5,000 to 5,800 AWS s. Estimate 150 to 400 AWS s (a cut of 3 to 7%; the profile-led levers of phases 8 to 11 and 24 gave 6 to 40 AWS s each).
2. `rev-parse` in the merge checkpoint and style code: one call for several refs in one function, with no cache. Pool about 78 AWS s. Estimate 10 to 20 AWS s.
3. `finished_worktrees.py` starts in `worktree/test_worktrees.py`: about 23 starts at 200 to 350 ms. Estimate 5 to 9 AWS s.

**Gotchas:**
- The AWS box sends back only the gate record and one log (boot, gate, timeline). A profile on the box needs a measure branch that writes a short summary of each module into that log.
- The newest full runs have a median of 7,777 AWS s over 980 modules; one run (gate-11fedfb3) has 4,686 s; the median of 5 is robust to it.

### Phase 37 — List 643: the D3 measure branch, a profile of the test process on one AWS box  · status: done

#### As-built
No repo change. Measure branch `testcut-d3profile` ade4f9851 (from origin/main dbad92b372; never merges). Source: builds, 15:56 EST Dec 1; bob's order 16:22 EST; nate's go in the testcut pane.

- `module_run.py` profiles each gate module's test load and run with `cProfile.Profile(time.process_time)` and writes the top 30 by own CPU; `gate.py` `finish_gate_job` prints them with the prefix `profile| ` into the box log.
- Run: eu-north-1, c7a.8xlarge, 20 modules, all green; profile 2,738 s own CPU. The result went to builds at about 17:05 EST Dec 1.
- Largest named lever (L1): `conf_reads.shifted_values` has no cache, and every gate module turns on shift tracing (`module_run.py` line 1165), so each conf read scans each line again. 1.43M calls, 125 s cumulative profiled in 10 of the 20 modules (59 s in `review_links/test_serve`). Estimate 50 to 75 AWS s in those 10 modules.
- Not named: file and path work in stdlib leaves (`_io.open` 1.97M calls, `posix.open` 824K, `unlink` 744K, `realpath` 608K, about 10M pathlib constructions). An own-time summary cannot name their callers.

**Gotchas:**
- cProfile about doubles the CPU, mostly on tiny calls. The share of a function with millions of tiny calls is an upper bound.
- Under the profiler `review_links/test_serve` was red once (a tearDown "Directory not empty" after 524 s) and green on its rerun alone.

### Phase 38 — base red: agents/test_stop_resume load flake  · status: done

#### As-built
Tip afec329bd6 on `testcut-srflake` (from origin/main dbad92b372). Source: builds, 17:07 EST Dec 1 (base red for linus).

- `scripts/agents/test_stop_resume.py`: the two `escalated.wait(5)` calls wait `HOLDER_END_WAIT_SECONDS` (120 s). The bound only stops a test that hangs. The deadline under test stays 0.5 s and the kill grace 0.2 s. Each assert stays.
- Proof: `--affected` on AWS with the override, 740 of 740 modules green; `agents/test_stop_resume.py` 33.6 s. Sent to builds Dec 1.

**Gotchas:**
- Under a load average of 55 to 63 a slow step needs more than 5 s for the deadline to end the holders.

### Phase 39 — List 643: L1, cache the shift marks of a conf text  · status: done

#### As-built
Tip f772847153 on `testcut-l1cache` (from origin/main dbad92b372). Source: builds, 17:07 EST Dec 1.

- `scripts/lib/conf_reads.py`: `shifted_values` has `lru_cache(maxsize=256)`, keyed by the text, and returns a tuple of `ShiftedValue`. The scan is the same.
- `scripts/lib/test_conf.py`: `test_shift_marks_scan_each_text_one_time`.
- Pair on AWS (10 modules, eu-north-1): 741.5 s before, 738.0 s after. Gain 3.5 CPU s (0.5%); 2.6 s in `review_links/test_serve`.
- Proof: `--affected` on AWS with the override, 754 of 754 modules green.

**Gotchas:**
- The phase 37 profile gave 125 cumulative s for `shifted_values`; the real gain is 3.5 s. cProfile overstates functions with millions of tiny calls.

### Phase 40 — List 643: D3b, the callers of the top stdlib leaves  · status: done

#### As-built
No repo change. Measure branch `testcut-d3profile` b4b98fac44 (never merges). Source: builds, 17:07 EST Dec 1.

- `module_run.py` prints "caller|" rows: the top 5 callers of each of the top 8 stdlib leaves, and the repository owner of each leaf.
- Run: eu-north-1, c7a.8xlarge, the same 20 modules; 18 green. `review_links/test_serve` and `review_links/test_list_page_firefox` were red only under the profiler.
- Findings:
  1. The profile overstates in-process CPU by about 3.5x: 2,733 profiled s against 1,571 s for the 20 modules in a normal AWS run.
  2. About 785 of the 1,571 s are in child processes, which cProfile does not see. D3 counted about 68,800 child starts.
  3. `module_run.py` `preserve_child_shift_log.launch` owns the largest share of the leaf calls: each Popen builds the full box PATH list (about 150 entries) and encodes about 118 environment keys.
  4. No in-process tiny-call lever is larger than L1.

### Phase 41 — List 643: D4, the child processes of the 20 profiled modules  · status: done

#### As-built
No repo change. Measure branch `testcut-d3profile` 249999c42a, fixed in 2ac0283e0a (never merges). Source: builds, 17:32 EST Dec 1.

- `module_run.py` `record_children` reaps each child with `os.wait4` and prints "child|" rows: CPU, starts and ms per start by program and by test, and the recorded CPU against all child CPU. The call profile is off.
- Run: eu-north-1, c7a.8xlarge, 20 of 20 modules green. The recorder saw 888.7 of 895.2 s child CPU in 80,677 children; the test processes used 461 s. Children are 66% of the CPU of these modules.
- Top programs: the browser guardian (`python3 -I`, `process_supervisor`) 207 s in 190 starts; git 150 s in 73,455 starts (2.0 ms each); bash 125 s (85 s in the `test_mac_linux` SSH fixture hops); `python3 -c` 71 s; `statusline.sh` 60 s; fork children 52 s (41 s in `test_copy_order`); the codex fake 34 s.
- Next levers sent to builds: D5 (the browser CPU by test), then L2 (the costly browser tests) and L3 (a cheaper codex fake in `test_codex_hooks`).

**Gotchas:**
- The first box run (249999c42a) hung in `production/test_gate.py`. The recorder looked up `os.wait4` at each call, and `test_guest_report_prints_failure_tails_and_pending_modules` patches `os.wait4` to return pid 0, so `Popen.wait` spun with no end. The test also ignores SIGTERM. The fix binds the real `os.wait4` once and makes the lock reentrant.
- A child counts for the test that started it. The browser guardian starts in the first browser test of a module and serves all of them.


### Phase 42 — List 643: D5, the browser CPU by test  · status: done

#### As-built
No repo change. Measure branch `testcut-d3profile` 08c964ca57 (never merges). Source: builds, 18:17 EST Dec 1.

- `module_run.py` `record_children` reads the CPU of each live child's process tree from /proc at each test start and end. It prints the growth by test and child program as "child| live" rows.
- Run: eu-north-1, c7a.8xlarge, 3 of 3 browser modules green. Guardian CPU 169.5 s: `test_list_page` 77.0 s in 2 starts, `test_review_page` 36.6 s in 1 start, `test_serve` 55.9 s in 18 starts.
- No single test is costly. In `test_list_page` the browser uses 0.69 core for the full module time (83.1 s CPU in 120.9 s wall). The top test is 4.9 s.
- builds read D5 at 18:30 EST and gave the go for the L2 measures and the L3 read (phase 43).

### Phase 43 — List 643: L2 and L3 measures, the test_serve.py cut, and two base red flakes  · status: done

#### As-built
Sources: builds, 18:30, 19:14, 19:34, 19:35, 19:38 and 19:39 EST Dec 1. Measure branches `testcut-d3profile` and `testcut-l2serve` are removed.

- L2 `test_list_page` and `test_review_page` (box trace, each fourth test): the CPU is page load and render in each test, about 6.4 pages for each test. There is no idle load (timers 0.24 s, animation frames 0.17 s of 22.9 s traced). No cheap cut; builds chose no page-load cut.
- L2 `test_serve`: each version notice test started its own Firefox, at about 2.6 CPU s for each start. Cut: the tests share one Firefox for the module. The three lifecycle tests check the same three behaviors on the shared Firefox, with an Assertion-Change line each (builds go 19:14). AWS pair, c7a.8xlarge eu-north-1, control `test_review_page`: 130.20 -> 95.33 CPU s; control-scaled gain 29.19 s (22.4 %). Tip `testcut-serveff` 5f8b38e67e, green --affected (738 modules).
- L3 `test_codex_hooks`: 1491 codex fake starts at 22.8 ms (34 s) and 85 installer runs at 340 ms (28.9 s). The cost is the installer design, a new app-server for each step. builds chose no L3 change.
- Temp git flake (`test_verify_nix_shell`, `test_coverage_overlap`): a commit starts detached `git maintenance`, which writes in .git/objects after the commit returns, so the TemporaryDirectory removal fails. `module_run.private_run_roots` adds maintenance.auto=false through GIT_CONFIG_COUNT for every gate module; fixtures that drop the GIT_ variables add `git_test_support.NO_DETACHED_MAINTENANCE`. Tip `testcut-gitflake` 327b1278ba, green --affected (771 modules).
- Sampler flake (`test_invoke_scope`): `process_running` read a reaped zombie as running when the reap fell between its signal check and its stat read. It now returns False for a missing stat file when procfs exists. Tip `testcut-sampler` 2454dc4d57, green --affected (739 modules).

**Gotchas:**
- With `GIT_CONFIG_GLOBAL=/dev/null`, `maintenance.auto` is on. strace shows 1 maintenance process for each commit without the setting, 0 with it.
- `cleanup_old_folders` refuses an environment with GIT_CONFIG_COUNT, so its tests remove the runner setting in setUp.
- `finish-phase` and `start-phase` print "phase table not written: StaffUnreadable" for run owner da82452f; the phase records are written.

### Phase 44 — List 643: history readers skip a removed run owner (StaffUnreadable fix)  · status: done

#### As-built
Sources: builds, 20:11, 20:18 and 21:00 EST Dec 1.

- Cause: since 8bf72b40f9 (11-27), `agents retire` removes an old retired unit's staff row. The run history keeps its `owner_staff_id`. The strict `unit_runs.run_owner` raised StaffUnreadable for the absent row, so the first retired owner (da82452f, the cargo-port "tile" unit, 17 runs) stopped each scan of past runs. Two more owners had no row: fc0ab8f8 (6 runs) and 51607412 (1 run).
- Main bf0d322616 and e1c2023b75 (an sdlc order, 19:12 and 19:25 EST) added `unit_runs.recorded_run_owner` for `plan_history.plan_runs`, project timing and `unit_lookup.read_run_states`. My first tip did the same and conflicted, so it was not sent and is removed.
- `pass_record.staff_directory` still used `run_owner`. `progress_history.events_for_worktrees` calls it, so `merge_checkpoint.merged_checkpoints` and `production_lifecycle.py load --resume` still stopped ("input: failed"). Tip `testcut-staffdir` d86dd8eaaa moves it to `recorded_run_owner`, green --affected (743 modules). builds verified it at linus 21:00 EST.
- No line names a retired owner: it is normal history, not a fault.

**Gotchas:**
- `StaffUnreadable` is an `OSError`. In `load` it was raised outside the session `try`, so it showed as "input: failed".
- A probe of the worktree code must run through the worktree's own `scripts/lib/py`, or it imports the live `~/.claude` modules.

### Phase 45 — List 643: base-red flake fix: the review launcher stub agent copies with a redirection  · status: done

#### As-built
Source: builds 22:59 EST Dec 1 (a linus flake order).

- Fault: `test_broad_lenses_and_retry_keep_the_same_fast_fix_snapshot` failed once with "cp: cannot create regular file ... agent_prompt_received.txt: File exists" and passed alone.
- Cause: the test runs two stub agents in one session at the same time. Phase 28 (53ec1e21d2) changed the stub agent from Python `write_text` to bash `cp`. GNU `cp` opens an absent target with `O_EXCL`, so the second of two parallel copies can fail.
- Fix: the stub agent in `review_launcher_test_support.py` writes `agent_prompt_received.txt` and `prepared_at_dispatch.diff` with `cat -- <source> > <target>`. A redirection truncates and writes, as `write_text` did. A local probe of 300 parallel pairs: `cp` failed 22 times, `cat` 0 times.
- Tip `testcut-promptcopy` eb7084d048, green --affected (310 modules, 0 Rerun alone).

**Gotchas:**
- A bash `cp` to a path that another process can write at the same time is a race. Use a redirection, or copy to a private name and `mv`.

### Phase 46 — List 643: base red: the AWS box drops an inherited RECORD_USED_READS  · status: done

#### As-built
Source: builds 00:52 and 00:55 EST Dec 2 (main c41a1ae367 base red).

- Fault: on AWS, `test_candidate_accepts_the_affected_suite_mode` and `test_candidate_accepts_the_new_suite_mode_values` failed at test_gate_box.py:885 with received-record '1' != ''.
- Cause: the first merge gate of a day records used reads (phase 24, 962cb8044c), so its box process sets `RECORD_USED_READS=1` in `os.environ`. Each test module inherits it. The box code under test only set the variable for a recording request and never removed it, so a test-affected request passed the inherited 1 to the stub.
- Fix (dropped): tip `testcut-recordenv` e5abac38e8 made `gate_box.py` remove `RECORD_USED_READS` when the request does not record. It imported `module_run` in all cases. linus dropped it from bugBF: the stub `module_run.py` in `test_aws_bootstrap_uses_the_candidate_rerun_limit_for_selected_modules` raises on import, so the box errored (builds 01:38 EST Dec 2). Phase 47 replaces it.
- Search: no other test depends on the real day state. The tests of `gate.used_reads_due`, `prompt_ledger.daily_due` and `postmaster._today_counts` set their own day.

### Phase 47 — List 643: base red: the module runner keeps RECORD_USED_READS from the test process  · status: done

#### As-built
Source: builds 01:38 EST Dec 2 (replaces the phase 46 fix).

- Fix: `module_run.main` removes `RECORD_USED_READS` at its start. `start_watch` reads the switch before the fork, so the runner still records the module reads. The test process does not inherit the switch. `gate_box.py` stays as on main: it imports `module_run` only when it records.
- Proof: direct runs through `module_run.py` with the variable unset and set to 1: both test_gate_box functions and the test_cloud_gate bootstrap test pass. On main, the gate_box test fails with 1. `GateModuleRecordTests` passes.
- Tip `testcut-recordrun` 100f682708, green --affected (323 modules, 0 Rerun alone).

**Gotchas:**
- A variable that the gate sets in its own process reaches every test module. Clear a runner switch in the runner, after the runner reads it and before the test code starts.
- A box fixture can put a stub module on the import path. Box code must not import a module that it does not use for the request.

### Phase 48 — List 643: cut 1, the coverage tool children import no gate  · status: done

#### As-built
Source: builds, Dec 2 (the test_times/test_coverage_overlap.py cut).

- Cause: L286 (23eccf45a4) put the `gate.py` and `measurement_gate` imports at the top of `coverage_overlap.py`, so each measurement child imported the gate.
- Fix: `coverage_overlap.main` imports the gate names on the parent path, after the child path returns. `test_coverage_overlap.py` imports `measurement_gate` only in the admission refusal test.
- Tip `testcut-covcut` 0ef0a69e03, green --affected (313 modules). On main as dc3511ee14.
- **AWS gain:** 97.51 to 88.52 CPU s (−9.0) on the module. The local cProfile of one child (1.004 s to 0.229 s) gave an estimate of 60 to 85.
- The other 88 CPU s: each of the 45 tests makes its own fixture checkout. cProfile of one test (natedev, 2.98 s wall): the tool run under coverage about 1.1 s, `copy_runtime` 0.34 s, `commit_repository` 0.32 s, `AdmissionFixture` start 0.29 s. A seed checkout for each class would save about 0.66 s of each test (estimate 15 to 25 AWS s). It waits on builds.

### Phase 49 — List 643: cut 2, test_mac_linux.py guests reuse checkout bytecode  · status: dropped

#### As-built
Source: builds, Dec 2. No change on main.

- Tip `testcut-maclinuxcut` b54454e506 removed the class warm-up process and let the guest bootstrap write bytecode for its first imports only.
- **AWS pair:** 218.89 to 276.96 CPU s (+58, +27%). builds dropped it.
- Cause: the bootstrap turns bytecode writes off again after `gate_box` and `ledger`, and the gate's `PYTHONDONTWRITEBYTECODE=1` holds for the rest of the guest. So each guest compiles the runner's checkout imports from source at each start. The base warm-up compiled all of them into the class cache once. Gate index: 85 guest route tests rose by 0.3 to 2.2 s each, the other 28 tests stayed flat.

**Gotchas:**
- A cProfile of one test function counts the class setup inside that one test. It cannot show a cost that moves from the class setup into each test. Use the AWS pair, or profile the second test of a class.

### Phase 50 — List 643: what one tool start holds, and a design to cut it  · status: done

#### As-built
Source: bob through builds, Dec 2 (items a, b and c). No repo change.

**One start of each most-started tool** (natedev, `-X importtime` and `getrusage`, `PYTHONDONTWRITEBYTECODE=1` after the gate's compile), weighted by AWS starts: 110 ms in all. Interpreter and site 6.3 ms (6%), `scripts/lib/py` and the startup hook 8.0 (7%), stdlib imports 34.3 (31%), repository imports 22.9 (21%), main script compile 16.1 (15%), tool work 22.1 (20%).
- `verify_helper.py` starts in about 100 ms. Its 466 ms per start in the `module_cost` tables is the work of one helper process that serves many requests.
- The startup hook loads in nearly each Python child, also in `python3` starts, through the inherited `PYTHONPATH`. In a fixture copy with no bytecode it costs 18.9 ms, against 5.1 ms in the checkout.
- The largest stdlib item is `dataclasses`, which imports `inspect`, `ast` and `dis`: 10 to 14 ms in each start that loads a repository dataclass module.

**Design (estimates in AWS CPU s for one full run):**
1. Main script from bytecode: `scripts/lib/py` runs a checkout script as its module, so Python loads the gate's compiled bytecode. 45 to 75.
2. Late imports on the tested command path of `build_folders.py`, `mac_test.py`, `models_registry.py` and `admission_client.py`. 10 to 30.
3. A lighter startup hook: 1 to 2 ms of each of about 24,400 starts. 10 to 35. It needs one cProfile of the hook first.
- builds order: late imports, then the verify seed helper, then the main script from bytecode, then the hook profile.

**State of the Dec 1 design (phase 23):** levers A, B and C are done (phases 24 to 28). The AWS pairs of B and C gave 16.2 and 23.3 CPU s, against an estimate of 550 to 900. The design did not cover the main script compile or the startup hook.

### Phase 51 — List 643: cut c step 1, one verify seed helper with class bytecode  · status: dropped

#### As-built
Source: builds 10:49 EST Dec 2 (step 1 only). Tip `testcut-verifyseed-r1` 6a43eb6d95, green --affected (756 modules). No change on main.

- **AWS pair** (builds 12:07 EST, same 148 modules and 2 controls both sides): 2077.94 against 2060.92 CPU s on base b86b18e8de, +17 s. No gain; builds closed it. The estimate was 25 to 35 lower.

- `scripts/lib/helper_tree_test_support.py` adds `FixtureTreeSeed`. It saves the class seed once and restores it at the same path in each test, with the source mtimes kept.
- `FixtureTreeSeed.python_environment` gives the class one bytecode folder (`PYTHONPYCACHEPREFIX`) and drops `PYTHONDONTWRITEBYTECODE`.
- The token wait, lint scope, seeded example and final pass fixtures gain a class bytecode folder. The Mac offload, Mac only, fail closed, doc and hold fixtures keep theirs. `ExampleWorkspaceFixture` and `VerifyRunPlaceTests` keep their own setup, because each test has a different root. `TreeWatchFixture` keeps `PYTHONDONTWRITEBYTECODE`.
- Pair modules: the 148 test modules that use a changed fixture.
- Step 2 (hard links for the helper files) does not start: it needed a gain in this pair.

**Gotchas:**
- CPython checks timestamp bytecode by source size and whole-second mtime. In a shared bytecode folder, a same-size rewrite of an imported source in the same second runs the old code. Give such a rewrite a new mtime second.
- A bytecode prefix moves all bytecode lookups, stdlib too, into the prefix. The first start in each class compiles the stdlib modules that it imports.

### Phase 52 — List 643: L2, late imports on the tested command path  · status: dropped

#### As-built
Source: builds 10:57 EST Dec 2. Tip `testcut-lateimports-r1` 1619a23439, green --affected (764 modules). No change on main.

- **AWS pair** (builds 12:07 EST, same 24 modules and 2 controls both sides): 452.70 against 457.58 CPU s, −4.9 s (1%), inside noise. builds closed it. The estimate was 10 to 30.

- `build_folders.py` imports `git_files`, `atomic_file`, `cargo_target_config`, `process_start`, `gate_state_paths`, `boot_identity` and `path_within` in the functions that use them. `stable --path`: 148 to 134 modules per start, before the main merge.
- `models_registry.py` imports `atomic_file` only on its write paths: 114 to 98 modules for a `shell` read.
- `admission_client.py` imports `process_stat` in `_has_live_ancestor`: 166 to 165 for `code-version`. `place-step` loads it through `admission_records` in any case.
- A `mac_test.py` trial saved about 3 ms per start. It was removed.
- After the main merge, `buildlog.repository` (L1182) imports `git_files` at the top, so `stable --path` loads it again.
- Pair modules: 24 test modules that start the three tools.

**Gotchas:**
- One `-X importtime` start per form gives no usable ms: each after sample read higher than its before sample. Count modules for the scope, and use the AWS pair for the gain.
- A test that patches a name where the code reads it must follow a late import: patch the module attribute (`atomic_file.write_text_atomic`), not the importer's name.

### Phase 53 — List 643: L1, main script from cached bytecode in lib/py  · status: dropped

#### As-built
Source: builds 12:01 EST Dec 2. No change on main.

- The writer loaded the `__main__` script through `SourceFileLoader.get_code`, so a valid gate pyc ran in place of a compile. The native `lib/py` start became `python -c '__import__("sitecustomize").run_native_shim_file()' file <script> ...`.
- Both blind reviewers found readers of `/proc/<pid>/cmdline` that this breaks: `admission_records.run_script` (a queue request loses its staff owner), `memory_feed` (waiting Verify helpers leave memory accounting), `working_set` and `task_cpu` (script names lost). `-x` stopped skipping the first line, and each traceback got launcher frames. Six scripts with exact argument checks needed a by-name exclusion in the shim.
- About 36 non-test modules read process command lines. builds dropped L1: 45 to 75 AWS CPU s does not pay for an argument-list change that each reader must learn.

**Gotchas:**
- Python compiles a `__main__` file from source in each start. The only start forms that use its bytecode are `-m` and a `-c` launcher, and both change the process argument list.
- Running the script inside the startup hook keeps the argument list, but the process must then end by `os._exit`, which skips interpreter shutdown and can lose unflushed file data.

### Phase 54 — List 643: L3, what the startup hook costs in each start  · status: done

#### As-built
Source: builds 10:57 and 12:08 EST Dec 2. No repo change. List 643 step 1 closes with this phase.

- One cProfile per start form (natedev, CPython 3.13): the hook costs 8.2 ms in a checkout `lib/py` start, 8.8 ms in a plain `python3` child, 8.6 ms in a fixture copy with a warm class bytecode folder, 18.8 ms in a fixture copy with no bytecode (11 ms of it compiles the hook), and 9.7 ms in a gate test module.
- Its imports take about half: `collections.abc` 2.3 to 3.1 ms, `importlib.util` 0.9 to 1.3 ms. The hook chain takes 1.5 to 2.4 ms, mostly the Nix hook's `functools` import.
- Candidate cuts, local, with the AWS top bound at 24,400 starts and the local-to-AWS ratio of about 1/6 that L643 found:
  1. Defer `collections.abc`: 1.4 to 1.8 ms per start, 6 to 7 AWS CPU s. A tool that imports `collections` later pays most of it back.
  2. Reuse path checks: 0.15 to 0.35 ms per native start, 1.5 AWS CPU s or less.
  3. Keep a private class bytecode folder for fixture copies: about 10 ms per cold copy start, 0.3 AWS CPU s at 177 copy starts.
  4. Load `select` only with a gate pidfd: 0.38 ms or less at the first loader call, 1.5 AWS CPU s or less.
- The top bound of all four is 9 to 10 AWS CPU s. The payback in cut 1 and the cProfile overhead put the expected gain below it. builds rule 12:08: under 10 closes step 1.

### Phase 55 — builds 13:50 EST Dec 2: a gate controller link into a gone folder counts as cleaned, so the run completes  · status: done

#### As-built
Source: builds 13:50 EST Dec 2. Checkpoint 9e47dacd62 on `testcut-p55`. Tip c1f03ec7ea (join with origin/main 59281ab820) on branch `testcut-p55-r1`.

- Cause: four detached runs stayed `running` from Nov 30. Their links in `$XDG_RUNTIME_DIR/claude-gate-controllers/<slice>/` pointed into test fixture folders that are gone. `GateController.read` raised `FileNotFoundError`, so each reap printed `stop recovery failed` and skipped the run.
- `process_stop._remove_gate_controller_link_if_gone()`: when `os.stat()` of the target folder gives `FileNotFoundError` or `NotADirectoryError`, and no `.unconfirmed` marker protects the link, the link is removed. One stderr line names the link and the folder.
- Any other `OSError` (for example `PermissionError` or `ELOOP`) keeps the link. `stop_gate_controllers` then reports it as before and still stops the readable controllers.
- `_gate_controller_records` applies the rule, so `slice_has_ended`, `slice_ends_by`, `_controller_stop_seconds` and the slice release see a gone link as cleaned. `stop_gate_controllers` also counts a link that becomes gone after the listing as cleaned. A dangling link whose folder exists still fails. `detached_runs.py` has no change.
- Tests: rows in `test_slice_stop_requires_cleanup_of_its_gate_controller` (folder gone, folder present, permission denied) and `test_a_record_its_holder_removed_after_the_listing_has_ended` (folder removed after the listing), and the reap outcome "gone controller folders" in `test_detached_runs.py`.
- Copy proof on private copies of the four records: on the base, all four stay `running`. On the tip, all four finish, queue their completion and leave no links. The `lib/py` shim takes its package root from the working folder, so the proof runs as `env -C <tree> <tree>/scripts/lib/py proof.py --repo <tree> --out <folder>`.
- Review: one blocker (an `OSError` escaped the listing) and one minor (`ELOOP` counted as gone), both repaired in round 1. `--affected` on the join: PASS, 384 of 1005 modules.
- Not this phase: a test registers gate controllers in the live registry while its run inherits `DETACHED_RUN_SLICE`. Sent to builds.

### Phase 56 — base red (builds 15:49 EST Dec 2): one hang budget per offload test, so a stall fails before the 1800 s module limit  · status: active

#### Work Order

**Goal:** the style gate for 06cbbdaf9b killed `mac_test/test_offload_lifecycle.py` at the 1800 s module limit. Each fixture wait took its own 600 s guard, so one test with three waits reached the limit before any test reported a stall. Each offload test gets one budget for all its waits and fails at once with the waiting site and the process tree.

**State:** phase id `offhang`, worktree `/home/natepiano/worktrees/claude/testcut/offhang`. Tip 12163cbc95 (branch `testcut-offhang-r5`, main 37b7860fe7 merged); its `--affected` gate runs.

### Phase 57 — follow-up to Phase 56: the test admission refused its own source in a gate copy and held a test  · status: todo

#### Work Order

**Goal:** a test's fixture admission never refuses the test's own source in a gate copy, and a fixture admission alert reaches a stub, not a loop of failed sends.

**Evidence:** the style gate run for 06cbbdaf9b (Dec 2, 13:37 EST). The kept output of the killed `mac_test/test_offload_lifecycle.py` ends with many lines `memory admission: alert to bob failed: send.py: staff lookup for 'bob': cannot read staff record: ... staff.json`. The only admission alert to bob is the source refusal alert (`admission_service.py` `deliver_source_refusal`). So the fixture admission refused the source and held the command until the module limit.

**Spec:**
1. Find why the fixture admission's source watch refused the source in the gate copy (`/build/claude/style/1`). Read what the source watch checks ("source watch checks N paths") and what changes in a gate copy while tests run.
2. Fix the cause where it lives, in the fixture or in the source watch.
3. A fixture admission sends its alerts to a stub that records them. A failed alert send does not repeat in a tight loop.
4. A failing-first test reproduces the refusal.

**Files:**
- `scripts/build_queue/admission_service.py`
- `scripts/build_queue/admission_test_support.py`
- the matching test modules

**Workers:** fix or implement through `assign.sh`.

**Constraints from prior phases:**
- Phase 56: each offload test has one hang budget, so this stall now fails at 600 s with the process tree. The budget does not remove the cause.
- builds 17:19 EST Dec 2: file this as a follow-up phase after offhang.

**Acceptance gate:** the failing-first test fails on the base and passes on the tip. `basedpyright` 0/0/0 on the changed files. The `--affected` run on the tip is green.

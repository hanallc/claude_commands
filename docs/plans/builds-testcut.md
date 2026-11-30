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

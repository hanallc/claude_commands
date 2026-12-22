# build-speed tests


## Source

2026-10-28 11:16 EDT

i ned you to collect data from these runs on test times - after we get our conclusions on build time - i want to have you focus on improving hana test times - you're really about the whole build/test speed from a mission perspective

2026-10-29 ~12:00 EDT

okay your mission after 5c is to stack rank test speed descending and take the slowest tests and get them to be as fast as feasible until they are no longer the slowest - then repeat this process until we tell you to stop. you are welcome to also look for redundant or superfluous or trivial tests. you are fastest - and you are good at it

2026-10-29 ~13:00 EDT

after you knock off 5c and start looking at the next longest test - it may be that some of thes ARE the next longest. in this or any difficult situation it may be that we need to rethink the tests, or even the design of the system may need improvemetns to make the test faster - just something to know

## Delegation Context

- **Project:** hana workspace: wall time of the hana test suite
- **Project started:** 2026-10-29T09:43:08.021+00:00
- **Stack:** Rust, Bevy 0.19.1, cargo-nextest (`.config/nextest.toml`)
- **Layout:** `crates/hana/tests/` (integration test binaries), `.config/nextest.toml` (test groups and overrides)
- **Key files:** `crates/hana/tests/arrange_glyph/mod.rs` — arrange glyph test fixture; `crates/hana/tests/cable_motion/opened_routes.rs` — opened cabled Screen route tests; `.config/nextest.toml` — the `software-renderer` group
- **Test lanes:** none (test-only changes; the changed suites are the test)
- **Build:** `bash ~/.claude/scripts/direct/verify.sh check hana`
- **Test:** `bash ~/.claude/scripts/direct/verify.sh test hana --filter <name>`
- **Lint:** `bash ~/.claude/scripts/direct/verify.sh lint hana`
- **Invariants:** no timeout is raised; no test loses a check; no test is skipped or ignored.

## Plan

The showrunner ruled on 2026-10-28:
- This worktree is cut from `init/catalyst`.
- 5a and 5b each checkpoint on their own, as soon as their gates pass. They do not wait for the opt-level verdict.
- Each checkpoint notice gives the test time before and after on a quiet natedev, and the peak memory of one test run.
- No timeout is raised.

### Overview

The unit's mission is the whole build and test speed (user, 2026-10-28 11:16 EDT). This phase starts after the build-time verdicts of Phases 1 and 3.

- **Data:** every pass's `<label>.test.log` in `/tmp/claude/unit/fd141bbe-688a-428c-9904-b46856f83e3a/ab/` holds the nextest time of each test in the fixed set (6921 tests), with the timeouts and slow tests marked. The logs are kept until this phase has read them.
- **First step:** rank the tests by time across all passes. Find the 17 tests that reach the 600 s timeout and the slow tail that sets the wall time. Group them by cause, for example GPU or pixel tests, cable routing, or app startup per test.
- **Then:** write the work for each cause as its own phase in this plan, ranked by the wall time it saves, and send that plan to the showrunner.

#### Findings so far

The showrunner moved this analysis forward on 2026-10-28: it reads logs only and runs no cargo, so it runs beside the timed passes. Each pass's log is added as the pass ends. The ranker is `rank.py` in the run folder. It writes `rank.tsv`, with one row per test and one column per pass.

- Warm-up, natedev load 130–170: summed test time 28,302 s, wall time 2,005 s, 17 timeouts.
- A1, quiet held natedev (load 8–15): summed 6,046 s, wall 540 s, 6921 of 6921 passed, 0 timeouts. The five slowest tests are the five `opened_screen()` tests in `opened_routes.rs`, at 202–221 s each. Family shares: arrange_jacks 33%, tool_staging::screen 18%, patch_edit::session 17%, rear_patch_panel 13%.
- The numbers below are from the warm-up.
- The 68 tests that take 60 s or more use 20,775 s, which is 73% of the summed time. The 5,893 tests under 1 s use 1,342 s.

| Family | Tests | Summed s | Share | Over 60 s |
| --- | --- | --- | --- | --- |
| `hana` `selection::arrange_jacks::tests` (file `tests/arrange_glyph/`) | 52 | 9,547 | 34% | 27 |
| `hana` `selection::patch_edit::session` (frame-time cables) | 14 | 3,967 | 14% | 11 |
| `hana` `tool::tool_staging::screen` (file `tests/cable_motion/opened_routes.rs`) | 96 | 3,166 | 11% | 5 |
| `hana` `tool::rear_patch_panel::tests` | 129 | 2,319 | 8% | 4 |
| `hana_origami` | 86 | 806 | 3% | 0 |

16 of the 17 timeouts are in these families. The 17th is `hana_rigging::external_client production_prelude_compiles_without_test_support`, which runs a nested `cargo`.

#### Where the work runs

Code for 5a and 5b is written in the worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, on branch `tool-based-ui-build-speed-tests`. That keeps the tree under the Phase 1 timed passes unchanged. It checkpoints to the showrunner phase by phase; it does not wait for the opt-level verdict. Code goes to Codex workers under `/unit:direct`. Worker builds go through `verify.sh`, which waits during holds. No timeout is raised in any phase.

### Phase 5a: the arrange_glyph renderer lock becomes a nextest test group

**Status:** done 2026-10-29. The lock is gone and `selection::arrange_jacks::tests::` joins the `software-renderer` group (4 at a time). `verify.sh test hana --filter arrange` passed on the Mac: 182 tests in 43.0 s. The before and after times on a held natedev, and the peak memory of one run, are measured in one hold with Phase 5b.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `serialize_drawn_tests()` (`crates/hana/tests/arrange_glyph/mod.rs:74`) locks `$TMPDIR/hana-selection-drag-render-device.lock` and holds it until the test process ends. `scene_for()` calls it for `GlyphChecks::RenderedPixels` scenes. So the rendered arrange tests run one at a time on the whole machine, and the wait counts against each test's 600 s budget.
- **Why the lock exists.** f8c8964e0d (2026-10-12) added it to `tests/selection_drag/mod.rs` with the comment: "Run these full renderers one process at a time, sharing the device budget with the existing drawn-test group." The guarded resource is the memory of full software renderers. That is the budget of the `software-renderer` group in `.config/nextest.toml`, which says that 16 renderers held 28 GiB. Phase 114 (3c0a8f3bc0) removed the renderer and the lock from selection_drag. Phase 107 (9f513a47bc) copied the lock into arrange_glyph.
- **Change.**
  1. Delete `serialize_drawn_tests()`, its `DRAWN_TESTS` static and the call in `scene_for()`.
  2. Add the arrange_glyph tests that build a `RenderedPixels` scene to the `software-renderer` override filter in `.config/nextest.toml`. If those tests have no shared name prefix, the whole `selection::arrange_jacks::tests::` module may join the group: a non-rendered test in the group only waits for a slot.
- **Done when:**
  - The arrange_glyph tests pass under `verify.sh test`.
  - No file lock is left under `crates/hana/tests`.
  - The peak memory of one full test run without the lock is measured and reported. The group limits renderers per run, not per machine.
  - The family's wall and summed times are measured before and after on a quiet, held natedev, with the Phase 1 test step filtered to `test(arrange)`.

#### Work Order

**Goal:** the rendered arrange_glyph tests run as many at a time as the `software-renderer` nextest group allows, instead of one at a time on the whole machine behind a file lock.

**Spec:**
1. In `crates/hana/tests/arrange_glyph/mod.rs`, delete `serialize_drawn_tests()`, its `DRAWN_TESTS` static and its call in `scene_for()`. Remove any import or helper that only they used.
2. In `.config/nextest.toml`, add the arrange_glyph tests that build a `GlyphChecks::RenderedPixels` scene to the `software-renderer` override filter, in the filter's existing style. Find their test names from the test binary that includes this module. If they share no name prefix, add the whole module path (for example `test(/^selection::arrange_jacks::tests::/)`): a test in the group that does not render only waits for a slot.
3. Leave no file lock anywhere under `crates/hana/tests`. Change no test's checks, timeouts or expected values.

**Files:**
- `crates/hana/tests/arrange_glyph/mod.rs` — remove the lock
- `.config/nextest.toml` — the arrange tests join `software-renderer`

**Workers:** 1 writer; the two files form one change.
- `impl` — every file above

**Constraints from prior phases:** init/catalyst 2bbd4c1fba (assembly P2) changed `arrange_glyph/mod.rs` so tests write only in temporary folders; keep that.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter arrange` green.
- `grep -rn "\.lock()" crates/hana/tests` finds no file lock.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.
- The unit director: the family's wall and summed times before and after on a quiet, held natedev (`test(arrange)`), and the peak memory of one full run without the lock.

### Phase 5b: one opened cabled Screen per process

**Status:** done 2026-10-30. The 5 tests are one test, `opened_screen_cables_clear_member_boxes_jack_panels_and_face_text`: it builds the opened Screen once, runs each property with its assertions unchanged, and lists every failed property by name (the mutating property runs last). A deliberate change failed it with the property named. `verify.sh test hana --filter opened` passed on the Mac: 40 tests in 161.1 s, the joined test 158.6 s. The five old tests ran in parallel, so the joined test can raise the wall time while it cuts the summed time; the held natedev measurement with 5a decides it.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In `crates/hana/tests/cable_motion/opened_routes.rs`, 5 tests each call `opened_screen()` (`opened_routes.rs:182`), which builds and opens the same cabled Screen, then check one property. Examples are `opened_screen_cable_spans_stay_outside_member_boxes` and `opened_screen_cable_spans_stay_off_member_jack_panels`. nextest runs each test in its own process, so the setup runs 5 times.
- **Change.** One test builds the scene once and checks every property. It reports one failure line per broken property, and every failure, not only the first. It collects the failures, then fails once with all of them listed. Every property check that the 5 tests make is kept.
- **Then.** Moved to 5c (2026-10-29): the frame-time cable tests now live in `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs`, outside 5b's files. The 5b writer found six wide-scene builders and one close view there.
- **Done when:**
  - The new tests pass under `verify.sh test`, with every property still checked.
  - A changed property makes the test fail with that property named.
  - The time is measured before and after, as in 5a, and the peak memory of one test run is reported.

#### Work Order

**Goal:** the opened cabled Screen in `opened_routes.rs` is built and opened once per test process, not once per property, and every property is still checked.

**Spec:**
1. In `crates/hana/tests/cable_motion/opened_routes.rs`, the tests that call `opened_screen()` are `a_cable_passing_an_open_assembly_member_clears_its_face_text`, `opened_output_power_image_and_monitor_cables_clear_every_drawn_word`, `opened_screen_cable_spans_stay_outside_member_boxes`, `opened_screen_cable_spans_stay_off_member_jack_panels` and `opened_screen_cable_leads_stay_outside_other_members_boxes`. Join them into one test that calls `opened_screen()` once.
2. Each property becomes a function that returns its own failure text. The test runs every property, collects every failure, then fails once with all of them, one line each that names the property. Some of the old tests take `mut scene` and step or change the app: run each property on the state its old test saw. Run the read-only properties first. If a property's changes would alter the state another property needs, put it after that property, or keep it as its own test and say why in a comment.
3. Keep every check, tolerance and expected value. Name the joined test for what it checks.
4. Then read `selection::patch_edit::session::assembly_face_tests::frame_time_assembly::frame_time_cables` (in `crates/hana/src/selection/patch_edit/`). If its tests build the same scene again and again, give them the same change. If not, change nothing there and say so in the summary.

**Files:**
- `crates/hana/tests/cable_motion/opened_routes.rs` — one opened Screen per process
- `crates/hana/src/selection/patch_edit/` — the frame_time_cables tests, only if step 4 applies

**Workers:** 1 writer; one file, plus one module only if step 4 applies. 5a runs beside this phase in the `impl` slot, so this phase's writer is the `test` slot.
- `test` — writer, every file above

**Constraints from prior phases:** none; 5a changes other files.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter opened` green, and `--filter frame_time_cables` green if step 4 changed it.
- A property changed on purpose makes the joined test fail with that property named (the writer checks this once, then removes the change).
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.
- The unit director: time before and after, as in 5a, and the peak memory of one test run.

### Phase 5c: one opened Frame time cable scene per process

**Status:** done 2026-10-30. The 5 wide-scene tests are one test, `open_frame_time_cables_clear_text_and_members_without_jack_reversals_or_pan_reroutes`: it builds the opened scene once, runs each property with its assertions unchanged, and lists every failed property by name (the mutating camera-pan property runs last). The 5b and 5c joined tests share one helper, `test_support/property_checks.rs`, which also collects a property panic before the render fixture's exit hook ends the process. A deliberate change failed the test with the camera-pan property named. `verify.sh test hana --filter frame_time_cables --filter opened_screen_cables_clear_member_boxes` passed: on the Mac, before the final format, Frame time 79.8 s and Screen 137.8 s; on loaded natedev, on the final tree, 121.7 s and 274.9 s. The held natedev measurement with 5a and 5b decides the wall time.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs`, 5 tests each call `open_frame_time_cables()`, which builds the rendered Frame time Assembly, opens it, and steps until every stage cable route settles. Then each checks one property. A sixth, `open_frame_time_cables_close_view_never_pass_behind_a_title`, builds the same scene in the close view; it took 125 s in a full run under load (showrunner, 2026-10-29). nextest runs each test in its own process, so the setup runs 6 times.
- **Change.** As in 5b: one test builds the wide scene once and checks the 5 wide properties, collecting every failure and naming each failed property. The close view stays its own test: cable routes depend on the eye, so it needs its own settled scene.
- **Done when:**
  - The joined test and the close-view test pass under `verify.sh test`, with every property still checked.
  - A changed property makes the joined test fail with that property named.
  - The time is measured before and after, in the held run with 5a and 5b.

#### Work Order

**Goal:** the opened wide Frame time cable scene in `frame_time_cables.rs` is built once per test process, not once per property, and every property is still checked.

**Spec:**
1. The wide-scene tests are `open_frame_time_cables_cross_no_title_or_label_text`, `open_frame_time_cables_never_pass_behind_a_title`, `open_frame_time_cables_never_reverse_within_a_jack_approach`, `open_frame_time_cables_cross_no_other_member_face_or_body` and `open_frame_time_cables_camera_pan_preserves_settled_routes`. Join them into one test that calls `open_frame_time_cables()` once, with the same shape as `opened_screen_cables_clear_member_boxes_jack_panels_and_face_text` in `crates/hana/tests/cable_motion/opened_routes.rs`.
2. Each property becomes a function that returns its own failure text. The test runs every property, collects every failure, then fails once with all of them, one line each that names the property. `open_frame_time_cables_camera_pan_preserves_settled_routes` pans the camera and changes the route budget, so it runs last. Read-only properties take `&OpenFrameTimeCables`.
3. Keep every check, tolerance and expected value. Name the joined test for what it checks.
4. Leave `open_frame_time_cables_close_view_never_pass_behind_a_title`, `cable_behind_a_stage_title_is_blocked_by_its_perspective_shadow` and `a_tilted_stage_title_reserves_only_its_perspective_rays` as they are. The last two build no Frame time scene.
5. Do not change the scene builder or its fixture: startup-unit's phase 60 moves the sibling `frame_time_assembly/mod.rs` fixture to a setup with no GPU. A later phase measures whether these tests can use it.
6. The 5b and 5c joined tests share one property helper in `crates/hana/tests/test_support/property_checks.rs`. It runs a property, turns a panic on the property thread into failure text, records the named one-line failure and fails once at the end. The render fixture's `exit_process_on_panic` hook ends the process before a panic unwinds, so the helper collects panics on the property thread only and keeps the immediate exit on render threads. Neither test keeps its own copy (user rule 2026-10-30: no duplication unless the user approves it).

**Files:**
- `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs` — one opened wide scene per process
- `crates/hana/tests/test_support/property_checks.rs` — new: the shared property helper
- `crates/hana/tests/test_support/mod.rs` — declares it
- `crates/hana/tests/cable_motion/opened_routes.rs` — the 5b joined test uses the shared helper

**Workers:** 1 writer, the `test` slot, which wrote 5b.
- `test` — writer, the files above

**Constraints from prior phases:** 5b's joined test is the pattern. Assertion-Change rulings for the 5 joined tests are supplied in the run folder.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter frame_time_cables` green.
- A property changed on purpose makes the joined test fail with that property named (the writer checks this once, then removes the change).
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.
- The unit director: time before and after, in the held run with 5a and 5b.

### Phase 5d: the two registered tool body tests

**Status:** done 2026-10-31. A measured run showed that settling after each creation took 79% of the creation test (108 of 136 s) and 87% of the pixels test (107 of 124 s): forty 50 ms render updates per kind, 84 kinds. Both tests now use one helper, `settle_created_body` in `rounded_box/registered_bodies.rs`. It steps 200 ms at a time through the same two seconds, then also waits for construction to go idle and for the landing camera to finish. Every kind, view, capture, tolerance and assertion is unchanged, and no test name changed. `verify.sh test hana --filter every_registered_tool_creation_draws_its_body --filter every_registered_tool_body_has_depth_and_edge_contrast` passed on natedev: creation 63.1 s (was 136.3 s in the same-day measured run, 271.1 s in the first baseline), pixels 49.6 s (was 123.8 s and 221.3 s). `verify.sh lint hana` passed with no assertion findings.

**Depends on:** none.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The natedev build log ranks two tests slowest of all since 2026-10-29 (fastest of 4 passing runs each): `every_registered_tool_creation_draws_its_body` 309 s (mean 362 s) in `crates/hana/tests/rounded_box/registered_bodies.rs`, and `every_registered_tool_body_has_depth_and_edge_contrast` 250 s (mean 326 s) in `crates/hana/tests/rounded_box/body_pixels.rs`. Each covers every registered tool kind. Where the time goes is not measured yet.
- **Change.** Measure first, then make both tests as fast as feasible with every check kept: for example, build the shared scene or render setup once per process instead of once per kind, step only the frames each check needs, or check all kinds in one scene. If the fastest fix needs a change outside test code, bring it to the unit director first.
- **Done when:** both tests pass with every assertion kept, and each is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** `every_registered_tool_creation_draws_its_body` and `every_registered_tool_body_has_depth_and_edge_contrast` are as fast as feasible, and every registered tool kind is still checked the same way.

**Spec:**
1. First measure where each test spends its time (per-kind setup, frame steps, readbacks, waits). Write the breakdown in your summary before you change code.
2. Remove the largest costs first. Keep every check, tolerance, expected value and the full set of kinds. Do not skip, ignore, or sample kinds.
3. If the two tests repeat the same setup, they share one helper (user rule 2026-10-30: no duplication unless the user approves it). Reuse what `crates/hana/tests/test_support/` already has before you write new code.
4. Do not edit `crates/hana/tests/rounded_box/mod.rs`: startup-unit phase 60 changes it. If your fix needs a change there or outside `crates/hana/tests/`, stop and report to the unit director with the reason and the measured saving.
5. A joined or restructured test that loses a test name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.

**Files:**
- `crates/hana/tests/rounded_box/registered_bodies.rs` — the creation test
- `crates/hana/tests/rounded_box/body_pixels.rs` — the depth and edge contrast test

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the files above

**Constraints from prior phases:** 5b and 5c joined tests that each built one scene; `test_support/property_checks.rs` is the shared helper for named property failures.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter every_registered_tool_creation_draws_its_body --filter every_registered_tool_body_has_depth_and_edge_contrast` green, with the time of each test before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5e: the dense Screen overview cable stillness test

**Status:** done 2026-10-31. A measured run showed that the point comparison took 282.6 of 300.9 s: 43 cables and 69,952 points every frame, each point checked against every point of its first route. A route that is exactly equal to its first route, with every point finite, now has zero drift without that check; any other route still gets the full nearest-point comparison. The 120 frames, every cable, the 0.0001 m bound (now `MAX_ROUTE_DRIFT_METERS`) and the point-count check are unchanged, and the test name did not change. `verify.sh test hana --filter dense_screen_overview_cables_stay_still_for_120_frames` passed on the Mac in 16.1 s (was 300.9 s). `verify.sh lint hana` passed; its mend made `FrameFit` in `test_support/whole_or_out.rs` `pub(super)`.

**Depends on:** none.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5d, the natedev build log since 2026-10-29 ranks `dense_screen_overview_cables_stay_still_for_120_frames` (`crates/hana/tests/assembly_face/startup_cables.rs`) the slowest test not already joined: fastest of 44 passing runs 119 s, mean 223 s. It opens the cabled Screen once, then steps 120 frames, and on each frame compares every point of every cable with every point of that cable's first route. Where the time goes is not measured yet.
- **Change.** Measure first, then make the test as fast as feasible with its check kept: every cable, every frame of the 120, the same 0.0001 m bound and the same point count.
- **Done when:** the test passes with every assertion kept, and it is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** `dense_screen_overview_cables_stay_still_for_120_frames` is as fast as feasible, and it still proves that no cable moves or changes its point count in the 120 frames after its tools stop.

**Spec:**
1. First measure where the test spends its time (fixture build, stage open, each frame's update, the snapshot and the point comparison). Write the breakdown in your summary before you change code.
2. Remove the largest costs first. Keep the 120 frames, every cable, the 0.0001 m bound and the point-count check. A faster comparison is allowed only when it fails on every route the current one fails on.
3. Reuse what `crates/hana/tests/test_support/` and the assembly fixture already have before you write new code; no duplicated helper (user rule 2026-10-30: no duplication unless the user approves it).
4. Do not edit `crates/hana/tests/assembly_face/mod.rs`: startup-unit phase 60 changes it. If your fix needs a change there or outside `crates/hana/tests/`, stop and report to the unit director with the reason and the measured saving.
5. A restructured test that loses its name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; finish the edit round, then run the test once. After a pass, do not run again until your edits are done. While you edit, use `verify.sh check`. Run lint once, at the phase gate.

**Files:**
- `crates/hana/tests/assembly_face/startup_cables.rs` — the stillness test

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the file above

**Constraints from prior phases:** 5d replaced fixed 50 ms settle frames with a shared helper in `rounded_box/registered_bodies.rs`; 5b and 5c joined tests that each built one scene.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter dense_screen_overview_cables_stay_still_for_120_frames` green, with the time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5f: the opened Screen route and shift-select tests

**Status:** done 2026-11-01. A measured run showed the opening frames cost almost all of each test: in the routes test, its 240 settle frames took 103.3 of 106.9 s, and each property took about 1 s or less. The 240 opening updates now step by `Time<Virtual>::max_delta`, and the 1/60 s clock (now `ROUTE_FRAME_SECONDS`) returns before the glide check and every property. No check samples a pose during the opening. Every frame count (now `OPEN_SETTLE_FRAMES` and `PASSING_CABLE_FRAMES`), property and bound is unchanged, and no test was renamed. `verify.sh test hana --filter opened_screen_cables_clear_member_boxes_jack_panels_and_face_text --filter open_screen_shift_adds` passed on natedev: routes 12.9 s (was 106.9 s). The same clock change made the two shift-select tests slower (103 s to 499 s; their first update after the open took 66 s and 551 s, cause not located), so `movable_selection.rs` is unchanged; they stay at about 107 s, as the next round's target. `verify.sh lint hana` passed with cargo-mend 0.22.3 (the installed mend failed with E0514 on rustc 1.99.1); its fmt wrapped one line.

**Depends on:** none.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The frame time info panel pixel pair, ranked next after 5e, is no longer slow: under new names it passes in 5–10 s at its fastest. The natedev build log since 2026-10-31 now ranks three tests slowest, by fastest pass: `opened_screen_cables_clear_member_boxes_jack_panels_and_face_text` (`crates/hana/tests/cable_motion/opened_routes.rs`) 123 s, and `open_screen_shift_adds_its_nested_look_without_selecting_the_screen` and `open_screen_shift_adds_only_its_member` (`crates/hana/tests/assembly_face/movable_selection.rs`) 115 s and 113 s. All three open the Screen assembly. The routes test then checks five route properties, and the last of them steps 120 frames. Where the time goes is not measured yet.
- **Change.** Measure first, then make the three tests as fast as feasible, with every property and assertion kept.
- **Done when:** the three tests pass with every assertion kept, and each is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** the three opened Screen tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. First measure where each test spends its time: scene build, Screen open, settle frames, each property check, and the 120-frame passing-cable step. Write the breakdown in your summary before you change code. If the Screen open is the shared cost, say so; one fix may serve all three tests.
2. Remove the largest costs first. Keep every property, every bound and every frame count. A faster check is allowed only when it fails on every scene the current check fails on.
3. Reuse what `crates/hana/tests/test_support/` and the existing Screen fixtures already have before you write new code; no duplicated helper (user rule 2026-10-30: no duplication unless the user approves it). Name each tuning value once; no bare literals (user rule 2026-10-31: no hard-coded configuration).
4. Other phases hold these files, and the showrunner ruled that 5f claims them with `--defer`. If your fix needs a file not listed below, stop and report to the unit director with the path, the reason and the measured saving.
5. A restructured test that loses its name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; finish the edit round, then run the tests once. After a pass, do not run again until your edits are done. While you edit, use `verify.sh check`. Run lint once, at the phase gate.

**Files:**
- `crates/hana/tests/cable_motion/opened_routes.rs` — the routes test
- `crates/hana/tests/assembly_face/movable_selection.rs` — the two shift-select tests

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the files above

**Constraints from prior phases:** 5b made one opened cabled Screen per process for the routes properties; 5e showed that an all-pairs point comparison can cost most of a test.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter opened_screen_cables_clear_member_boxes_jack_panels_and_face_text --filter open_screen_shift_adds` green, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5g: the two opened Screen shift-select tests

**Depends on:** 5f.

**Status:** Done. The search in `editor_camera.rs` now takes each face's projection once per orbit and radius (`FocusFace`, `FocusFacing`, from P74 checkpoint `1dbe6b2df0`, line for line) and reuses it for every candidate offset; the final whole/out check is unchanged. `open_screen_shift_adds_only_its_member` went from 107.6 s to 4.5 s and the nested-Look test from 107.7 s to 4.6 s (gate run 20261101T164009: 1207 camera, framing, select-on-spawn, home and shift tests passed with no assertion edits, three P74 search tests included). Lint passed with mend 0.22.3. The 5gr review repair (7af817ac92) made the pre-filter keep every candidate inside a rounding margin, so the exact resolver judges each f32 boundary view; two regression tests hold the reviewers' cases. A release timing (one before try, five after) did not prove the search causes the release creation stall; that is filed as the proposal issue `creating a look stalls a release frame`.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5f, `open_screen_shift_adds_only_its_member` and `open_screen_shift_adds_its_nested_look_without_selecting_the_screen` (`crates/hana/tests/assembly_face/movable_selection.rs`) are the slowest tests: about 107 s each on natedev. 5f measured that their 60 opening frames after `assembly_fixture()` take 102–103 s, and the shift clicks and checks under 1 s. Stepping those frames by `Time<Virtual>::max_delta` made the first update after the open take 66 s and 551 s. The profile (run 20261101T125526) found the cost: about 104 s is one creation-framing search in the editor camera, `smallest_resolving_focus` in `crates/hana/src/camera/editor_camera.rs`, which projects every face corner again for each candidate offset.
- **Change.** Profile the opening frames to name the system that costs the time, then make both tests as fast as feasible with every assertion kept.
- **Done when:** both tests pass with every assertion kept, and each is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** the two Screen shift-select tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Profile the 60 opening frames of one test with `perf` on the built test binary, and name the systems and functions that take the time. Write the profile summary in your summary before you change code.
2. Remove the largest costs first. Keep every frame count, click and assertion. A faster setup is allowed only when each test still proves the same selection result.
3. Reuse what `crates/hana/tests/test_support/` and the existing fixtures already have before you write new code; no duplicated helper (user rule 2026-10-30: no duplication unless the user approves it). Name each tuning value once; no bare literals (user rule 2026-10-31: no hard-coded configuration).
4. If the cost is in a production system and the fix belongs there, stop and report to the unit director with the system, the profile and the measured saving: a system design change goes to the showrunner first.
5. A restructured test that loses its name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Showrunner ruling (2026-11-01): fix the search in `editor_camera.rs` by lifting `FocusFace` and `FocusFacing` from geometry-material's P74 checkpoint `1dbe6b2df0`, not its tip. Keep those names. Lift only the part that keeps the same candidate order, nearest-focus choice, whole/out result and failure behaviour; leave out P74's back-face change. Write no other projection cache. The existing framing tests pass with no assertion edits. If the search does not separate from the back-face change, or does not remove the cost, stop and report before writing more.
7. Time the creation-framing search on tool creation in a release build, before and after. The showrunner moved this out of the gate (2026-11-01): the lift lands without it, and the number follows as its own step.
8. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; finish the edit round, then run the tests once. After a pass, do not run again until your edits are done. While you edit, use `verify.sh check`. Run lint once, at the phase gate.

**Files:**
- `crates/hana/tests/assembly_face/movable_selection.rs` — the two shift-select tests
- `crates/hana/src/camera/editor_camera.rs` — the creation-framing search

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the files above

**Constraints from prior phases:** 5f showed the max-step clock is unsafe for this fixture; do not retry it without a profile that explains the stall.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter open_screen_shift_adds --filter camera --filter frame --filter select_on_spawn --filter home` green with no assertion edits, with each shift test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5h: the registered-kind cable size test

**Depends on:** 5gr.

**Status:** Done. A timing measurement (perf lost its callers) found 4181 frames in 1384 settle calls, 3 frames in 97.9% of them and never the 120 cap, with frame time rising from 4.3 ms for the first ten kinds to 18.5 ms for the last ten as finished kinds stayed in the world. The test now deletes each finished kind's assembly roots through `delete_assembly_roots` and clears its cached cable sources before the next kind; the 120-frame and 3-sample settle values have names. It went from 50.96 s to 27.43 s in the same cable gate (run 20261101T181750, 295 passed, no assertion edits). A query-only change had no gain and was reverted.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5g, `cable_keeps_tool_size_for_every_registered_kind_and_input` (`crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`) is the slowest test: 61.9 s on natedev (rank run 20261101T170632). It creates every registered tool kind in one app, plugs and unplugs a cable at each input, and waits up to 120 frames for three equal samples after each step. Every tool stays in the world, and each wait scans every entity on each frame. Where the time goes is not measured.
- **Change.** Profile the test, then make it as fast as feasible with every assertion kept.
- **Done when:** the test passes with every assertion kept, and is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** the registered-kind cable size test is as fast as feasible, and still proves that no registered tool kind changes size or pose when a cable plugs or unplugs at any input.

**Spec:**
1. Profile the test with `perf` on the built test binary (as in 5g), and name the systems and functions that take the time, and how the time divides between creation, settling and the cable transitions. Write the profile summary in your summary before you change code.
2. Remove the largest costs first. Keep every kind, every input, both transitions per input, the three-equal-sample settle rule and every assertion. A faster setup is allowed only when the test still proves the same result for every kind and input.
3. Reuse what `crates/hana/tests/test_support/` and the existing fixtures already have before you write new code; no duplicated helper (user rule 2026-10-30: no duplication unless the user approves it). Name each tuning value once; no bare literals (user rule 2026-10-31: no hard-coded configuration).
4. If the cost is in a production system and the fix belongs there, stop and report to the unit director with the system, the profile and the measured saving: a system design change goes to the showrunner first.
5. A split or restructured test that loses its name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; finish the edit round, then run the tests once. After a pass, do not run again until your edits are done. While you edit, use `verify.sh check`. Run lint once, at the phase gate.

**Files:**
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs` — the test

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the file above

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter cable` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5i: the repair-three effect add-row pixel test

**Depends on:** 5h.

**Status:** Done. A timing measurement found 8378 frames and 596 captures, with 30.2 s of 62.0 s in capture readback, about 56 frames and 4 captures per decimal row, and frame time rising from 4.4 ms to 8.6 ms as finished tools stayed in the world. The Phase 7 reference step now ends its fixed waits at widget readiness and the existing `RetainedRowCapture::settled` stability, and each finished tool is deleted through `delete_assembly_roots` after its row checks; every tool, row, capture and assertion stays. It went from 64.4 s alone to 35.0 s in the gate (run 20261101T185446, 147 passed, no assertion edits). The contract review's comment nit (name the capture constructs) was applied after lint as a comment-only edit.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5h, `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` (`crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`) is the slowest test: 54.7 s on natedev (rank run 20261101T170632). It spawns Material, every standalone effect, Transform and LFO in one drawn app, and checks every decimal add row on each. Each tool stays in the world after its checks, the same shape that made frame time grow with tool count in 5h. Where the time goes is not measured.
- **Change.** Measure where the time goes, then make the test as fast as feasible with every assertion kept.
- **Done when:** the test passes with every assertion kept, and is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** the repair-three add-row pixel test is as fast as feasible, and still proves, for Material, every standalone effect, Transform and LFO, that every decimal add row keeps its visible fill and one body size.

**Spec:**
1. Measure first. Use a timing measurement in the test (frames stepped, frame time for the first tools against the last, time per tool, time in pixel capture), as in 5h; perf on the built test binary only if its callers resolve. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every tool, every decimal row, every pixel check and every assertion. A faster setup is allowed only when the test still proves the same result for every tool and row.
3. Reuse what `crates/hana/tests/test_support/` and the existing fixtures already have before you write new code; no duplicated helper (user rule 2026-10-30: no duplication unless the user approves it). Name each tuning value once; no bare literals (user rule 2026-10-31: no hard-coded configuration).
4. If the cost is in a production system and the fix belongs there, stop and report to the unit director with the system and the numbers: a system design change goes to the showrunner first.
5. A split or restructured test that loses its name needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; finish the edit round, then run the tests once. After a pass, do not run again until your edits are done. While you edit, use `verify.sh check`. Run lint once, at the phase gate.

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs` — the test

**Workers:** 1 writer, the `test` slot.
- `test` — writer, the file above

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter repair_three --filter add_row --filter rear_jack` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5k: the paused-drag release comparison test

**Depends on:** 5i.

**Status:** Done. A timing measurement found two slow frames, both cable route solves: the 10000 m wall closes the passage, and each solve searches up to 250000 cells over eight coarsenings with no deadline. The release cable now sets `DrapedCurve::with_max_search_cells` to `DRAG_RELEASE_SEARCH_CELL_LIMIT` (one cell), so the closed-passage detour search ends at once; the authorized crossing, pointer steps, pause, release comparison and every assertion stay. It went from 51.8 s alone to 0.337 s in the gate (run 20261102T053247, 32 passed, no assertion edits). The contract review's two style nits (constant at the module top, comment names the control) were applied after lint and gated again (run 20261102T055841, 32 passed). The router's unbounded solve cost in the app went to the showrunner for cables-unit.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5i, `followup31_selection_pointer_release_compares_once_after_a_paused_drag` (`crates/hana/tests/selection_drag/mod.rs`, a unit test of `selection::entity::selection_drag`) is the slowest left on the list: 50.4 s on natedev (rank run 20261101T170632). It steps only a few frames, so the time is in its setup (`route_release_scene`, `drag_app_for(DragFixtureTools::CableRouting)`), the cable route solves, or the rank run's load. Where the time goes is not measured.
- **Change.** Measure where the time goes, then make the test as fast as feasible with every assertion kept.
- **Done when:** the test passes with every assertion kept, and is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** the paused-drag release test is as fast as feasible, and still proves that a paused drag runs no comparison solve, that release sends one drag-end signal and publishes one solve with a route clear of the wall, and that idle frames repeat nothing.

**Spec:**
1. Measure first: the test's time alone, then a temporary timing measurement (setup, each frame, the release solve). Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A faster setup is allowed only when the test still proves the same result.
3. Reuse what the module and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system (for example the cable router, which cables-unit owns), stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; use `verify.sh check` while editing; lint once at the gate.

**Files:**
- `crates/hana/tests/selection_drag/mod.rs` — the test and its fixture

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter selection_drag` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5l: the two Frame time cable tests

**Depends on:** 5k.

**Status:** Done 2026-11-03, no test change. The cables stall fix (aa6a574212, on init/catalyst as f08b2f99cf) bounds the cable solves during the Assembly open. On natedev, with the two tests alone, the close view test went from more than 49.5 s to 7.6 s, and the wide test from more than 48.8 s to 9.1 s (runs 20261102T061220 and 20261103T010840; the before numbers are the open stage only). On 2026-11-02 the phase was parked: a timing measurement on the Mac put 30.0 s of each 35.5 s open in cable route solves, in app code that cables-unit owns.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5k, the two tests in `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs` are the slowest left on the list: `open_frame_time_cables_clear_text_and_members_without_jack_reversals_or_pan_reroutes` 49.9 s and `open_frame_time_cables_close_view_never_pass_behind_a_title` 48.0 s on natedev (rank run 20261101T170632). Since 5c each test builds its opened scene once. Where the time goes (scene build, open, cable route settle, each property) is not measured.
- **Change.** Measure where the time goes in both tests, then make them as fast as feasible with every assertion kept.
- **Done when:** both tests pass with every assertion kept, and each is measurably faster under `verify.sh test`.

#### Work Order

**Goal:** both Frame time cable tests are as fast as feasible, and still prove every property they check now: clear text and member boxes, no jack reversals, no pan reroutes, and no close-view cable behind a title.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement (scene build, open, route settle, each property). Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A faster setup is allowed only when the test still proves the same result.
3. Reuse what the module and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system (for example the cable router, which cables-unit owns), stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; use `verify.sh check` while editing; lint once at the gate.

**Files:**
- `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs` — the two tests and their fixture

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter frame_time_cables --filter cable` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5m: the registered-kind cable size test on the Mac

**Depends on:** 5h.

**Status:** Done. Alone on the Mac the test took 47.4 s (run 20261102T065625); the 451 s was contention in the 235-test run. A timing measurement found 100 kinds, 4181 frames at a mean 20.6 ms and 1384 settle calls (3 or 4 frames each, never the cap), and no cable solves; each frame is the full app update. Before each input the test now reuses `history.unplugged`, the settled observation of the previous unplug, when the cable source already exists; a new source still gets a fresh settle, each plug and unplug still waits for three equal samples, and the spawn baseline stays separate. This removes 236 settle calls and about 708 frames. It went from 47.4 s to 22.5 s alone on the Mac (run 20261102T074714); the cable gate passed 295 of 295 (run 20261102T071815), with no assertion edits. The frame time itself is app code and stays as it is.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** verify.sh now runs tests on the Mac first. In rank run 20261102T063148 (Mac, 235 tests), `cable_keeps_tool_size_for_every_registered_kind_and_input` (`crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`) took 451.3 s, the slowest by far; the next was 168.9 s. 5h took it to 27.4 s on natedev. Other tests in that run were 3 to 4 times their natedev time; this one was 16 times. Whether that is the test alone or contention in the full run is not measured.
- **Change.** Measure the test alone on the Mac and where its time goes there, then make it as fast as feasible with every assertion kept.
- **Done when:** the test passes with every assertion kept, and is measurably faster on the Mac under `verify.sh test`.

#### Work Order

**Goal:** the registered-kind cable size test is as fast as feasible on the Mac, and still proves that every registered tool kind keeps its size when a cable plugs into and leaves each input.

**Spec:**
1. Measure first: the test's time alone on the Mac, then a temporary timing measurement (per kind, settle calls, frames, cable solves). Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A faster setup is allowed only when the test still proves the same result.
3. Reuse what the module and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system (for example the cable router, which cables-unit owns), stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; use `verify.sh check` while editing; lint once at the gate.

**Files:**
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs` — the test and its fixture

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter cable_keeps_tool_size --filter cable` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5n: the placement disk framing and landing tests

**Depends on:** 5m.

**Status:** Done. A timing measurement on the Mac (run 20261102T080513) found 3328 updates per run of the shared setup `mixed_rows_after_direct_orbit_change`: ten rest waits of 200 updates took 31.7 s, ten Adds of 80 updates took 19.6 s, and the geometry checks took under 0.003 s. The fixture steps 10 ms per update. The new `settle_mixed_landing` helper steps `MIXED_LANDING_FRAME_STEP` (50 ms) for the 3 s Home wait and the 2 s rest waits, then restores the previous `TimeUpdateStrategy`. Each wait keeps its elapsed time, each Add keeps its 80 updates, and the run now has 1328 updates. On the Mac, five oblique Adds centre went from 72.9 s to 33.4 s and Shape last from 73.5 s to 33.0 s in the 113-test gate (run 20261102T081214). In a 9-test run they took 49.3 s and 32.7 s (run 20261102T091809). The gate also passed 113 of 113 on natedev after a cast-only lint fix (run 20261102T084713), with no assertion edits.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 20261102T063148 (Mac, 235 tests), two tests in `crates/hana/tests/placement_disk/landing_geometry.rs` are among the slowest: `placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view` 118.3 s and `placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views` 102.8 s. Alone on the Mac they take 72.9 s and 73.5 s (run 20261102T080103). Three `framing_run.rs` tests from the same rank run take 8 to 16 s alone, so their rank times were contention and they leave this phase. The showrunner cleared `landing_geometry.rs` (demo-unit has no edits there).
- **Change.** Measure each test alone and where its time goes, then make them as fast as feasible with every assertion kept. Change test setup only.
- **Done when:** each test passes with every assertion kept, and is measurably faster alone under `verify.sh test`.

#### Work Order

**Goal:** the two `landing_geometry.rs` tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement (setup, each add, waits, framing settle). Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A wait that the test's claim needs (for example "two seconds apart") stays as the claim states it.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/placement_disk/landing_geometry.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5o: the two registered tool body tests on the Mac

**Depends on:** 5n.

**Status:** Done. A timing measurement on the Mac (run 20261102T093921) found, over 84 kinds per test: settle 42.4 s and 38.6 s (1008 updates at 200 ms), view checks 12.5 s (672 updates) and deletion about 5.9 s (336 updates). A one-update 2 s settle was rejected: clock divider, math and on/off then had no body, because `reconcile_rear_patch_panels` builds their rear patch panel one reconciliation late, and construction Idle plus camera completion do not prove that the panel exists. The settle keeps its 200 ms step, now the named `BODY_SETTLE_FRAME_DURATION`. Each view check and each deletion now steps one update instead of four: `CheckVisibility` refreshes `VisibleEntities` in the same update as the transform change, and `flush` commits the deletion before the cleanup update. With the same two-test selection on the Mac, creation went from 59.7 s to 45.0 s and pixels from 47.9 s to 41.6 s (runs 20261102T093106 and 20261102T102417). The gate passed 43 of 43 (run 20261102T095551), with no assertion edits. A readiness accessor for `RearReconcileWork::pending()` would let the settle use a larger step; it is phase 5p.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 20261102T063148 (Mac, 235 tests), `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`) took 156 s and `every_registered_tool_body_has_depth_and_edge_contrast` (`crates/hana/tests/rounded_box/body_pixels.rs`) took 127 s. Phase 5d made both faster on natedev (63.1 s and 49.6 s) with the shared `settle_created_body` helper. Their time alone on the Mac and where it goes now are not measured.
- **Change.** Measure each test alone on the Mac and where its time goes, then make them as fast as feasible with every assertion kept. Change test setup only.
- **Done when:** each test passes with every assertion kept, and is measurably faster alone under `verify.sh test`.

#### Work Order

**Goal:** the two registered tool body tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement (setup, each kind's creation, each settle, each capture). Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every kind, view, capture, tolerance and assertion.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests --filter rounded_box` green (the two tests live in the `tool::geometry::tests::registered_tool_body_tests` module, so `rounded_box` alone does not select them) with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5p: the rear patch panel readiness signal for the body tests

**Depends on:** 5o.

**Status:** parked 2026-11-02, no code change. With a read-only accessor for `RearReconcileWork::pending()` and a larger settle step, the creation test passed, but the pixels test saw 0 body pixels for clock divider, math and on/off (Mac gate run 20261102T103607, 489 of 490). The landing camera still waits for the placement disk seating, and that state (`LandingInProgress`, `LandingFrameCommit`, `has_pending_seating`) is private to `placement_disk`. A second accessor there is a new scope. The writer put back the 5o settle and removed the accessor; the 5o times stand (45.0 s and 41.6 s).

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 5o found that `settle_created_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`) cannot use a step larger than 200 ms. For clock divider, math and on/off, `reconcile_rear_patch_panels` builds the rear patch panel one reconciliation late, and the test cannot see that wait: `RearReconcileWork::pending()` in `crates/hana/src/tool/rear_patch_panel/mod.rs` is private. The settle is still about 40 s of each body test.
- **Change.** Add a read-only, test-only accessor for `RearReconcileWork::pending()`. The showrunner approved this edit on 2026-11-02; geometry-material-unit owns the file. Then `settle_created_body` also waits until no rear patch panel reconciliation is pending, and steps its 2 s of elapsed time in fewer updates.
- **Done when:** both body tests pass with every assertion kept, and are measurably faster on the Mac with the same two-test selection as phase 5o.

#### Work Order

**Goal:** the body test settle waits for the real readiness signal, not extra updates.

**Spec:**
1. In `rear_patch_panel/mod.rs`, add one `#[cfg(test)]` `pub(super)` (or the narrowest visibility the test module needs) function that reads `RearReconcileWork::pending()`. It changes no state and no production behaviour.
2. `settle_created_body` adds that signal to its readiness checks. The body mesh and pixel checks stay assertions, never readiness signals. Keep the frame cap, so a body that never appears still fails.
3. Choose the settle step from the measured result; every kind must reach the same settled state.
4. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper. Name each tuning value once.
5. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/src/tool/rear_patch_panel/mod.rs`
- `crates/hana/tests/rounded_box/registered_bodies.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests --filter rounded_box --filter rear_patch_panel` green with no assertion edits.
- One Mac run with the 5o two-test selection, for the times.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5p2: the rear patch panel and placement disk readiness signals for the body tests

**Depends on:** 5p.

**Status:** Done 2026-11-02. The showrunner approved both read-only test accessors on 2026-11-02. `settle_created_body` steps 2 s per update and waits on construction, `rear_reconciliation_pending` and `PlacementDisk::has_pending_landing`. On the Mac, with the 5o two-test selection, creation draws its body went from 45.0 s to 43.2 s, and depth and edge contrast from 41.6 s to 39.7 s. The gain is small; the wait now uses the real readiness signals instead of a fixed number of updates.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 5p showed two waits that the body tests cannot see. `RearReconcileWork::pending()` in `crates/hana/src/tool/rear_patch_panel/mod.rs` is private. The placement disk landing state (`LandingInProgress`, `LandingFrameCommit`, `has_pending_seating`) in `crates/hana/src/placement_disk/` is private too. Without both, a settle step larger than 200 ms leaves clock divider, math and on/off with no body pixels.
- **Change.** Add two read-only `#[cfg(test)]` accessors: one for `RearReconcileWork::pending()`, and one wait that covers the landing seating and its frame commit. `settle_created_body` waits on both, then steps its elapsed time in fewer updates.
- **Done when:** both body tests pass with every assertion kept, and are measurably faster on the Mac with the same two-test selection as phase 5o (45.0 s and 41.6 s).

#### Work Order

**Goal:** the body test settle waits for the real readiness signals, not extra updates.

**Spec:**
1. In `rear_patch_panel/mod.rs`, add one `#[cfg(test)]` function, at the narrowest visibility the test needs, that reads `RearReconcileWork::pending()`. It changes no state and no production behaviour.
2. In `placement_disk`, add one `#[cfg(test)]` function, at the narrowest visibility, that tells whether a landing is in progress: seating pending or the frame commit pending. It changes no state.
3. `settle_created_body` adds both signals to its readiness checks. The body mesh and pixel checks stay assertions, never readiness signals. Keep the frame cap, so a body that never appears still fails.
4. Choose the settle step from the measured result; every kind must reach the same settled state in both body tests.
5. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper. Name each tuning value once.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/src/tool/rear_patch_panel/mod.rs`
- `crates/hana/src/placement_disk/landing.rs`
- `crates/hana/src/placement_disk/appearance.rs`
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests --filter rounded_box --filter rear_patch_panel --filter placement_disk` green with no assertion edits.
- One Mac run with the 5o two-test selection, for the times.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5q: the focused assembly overview tests

**Depends on:** 5p2.

**Status:** Done 2026-11-02. A timing measurement found about 64 s of each test in `settle_focused_member`: 64 members, 21 updates each, because a fixed 16-update minimum held every settle. The settle now steps the app's `Time<Virtual>` maximum delta and counts a stable sample only when the member framing is `Framed`, the camera playback is at its end, and the orbit is centred, zoomed and turned. It keeps five stable samples and the 120-update cap. On the Mac, with the two tests alone, visible words went from 80.1 s to 48.1 s, and members frame from 80.2 s to 48.2 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the Mac rank run, the two slowest tests that this unit owns are in `crates/hana/tests/assembly_face/overview.rs`: `mac_focused_visible_words_reach_nine_normalized_pixels_at_both_sizes` (142.7 s) and `mac_focused_members_frame_every_drawn_part_inside_both_windows` (142.1 s). Each builds `mac_overview_with_native_cases` at two viewports, then focuses every direct assembly member and settles the camera with `settle_focused_member`. The cost split is not measured yet.
- **Change.** Measure where the time goes first: stage setup, each focus, the settle, and each check. Then cut the largest measured costs in the test code. Keep every assertion, viewport and member.
- **Done when:** both tests pass with every assertion kept, and are measurably faster on the Mac with the same two-test selection.

#### Work Order

**Goal:** the focused overview tests spend their time on checks, not on waits they do not need.

**Spec:**
1. Run the two tests alone once for a baseline, and give the machine and each time.
2. Add a temporary timing measurement, run it once, and write the numbers before you change code. Remove it after.
3. Cut the largest costs: waits that a real readiness signal can replace, repeated stage builds, or updates that change nothing. The settle must reach the same state for every member.
4. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper. Name each tuning value once.
5. If the cost is in a production system, stop and report it with the system and the numbers. Do not edit production code.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests` green with no assertion edits.
- One Mac run with the two-test selection, for the times.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5r: the repair three rear jack pixel tests

**Depends on:** 5q.

**Status:** Done 2026-11-02. A timing measurement found that screenshots are most of each test: 528 screenshots in the label gap test and 596 in the add row test. `RetainedRowCapture::settled` changed the render layers, the projection and the camera for each stability sample and restored them after it. It now sets them once, takes consecutive screenshots until two match, and restores them once, also on an error. Every screenshot comparison and assertion stays. On the Mac, with the two tests alone, the label gap test went from 49.4 s to 44.2 s, and the add row test from 46.2 s to 38.9 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5q, the slowest tests this unit owns, timed alone on the Mac (run of 2026-11-02 12:5x EST), are the two tests in `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`: `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` 49.4 s and `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` 46.2 s. Both call `settle_pixel_row` (`modulation_affordance_pixels.rs`) and `RetainedRowCapture::settled` for each row. The cost split is not measured yet.
- **Change.** Measure where the time goes first: fixture setup, each `settle_pixel_row`, each capture, and each check. Then cut the largest measured costs in the test code. Keep every assertion, tool, row and capture.
- **Done when:** both tests pass with every assertion kept, and are measurably faster on the Mac with the same two-test selection.

#### Work Order

**Goal:** the repair three tests spend their time on checks, not on waits they do not need.

**Spec:**
1. Run the two tests alone once for a baseline, and give the machine and each time.
2. Add a temporary timing measurement, run it once, and write the numbers before you change code. Remove it after.
3. Cut the largest costs: waits that a real readiness signal can replace, repeated fixture builds, or updates that change nothing. Each row must reach the same settled state as before.
4. `settle_pixel_row` and `RetainedRowCapture` have other callers in `rear_jack_pixels`. A change to them must keep every caller correct; run their tests in the gate.
5. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper. Name each tuning value once.
6. If the cost is in a production system, stop and report it with the system and the numbers. Do not edit production code.
7. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` green with no assertion edits.
- One Mac run with the two-test selection, for the times.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5s: the overview focus and close outline test

**Depends on:** 5r.

**Status:** Done 2026-11-02. Each member focus, overview and close wait stepped 120 frames. The member focus now uses `settle_focused_member` from phase 5q. The overview and close waits keep 12 s of elapsed time, with updates at the app maximum delta. Every assertion and both viewports stay. On the Mac, with the test alone, it went from 35.4 s to 11.2 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5r, `mac_overview_focus_and_close_restore_native_outline_boundaries` in `crates/hana/tests/assembly_face/board_feedback.rs` took 40.8 s alone on the Mac (run of 2026-11-02 12:5x EST). No phase has changed it. The cost split is not measured yet.
- **Change.** Measure where the time goes first. Then cut the largest measured costs in the test code. Keep every assertion.
- **Done when:** the test passes with every assertion kept, and is measurably faster on the Mac alone.

#### Work Order

**Goal:** the test spends its time on checks, not on waits it does not need.

**Spec:**
1. Add a temporary timing measurement, run it once, and write the numbers before you change code. Remove it after.
2. Cut the largest costs: waits that a real readiness signal can replace, repeated setup, repeated screenshots, or updates that change nothing. Each step must reach the same state as before.
3. A changed shared helper must keep every caller correct; run their tests in the gate.
4. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper. Name each tuning value once.
5. If the cost is in a production system, stop and report it with the system and the numbers. Do not edit production code.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/assembly_face/board_feedback.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests` green with no assertion edits.
- One Mac run with the test alone, for the time.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5t: the repair three rear jack pixel tests, second pass

**Depends on:** 5r.

**Status:** Done 2026-11-03. `RetainedRowCapture::settled` no longer adds an update before each capture: `capture_started` already advances updates and waits for GPU completion, and `wait_for_pixel_state` adds an update only when two completed screenshots differ. Every screenshot comparison and assertion stays. On natedev, each run alone with the same selection, the add row test went from 57.7 s to 28.4 s, and the label gap test from 50.2 s to 27.9 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 2026-11-03 01:20 EST (natedev, 620 tests from the 14 slowest groups), the two tests in `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs` are the slowest: the add row test 61.8 s and the label gap test 50.9 s. After 5r they took 38.9 s and 44.2 s alone on the Mac. 5r found that screenshots are most of each test (596 and 528 screenshots). The count of rows, settles and screenshots each property needs is not measured.
- **Change.** Measure where the time goes, then cut the largest measured costs in the test code: for example screenshots that no assertion reads, or settles that a property does not need. Keep every assertion, tool, row and capture that an assertion reads.
- **Done when:** both tests pass with every assertion kept, and are measurably faster alone with the same two-test selection on the same machine.

#### Work Order

**Goal:** the two repair three tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement of the parts named in Cause. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A wait that the test's claim needs stays as the claim states it.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5u: the placement disk landing geometry tests, second pass

**Depends on:** 5n.

**Status:** Done 2026-11-03. Each Add kept two publication updates and 800 ms, and each rest wait kept its elapsed time, with fewer updates. Add waits went from 80 to 16 updates, and rest waits from 200 to 40. `settle_landing` restores the time strategy. Every assertion stays. On natedev, the nine tests went from 90.3 s to 24.7 s of wall time: the oblique centre test from 61.2 s to 17.7 s, and delete after from 41.8 s to 7.0 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 2026-11-03 01:20 EST (natedev, 620 tests), the nine tests in `crates/hana/tests/placement_disk/landing_geometry.rs` take 172 s together. Shape last takes 37.6 s, five oblique adds centre 35.0 s, delete after seating 27.2 s, delete before seating 22.8 s, and five oblique adds keep the disk uncovered 14.2 s. Four more take 7 to 10 s each. 5n stepped the rest waits of `mixed_rows_after_direct_orbit_change` at 50 ms. `five_adds`, `disk_body_gap` and their Add waits were not measured.
- **Change.** Measure where the time goes in each fixture (`five_adds`, `disk_body_gap`, `mixed_rows_after_direct_orbit_change`): setup, each Add, each wait and each check. Then cut the largest measured costs in the test code. A fixture that two tests build the same way may be built once for both.
- **Done when:** all nine tests pass with every assertion kept, and are measurably faster alone with the same nine-test selection on the same machine.

#### Work Order

**Goal:** the nine landing geometry tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement of the parts named in Cause. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A wait that the test's claim needs stays as the claim states it.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.

**Files:**
- `crates/hana/tests/placement_disk/landing_geometry.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5v: the focused assembly overview tests, second pass

**Depends on:** 5q.

**Status:** Done 2026-11-03. The two `mac_focused` tests are now one test per viewport, `mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport` and `_at_demo_viewport`. One shared runner, `assert_focused_member_bounds_and_word_sizes`, walks each member once and runs both assertion sets after the same settle. Every member, assertion, viewport, the Material exception, the five stable updates and the frame cap stay. On natedev, each run alone with 16 of 32 shared threads, the tests went from 54.2 s and 54.7 s to 23.8 s and 23.9 s. Each update costs about 66 ms of CPU in the production systems `present_member_overview` and `conceal_overview_drawings`; that cost is a later item for the showrunner.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5t and 5u, the two slowest tests in rank run 2026-11-03 01:20 EST (natedev, 620 tests) are in `crates/hana/tests/assembly_face/overview.rs`: `mac_focused_members_frame_every_drawn_part_inside_both_windows` and `mac_focused_visible_words_reach_nine_normalized_pixels_at_both_sizes`, 42.7 s each. 5q cut `settle_focused_member` to the real readiness signals. Each test still builds `mac_overview_with_native_cases` at two viewports and focuses 64 members. The cost split after 5q is not measured.
- **Change.** Measure where the time goes: stage setup per viewport, each focus, the settle, and each check. Then cut the largest measured costs in the test code. The two tests build the same stage at the same viewports; one shared build for both may be possible. Keep every assertion, viewport and member.
- **Done when:** both tests pass with every assertion kept, and are measurably faster alone with the same two-test selection on the same machine.

#### Work Order

**Goal:** the two focused overview tests are as fast as feasible, and each still proves what it proves now.

**Spec:**
1. Measure first: each test's time alone, then a temporary timing measurement of the parts named in Cause. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A wait that the test's claim needs stays as the claim states it.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split, merged or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.
7. Time comparisons: run the before and the after with the same selection, each alone on the same machine.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5w: the cable keeps tool size test, third pass

**Depends on:** 5h, 5m.

**Status:** Done 2026-11-03. The test is now four tests that nextest runs at the same time, `cable_keeps_tool_size_for_registered_kind_batch_one` to `_batch_four`, each with its own `registry_app`. `group_cable_coverage` assigns the live registered kinds by expected settle work, and a guard checks that each kind is assigned once with its complete input list. Batch one keeps the constructor audit and the registry coverage assertions. All 16 assertions stay. On natedev the old test took 24.6 s alone; the four batches take 6.0 s to 7.4 s, with a wall time of 7.4 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 2026-11-03 01:20 EST (natedev, 620 tests), `cable_keeps_tool_size_for_every_registered_kind_and_input` (`crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`) took 31.9 s, the next slowest after the 5t, 5u and 5v tests. 5h and 5m found 100 kinds, about 4181 full app updates and 1384 settle calls, each of 3 or 4 updates. The test runs every kind in sequence in one app, so one test holds a full 31.9 s of the run.
- **Change.** Measure the test alone and where its time goes now. Then cut the largest measured costs in the test code. One option: split the kinds into a few tests that nextest runs at the same time, each with its own app, so that no one test holds the run. Every kind and every input stays covered.
- **Done when:** every kind and input is still checked with every assertion kept, and the slowest resulting test is measurably faster alone on the same machine.

#### Work Order

**Goal:** the cable keeps tool size check is as fast as feasible, and still proves what it proves now for every kind and input.

**Spec:**
1. Measure first: the test's time alone, then a temporary timing measurement of setup, each kind and each settle. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion, kind and input.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names before the gate.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.
7. Time comparisons: run the before and the after with the same selection, each alone on the same machine.

**Files:**
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`

Assertion-Change: crates/hana/tests/jack_controls/cable_keeps_tool_size.rs::cable_keeps_tool_size_for_every_registered_kind_and_input — split into cable_keeps_tool_size_for_registered_kind_batch_one to _batch_four; a complete-assignment guard keeps every kind and input covered, and all 16 assertions stay (unit director, 2026-11-03).

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter cable_keeps_tool_size` green with no assertion edits, with the time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5x: the live jack control retirement test

**Depends on:** none.

**Status:** Done 2026-11-03. The live row fixture no longer adds the render sub-app (`RenderApp`), so each of the 3551 retirement frames runs only the main schedules. `sync_jack_controls`, the deferred row refresh, help sizing and controlled retirement still run, and no check reads render-world state. Every frame, wait and assertion stays. On natedev, alone with the same filter, the test went from 40.2 s to 13.6 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After 5t, 5u, 5v and 5w, the slowest test in rank run 2026-11-03 01:20 EST (natedev, 620 tests) is `live_jack_control_retirement_preserves_help_links_until_row_roles_retire` in `crates/hana/tests/render_warmup/finer_units.rs`, 29.8 s. Where its time goes is not measured.
- **Change.** Measure where the time goes: app setup, each step, each settle with its update count, and each check. Then cut the largest measured costs in the test code. Keep every assertion and every claim the test makes.
- **Done when:** the test passes with every assertion kept, and is measurably faster alone with the same selection on the same machine.

#### Work Order

**Goal:** the live jack control retirement test is as fast as feasible, and still proves what it proves now.

**Spec:**
1. Measure first: the test's time alone, then a temporary timing measurement of the parts named in Cause. Write the numbers in your summary before you change code, and remove the measurement before the gate.
2. Remove the largest measured costs first. Keep every assertion. A wait that the test's claim needs stays as the claim states it.
3. Reuse what the modules and `crates/hana/tests/test_support/` already have; no duplicated helper (user rule 2026-10-30). Name each tuning value once; no bare literals (user rule 2026-10-31).
4. If the cost is in a production system, stop and report to the unit director with the system and the numbers.
5. A split, merged or renamed test needs an `Assertion-Change:` ruling: tell the unit director the old and new names.
6. Build rules (user, 2026-10-31): fix every failure you can see before you rerun; run the tests once per finished edit round; after a pass, do not rerun; lint once at the gate.
7. Time comparisons: run the before and the after with the same selection, each alone on the same machine.

**Files:**
- `crates/hana/tests/render_warmup/finer_units.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5y: the number box open screen hotkey tests

**Depends on:** none.

**Status:** Done 2026-11-03. The two tests are now five tests, one per case: `number_box_open_screen_enter_restores_all_hotkeys`, `_escape_`, `_empty_space_press_`, `_scene_object_press_` and `_jack_caption_press_restores_all_hotkeys`, through two shared private runners. The behavior fixture `opened_screen_number_box_behavior_app` now runs only the main schedules: after plugin setup it removes `RenderExtractApp` (pipelined rendering has moved `RenderApp` there) and drops the render channels. No check of its six callers reads pixels or render-world state, and the pixel tests keep the rendered fixture. Every action, assertion, wait and settle stays. On natedev, with the same filters, the slowest test went from 25.3 s to 3.8 s, the sum from 43.2 s to 17.6 s and the wall time from 25.4 s to 6.5 s. The split alone, with rendering, raised the sum to 72.3 s, because the `software-renderer` test group runs four tests at a time.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In rank run 2026-11-03 01:20 EST (natedev, 620 tests), `number_box_open_screen_non_field_presses_restore_all_hotkeys` took 29.7 s and `number_box_open_screen_enter_and_escape_restore_all_hotkeys` took 20.9 s. Both are in `crates/hana/tests/rear_jack_pixels/mod.rs`. Where their time goes is not measured.
- **Change.** Measure where the time goes: app setup and screen open, each press, each settle with its update count, and each check. Then cut the largest measured costs in the test code. Keep every assertion, press and hotkey the tests check.
- **Done when:** both tests pass with every assertion kept, and are measurably faster alone with the same selection on the same machine.

#### Work Order

**Goal:** the two number box open screen hotkey tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests.

**Files:**
- `crates/hana/tests/rear_jack_pixels/mod.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter number_box_open_screen` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 5z: the environment tools transport flake

**Depends on:** none.

**Status:** Done 2026-11-03. The cause was a missing schedule order, not the time step. Control fusion (`DomainEvaluationSet::<ControlFusion>`) had no order against `TransportSystems::Advance`. When fusion ran first, it read the paused transport context of the preceding update, with a zero delta. `ToolsPlugin` now orders `TransportSystems::Advance` before `DomainEvaluationSet::<ControlFusion>`. Hana gets fusion through `ToolsPlugin`, so `crates/hana/src/tool/environment/mod.rs` keeps no copy of the edge. The sweep found one more unordered reader of the transport state: `animate_snake_shift` in `snake_uv_preview.rs` now runs after `TransportSystems::Advance`. `driving.rs` and its assertions did not change. On natedev, `--filter environment_tools` passed 48/48, and the `snake_uv_preview` example passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `environment_tools_play_and_tempo_reach_transport_and_fusion_on_the_following_update` (`crates/hana/tests/environment_tools/driving.rs:627`) failed once in CI 41575699237 on `second.context.delta_seconds > 0.0`, and passed on rerun. The full hana run of 2026-11-03 08:30 EST (natedev) failed on it once in 5127 tests. The test already sets `TimeUpdateStrategy::ManualDuration`, so the cause of a zero delta is not known.
- **Change.** Find why an update can have a zero delta. Then make each update's time step deterministic in the test code. The showrunner's ruling (2026-11-03): never raise a timeout and never weaken an assertion; if the fix needs production code, stop and report.
- **Done when:** the test passes with every assertion kept, and the cause of the zero delta is named.

#### Work Order

**Goal:** the test gives the same result on every run, and still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, plus the showrunner's ruling in Change.

**Files:**
- `crates/hana/tests/environment_tools/driving.rs`
- `crates/hana/src/tool/environment/mod.rs` (showrunner, 2026-11-03: one ordering edge, transport advancement before fusion; sweep every other reader of the transport context with no order against advancement)
- `crates/hana_tools/src/lib.rs` (showrunner, 2026-11-03: the Advance-before-fusion edge lives where `ToolsPlugin` registers fusion; the Hana-side copy goes if Hana gets fusion through `ToolsPlugin`)
- `crates/hana/examples/snake_uv_preview.rs` (showrunner, 2026-11-03: order `animate_snake_shift` after advancement)

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter environment_tools` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 6: the two registered tool body tests, fourth pass

**Depends on:** none.

**Status:** Done 2026-11-05. `AppearingLanding` now ends when every framed part has finite, unchanged drawn bounds across consecutive updates, with eight updates as the upper bound, and a world instance that waits for drawing publication keeps seating active. The creation test went from 58.4 s to 24.0 s and the pixel test from 54.1 s to 22.0 s (natedev gate `20261103T205813`). One live Add on natedev showed no visible jump.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full hana run of 2026-11-03 08:30 EST (natedev, 5127 tests), the slowest test is `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`), 72.1 s. `every_registered_tool_body_has_depth_and_edge_contrast` (`crates/hana/tests/rounded_box/body_pixels.rs`) is fourth, 65.5 s. Each test creates every registered tool kind in sequence, in one app. Phases 5d, 5o and 5p cut the settle and view costs. Where the time goes now is not measured.
- **Change.** A measurement (run 20261103T110044) found that the settle takes 78% of the creation test and 76% of the pixels test. Every one of the 84 kinds waits exactly eight updates, because `AppearingLanding` counts down `APPEARANCE_SETTLE_FRAMES` (`crates/hana/src/placement_disk/appearance.rs`) even when the drawing is published earlier, and `finalize_ready_landings` (`landing.rs`) holds the camera frame commit until it ends. A split into two batches per test gave no gain (run 20261103T111049: wall 122 s under load; four rendered tests compete for the software renderer, as in Phase 5y), and it was reverted. The showrunner's ruling (2026-11-03): end `AppearingLanding` when the tool's drawn bounds are published and stable, and keep the eight updates only as the upper bound. Never raise a timeout and never weaken an assertion.
- **Done when:** both tests pass with every kind, view, capture, tolerance and assertion kept, and the slowest of them and the wall time are measurably less alone with the same selection on the same machine. The landing looks the same: the existing landing and placement pixel tests pass, and one live Add shows no visible jump.

#### Work Order

**Goal:** the two registered tool body tests are as fast as feasible, and still prove what they prove now.

**Spec:** the same seven rules as Phase 5x, for these tests.

**Files:**
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`
- `crates/hana/src/placement_disk/appearance.rs`
- `crates/hana/src/placement_disk/landing.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests --filter placement_disk` green with no assertion edits, with each registered body test's time and the wall time before and after in the summary.
- One live Add on natedev shows no visible jump in the landing.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 7: the startup cover frames test

**Depends on:** none.

**Status:** Done 2026-11-05. The startup cover pixel helpers are plain loops with one named channel tolerance, and the covered-frame check counts scene and black pixels in one pass with no temporary masks. Every captured frame, tolerance and assertion is the same. The test went from 57.75 s to 8.99 s alone on the Mac; `--filter startup_animation` passed 131/131.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full hana run of 2026-11-03 08:30 EST (natedev, 5127 tests), `every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes` (`crates/hana/tests/startup_animation/cover_frames.rs`) is second slowest, 70.9 s. Where its time goes is not measured.
- **Change.** Measure where the time goes: app setup, each replay frame, each size, and each check. Then cut the largest measured costs in the test code. Keep every assertion and every claim the test makes. Phase 6 runs beside it in the same worktree.
- **Done when:** the test passes with every assertion kept, and is measurably faster alone with the same selection on the same machine.

#### Work Order

**Goal:** the startup cover frames test is as fast as feasible, and still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for this test.

**Files:**
- `crates/hana/tests/startup_animation/cover_frames.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter cover_frames` green with no assertion edits, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 8: the startup cover drawn test flake

**Depends on:** none.

**Status:** Done 2026-11-03. The cause was the frame choice, not the drawing. The tests took the screenshot when the pipelines were ready. Production enters `LitAwaitingStart` one update before the clock starts, so the screenshot could show a frame before the bar draws. `capture_cover_opening` now tags each capture request with the `WordClock` state its frame renders. It uses the first `Presenting` frame at zero for both cover tests and for `squares_that_have_not_unfolded_draw_nothing_in_their_cells`. The capture fails at once when startup ends before that frame. Every pixel and pipeline check stays. On the Mac and on natedev, `--filter startup_animation` passed 131/131.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** CI run 41671787129, attempt 1, on the CI point 1949267a30: `startup_animation::tests::drawn::the_cover_shows_black_then_the_word_then_fades_and_lifts` (`crates/hana/tests/startup_animation/mod.rs`) failed once with "the bar draws on the clock's first frame: wanted [234,236,241,255], drew [([0,0,0,255],64768), ([93,93,93,255],768)]; real time 1.05s to 1.3s". Every other test passed. The cause is not known.
- **Change.** Read the failed log (`gh run view 41671787129 --attempt 1 --log-failed`). Find why the bar can be missing on the clock's first frame, and fix the cause. The showrunner's ruling (2026-11-03): urgent, it blocks the main promotion and the Bevy release; never raise a ceiling or a timeout and never weaken an assertion; production code needs the showrunner's yes; land the fix alone through merge-gate.
- **Done when:** the test passes with every assertion kept, and the cause is named.

#### Work Order

**Goal:** the startup cover drawn test gives the same result on every run, and still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, plus the showrunner's ruling in Change.

**Files:**
- `crates/hana/tests/startup_animation/mod.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter startup_animation` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 9: the hana_video camera reporter flake

**Depends on:** none.

**Status:** Done 2026-11-03. The cause was a wait that did not await its task. The test ran up to 128 updates while the `IoTaskPool` discovery task ran on another thread, so slow worker scheduling could use up the ceiling. A private `update_until_discovery` helper in `crates/hana_video/src/render/sessions.rs` now awaits the running discovery job through `hana_rigging::await_running_discovery_job` before each discovery update. The 128-update ceiling, every predicate and every assertion stay, and held-job tests keep their nonblocking wait. On natedev, `--filter sessions` passed 43/43.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** CI run 41671787129, attempt 2, on the CI point 1949267a30: `render::sessions::tests::reporter_revision_keeps_the_established_lease_and_sets_the_kernel_loss_gate` (`crates/hana_video/src/render/sessions.rs`) failed once after 0.104 s with "camera reporter did not settle within its frame ceiling". Every other test passed. The cause is not known.
- **Change.** Read the failed log (`gh run view 41671787129 --attempt 2 --log-failed`). Find why the camera reporter can fail to settle within its frame ceiling, and fix the cause. The showrunner's ruling (2026-11-03): urgent, it blocks the main promotion and the Bevy release; never raise a ceiling or a timeout and never weaken an assertion; production code needs the showrunner's yes; land the fix alone through merge-gate.
- **Done when:** the test passes with every assertion kept, and the cause is named.

#### Work Order

**Goal:** the camera reporter test gives the same result on every run, and still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, plus the showrunner's ruling in Change.

**Files:**
- `crates/hana_video/src/render/sessions.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_video --filter sessions` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 10: the hana_rigging prelude compile test

**Depends on:** none.

**Status:** Done 2026-11-05, no code change. The cost is a cold `target/external-client` cache only. On the Mac, the next two runs alone took 5.9 s (20 inner units rebuilt from a partial cache) and 0.3 s (no unit rebuilt; all 2,715 fingerprints unchanged). No test-only change is justified. The 108–162 s runs come from a missing or removed cache (a fresh clone, or the disk-floor sweeper); keeping that cache is a build-tooling choice for the builds showrunner.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** After Phases 5b, 5c, 5f and 7, `hana_rigging::external_client production_prelude_compiles_without_test_support` (`crates/hana_rigging/tests/external_client.rs:1931`) is the slowest current test: 162.3 s alone on the Mac (2026-11-05), and 108–117 s on natedev in six runs. It runs `cargo check` of the fixture crate `crates/hana_rigging/tests/external_client/` into `target/external-client`. The fixture builds Bevy with `default-features = false`, a feature set no workspace build shares. Whether the cost is a cold dependency build on every run, and why, is not measured.
- **Change.** Measure first: a cold run and a warm run, and which units Cargo rebuilds on the warm run and why (fingerprint cause). Then make the test as fast as feasible in test code. A change to how the check is built or where it runs (verify.sh, CI, the workspace layout) is a design change: report it to the unit director with the cause and the measured cost, for a user question.
- **Done when:** the test passes and still proves that the production prelude compiles without test support, and is measurably faster alone on the same machine.

#### Work Order

**Goal:** the prelude compile test is as fast as feasible, and still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for this test.

**Files:**
- `crates/hana_rigging/tests/external_client.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_rigging --filter production_prelude_compiles_without_test_support` green, with the test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 11: the two startup plain log words tests

**Depends on:** none.

**Status:** Done 2026-11-05.

- **Fresh startup test.** The test setup gave the `EditorCamera` an image target in `PostStartup`, but the `StartupCover` copied the old `Window(Primary)` target at its `Add`. The headless test has no window output, so the compositor never became ready, and the 10 s readiness deadline released the cover. Now one `PostStartup` system gives both cameras the same image. The scene reveals at 4.26 s of virtual time instead of 11.80 s, and the test takes 13.5 s instead of 33.6 s on the Mac.
- **Palette test.** No change; 42.7 s. 79 creations step a fixed 16 frames each. Camera, LFO, Rounded Box and Material are still measuring at frame 16, and no production marker says when a creation is final, so a shorter wait could skip what the test checks. The cost is the main schedules, about 23 ms per update at opt-level 0. A per-system profile of those schedules comes before any production proposal.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** A run of the six slowest current candidates on the Mac (2026-11-05 13:0x EST, run together) ranks `startup_palette_and_screen_overview_keep_log_in_plain_words` first at 52.9 s and `fresh_scene_startup_reaches_home_with_plain_log_words` third at 33.6 s. Both are in `crates/hana/tests/unfold/mod.rs` (lines 2371 and 2688) and both run a startup to Home. Where their time goes is not measured.
- **Change.** Measure where the time goes: app build, startup, each wait, each palette or overview step, and each log check. Then cut the largest measured costs in test code. Keep every assertion and every claim. A cost in a production system goes to the unit director, for a user question.
- **Done when:** both tests pass with every assertion kept, and each is measurably faster alone with the same selection on the same machine. Corrected 2026-11-05 after measurement: the palette test has no safe test-only cut (see Status), so only the fresh startup test must be faster.

#### Work Order

**Goal:** the two startup log words tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests.

**Files:**
- `crates/hana/tests/unfold/mod.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter plain_log_words --filter keep_log_in_plain_words` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter unfold` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 12: the repair three every effect Add row test

**Depends on:** none.

**Status:** Done 2026-11-05. `ReadyPixelCapture` (new leaf `rear_jack_pixels/ready_pixel_capture.rs`) prepares an unchanged view once before its two stability screenshots: the every effect Add row test went from 29.59 s to 25.60 s alone on the Mac. `DrawnPixelBox::of_drawn` is a direct bounds scan with the named threshold `DRAWN_PIXEL_MIN_CHANNEL`: the label gap test went from 26.91 s to 22.72 s. The remaining time is GPU readback in Bevy. `--filter rear_jack_pixels` passed 126/126.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the same six-test Mac run (2026-11-05), `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` took 38.5 s. It is in `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs:469`. Where its time goes is not measured.
- **Change.** Measure where the time goes: app build, each effect creation, each wait, each capture and each pixel check. Then cut the largest measured costs in test code. Keep every assertion and every claim. A cost in a production system goes to the unit director, for a user question.
- **Second test.** Added 2026-11-05 14:00: `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` in the same file took 30.6 s on the Mac with two other tests, after the first change. It shares the file, so it is in this phase.
- **Done when:** each test passes with every assertion kept, and is measurably faster alone on the same machine, or the measurement shows no safe test-only cut and names the production cost.

#### Work Order

**Goal:** both tests are as fast as feasible, and still prove what they prove now.

**Spec:** the same seven rules as Phase 5x, for this test.

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/mod.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter repair_three_every_effect_add_row` green with no assertion edits, with the time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 13: the two Mac focused overview tests

**Depends on:** none.

**Status:** Done 2026-11-05, no code change. Each test takes 20.6 s alone on the Mac, and 18.2 s of that is the 320 updates that focus 32 members (about 57 ms per update). The tests take no screenshots, and their scans and word checks take under 0.5 s. No safe test-only cut exists. The production candidates are `present_member_overview` and `conceal_overview_drawings` (`selection/patch_edit/session.rs:12396` and `:13343`); a per-system profile comes before any production proposal.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** A Mac run on 2026-11-05 14:0x (six tests together) measured `mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport` and `..._at_demo_viewport` at 24.3 s each. Both are in `crates/hana/tests/assembly_face/overview.rs:566` and `:571`. Where their time goes is not measured.
- **Change.** Measure where the time goes: app build, setup, each wait, each capture and each pixel or word check. Then cut the largest measured costs in test code. Keep every assertion and every claim. A cost in a production system goes to the unit director.
- **Done when:** each test passes with every assertion kept, and is measurably faster alone on the same machine, or the measurement shows no safe test-only cut and names the production cost.

#### Work Order

**Goal:** both tests are as fast as feasible, and still prove what they prove now.

**Spec:** the same seven rules as Phase 5x, for these tests.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** 1 writer, the `impl` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter mac_focused_members_frame` green with no assertion edits, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter overview_tests` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 14: where the main schedule time goes

**Depends on:** none.

**Status:** Done 2026-11-05, no code change. perf could not unwind these runs through the NVIDIA driver, so a debugger took the samples. That disturbed the run: the overview table gives shares of stops in `selection/patch_edit/session.rs`, not normal milliseconds, and the palette has names only. The largest overview costs are `conceal_overview_drawings` with `place_overview_panel_board`, `frame_focused_overview_member`, and `focused_drawing_owned`. Three overview proposals are on the user question list. Phase 16 measures the normal cost.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The slowest tests now spend most of their time in app updates, and no test-only cut remains. `create_palette_tools_with_plain_log` runs about 1264 updates at about 23 ms each (Phase 11). The Mac focused overview tests run 320 updates at about 57 ms each (Phase 13). No measurement names the systems that use this time.
- **Change.** Measurement only. Name the systems and functions that use the update time in these tests. This phase leaves no diff.
- **Done when:** a table names the largest costs for each test, with their share of an update, and the summary proposes a production change for each cost that a change can cut, with its files. The unit director sends each proposal to the showrunner as a user question.

#### Work Order

**Goal:** each proposal to the user names a real cause and a measured cost.

**Spec:**
- Profile a built test binary. Prefer a sampling profiler, because it needs no source edit and no rebuild.
- Say whether each cost comes from test-only conditions, such as opt-level or the test time step, or also occurs in the app.
- Make no production edit. Add no test and no assertion.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs` (temporary probes only)
- `crates/hana/tests/unfold/mod.rs` (temporary probes only)

**Workers:** 1 worker, the `impl` slot.

**Acceptance gate:** the table and proposals are in the phase folder, and `git status` shows no change from the worker.

### Phase 15: the startup bar fade test hang

**Depends on:** none.

**Status:** Done 2026-11-05. The real 12 s `STARTUP_WORD_WALL_CLOCK_LIMIT` fired under suite load, production ended the word, and the test then waited for first light that an ended word never reaches. A forced 24 s stall in the wait failed the test at the limit before the fix and passes after it. `build_cover_render_app` now sets `StartupWordBootInstant` a year ahead, so load cannot end a virtual-time render test, and the six limit tests still set their own instant. `wait_for_cover_ready` replaces 20 frame-only loops, and every wait now fails with its own message when the word ends. The cause of the stalled CI frame is not known: the test passed alone in 12.4 s, and 24 of 24 passed with eight copies at once.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** CI run 42131019219 (attempt 2) on `1cfba3d787`: `startup_animation::tests::bar_fade::both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed` ran to the 600 s timeout on the natedev runner. The third of its four apps never started its word clock, production logged the wall clock limit at 18.5 s, and the test then made no progress. The exact wait is not proven.
- **Change.** Find what the hung test waits on, and fix it where it lives. A production cause goes to the unit director first.
- **Done when:** the cause is named with stacks or a reproduction, the fix stops the hang, and the test keeps every assertion.

#### Work Order

**Goal:** this test cannot hang CI, and it still proves what it proves now.

**Spec:**
- Do not raise a timeout, weaken an assertion or skip the test.
- A wait loop that a real outcome can never satisfy is a test defect. Make that outcome end the test with its own message.

**Files:**
- `crates/hana/tests/startup_animation/bar_fade.rs`
- `crates/hana/tests/startup_animation/mod.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter startup_animation` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 16: normal system costs from schedule spans

**Depends on:** none.

**Status:** Done 2026-11-06, no code change. On natedev, in a debug build with tracing, the overview window takes 107.1 ms per update. `conceal_overview_drawings` takes 15.5 ms, `frame_focused_overview_member` 14.6 ms, `frame_resized_fault_at_home` 9.5 ms and `present_member_overview` 7.1 ms. The palette window takes 61.0 ms per update, spread over many systems: the render schedule takes 8.1 ms, `affordance::sync` 3.1 ms and `sync_part_drags` 2.2 ms.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 14 named the costs of the two slowest update loops but could not give normal milliseconds. `create_palette_tools_with_plain_log` is the slowest test, and its costs have names only.
- **Change.** Measurement only. A build with `--features bevy/trace_chrome` gives one span per system, with no debugger. Sum the spans over the update window of each test. This phase leaves no diff.
- **Done when:** a table gives normal milliseconds per update for the largest systems of each test, on natedev.

#### Work Order

**Goal:** each production proposal for these two tests carries a normal cost, not a debugger share.

**Spec:**
- One test run for each of the two tests. Stop after 60 minutes, with what the runs gave.
- Keep each trace outside the worktree, parse it line by line, and delete it.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs` (temporary probes only)
- `crates/hana/tests/unfold/mod.rs` (temporary probes only)

**Workers:** 1 writer, the `implement` slot.

**Acceptance gate:** the table is in the phase folder, and `git status` shows no change from the worker.

### Phase 17: redundant checks among the slow tests

**Depends on:** none.

**Status:** Done 2026-11-05, no code change. All 13 tests in the four groups stay: no test is a proved duplicate of another, and same setup is not the same defect. One saving came out: `opened_screen_cables_clear_member_boxes_jack_panels_and_face_text` runs `crossing_counts` twice on one scene (Phase 18).

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The slow groups that remain cost time per test: each one builds its own opened assembly. Some may guard the same defect. The user allowed the removal of redundant, superfluous or trivial tests, and the useful-checks rule of 2026-11-05 sets the bar.
- **Change.** Read only. Judge each test in `frame_time_cables`, `opened_routes`, the registered tool body batches and `cable_keeps_tool_size` against the rule. Name the tests that fail it, with the test that already catches their defect. Name the tests that could share one built app.
- **Done when:** a table in the phase folder gives each test a verdict and its evidence. The unit director then opens a phase for each cut.

#### Work Order

**Goal:** the unit director can cut slow tests that guard nothing new, with evidence for each cut.

**Files:** none, read only.

**Workers:** 1 reader, the `test` slot.

**Acceptance gate:** the table is in the phase folder, and `git status` shows no change from the worker.

### Phase 18: the opened routes crossing count runs twice

**Depends on:** none.

**Status:** Done 2026-11-05. A `OnceCell` holds the `crossing_counts` result inside the property panic capture, so it runs once on success and a panic reports the same failures as before. The test went from 12.50 s to 11.42 s alone on the Mac.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In `crates/hana/tests/cable_motion/opened_routes.rs`, the box property and the row property each call `crossing_counts(scene)` on the same unchanged scene. Phase 17 found this.
- **Change.** Calculate it once and pass the result to both assertions. Measure the test before and after on the Mac. If the saving is under 0.5 s, leave the code as it is and report the number.
- **Done when:** the test keeps both assertions and every message, and the time is recorded.

#### Work Order

**Goal:** this test does not walk the same routes twice.

**Files:**
- `crates/hana/tests/cable_motion/opened_routes.rs`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter opened_routes` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 19: the software renderer test group limit

**Depends on:** none. The user ruled "defer and measure": this runs after the current phases.

**Status:** Done 2026-11-06. The two docs now say Linux CI draws on the NVIDIA Vulkan driver. Measured on natedev with the GPU, one full `test hana` each, both 5133 of 5133: limit 4 takes 1896 s, with peak RAM 11.3 GiB and peak GPU memory 9.9 GiB above idle; limit 8 with priority 100 on the two reload tests takes 1159 s, with 11.4 GiB and 10.6 GiB. The limit stays at 4. The user decides through the question list.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `.config/nextest.toml:52` runs the group 4 at a time. That limit dates from 2026-10-06, when 16 renderers held 28 GiB and stalled builds. CI runners draw on the NVIDIA GPU since 2026-11-02, so the limit and the 2026-10-12 timing, measured on llvmpipe, may be stale.
- **Change.** Measurement and a doc fix only. The user decides on the numbers, and no limit changes before that. Correct `docs/hana/after-demo.md:148` and `docs/as-built/local-github-runners.md:263`, which say Linux CI draws on llvmpipe.
- **Done when:** one full `test hana` at 4 and one at 8 on natedev with the GPU each have a peak system RAM, a peak GPU memory and a wall time, and natedev and the showrunner have those numbers.

#### Work Order

**Goal:** the user can decide the group limit on measured numbers.

**Spec:**
- Do not run the measurement during a CI point or a build hold on natedev.
- The change to measure also gives the two command palette reload tests priority 100.
- Make the change to measure in `.config/nextest.toml` for the run at 8 only, and restore the file before the checkpoint.
- Correct each other line in the two docs that makes the same stale claim.

**Files:**
- `docs/hana/after-demo.md`
- `docs/as-built/local-github-runners.md`
- `.config/nextest.toml`

**Workers:** 1 writer, the `test` slot.

**Acceptance gate:** the numbers are sent, and `git status` shows no limit change.

### Phase 20: repeated overview work each update

**Depends on:** Phase 16, which measures the cost before this change.

**Status:** Done 2026-11-06. A focus reuses the frame when no geometry changed, and focus walks find drawings through `DrawnByShow`, `CameraPanelVisualRoot`, `Children` and the graph. `present_member_overview` collects panels only when a plate is missing, and `conceal_overview_runs` runs on 114 of 320 updates. Per-system timing against Phase 16: `frame_focused_overview_member` 14.576 to 1.553 ms, `present_member_overview` 7.128 to 1.576 ms. Two designs were removed. The stored panel measurement rebuilt on 320 of 320 updates, and one panel walk gave no gain against the control (ratios 3.33, 3.93 and 3.32). The panel measurement moves to Phase 21. Each Mac focused overview test takes 15.7 s alone (was 20.6 s), and the overview group passed 57/57 in 82.5 s. The same live script on the base and on this build gives equal frames: open zoom 5.781, assembly 0.278, Shape 1.602, Surface 0.279, Image Override 1.150, with 0 panics. The Camera Source focus warning and the assembly focus on the Viewfinder panel exist on the base, and the showrunner routed them to the assembly unit.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `prepare_focused_member_panel_size` calculates `focused_overview_frame`, and `frame_focused_overview_member` calculates it again on the same update, even when preparation changed no geometry. `focused_member_drawing_points` walks every entity in the world and checks whether the member owns it.
- **Change.** The user approved this on 2026-11-05: "yes app and text should stop doing the work twice". Reuse the frame when no geometry changed. Find the drawings through the existing ownership relations. The framed result stays the same.
- **Second cause.** While the camera moves, membership and focus usually stay the same. `present_member_overview` still collects member panels before it checks whether any plate is missing, and `conceal_overview_runs` scans all text runs and resolves their owner each update.
- **Second change.** The user approved this on 2026-11-05: "approved". Check for missing plates before collecting panels. Reconcile run visibility only when ownership, focus, authored visibility or the set of text runs changes. What the user sees stays the same.
- **Third cause.** `conceal_overview_drawings` runs every update while an overview is open and calls `place_overview_panel_board`, which collects all panels and calculates the seats of every member, even when no panel or member changed.
- **Third change.** The user approved this on 2026-11-05: "approved". The first build stored the panel measurement and rebuilt it when panel geometry, hierarchy, membership or focus changed. The stored result rebuilt on 320 of 320 updates, because mesh assets and panel descendant poses show a change on every update. It saved nothing, and concealment rose from 15.5 to 17.7 ms. The showrunner agreed on 2026-11-06 to remove it. A second build merged the two panel walks into one, and it showed no gain: concealment divided by the unchanged `route_sdf_batch_records` was 3.33 before, 3.93 with the stored result and 3.32 with one walk. The two walks measure different coverage, so the merge is removed too and the old measurement code stays. Phase 21 measures this cost again after the repeated writes stop.
- **Done when:** a focus calculates the frame once unless preparation changed geometry, no focus walk visits every entity, an update with no missing plate collects no panels, an update with no relevant change scans no text runs, and the two Mac focused overview tests pass and have per-system timing before (Phase 16) and after.

#### Work Order

**Goal:** the app and the tests stop doing this work twice.

**Spec:**
- Keep every assertion. The result on screen does not change.
- Use the relations that exist. Add no new ownership mechanism.

**Files:**
- `crates/hana/src/selection/patch_edit/session.rs`

**Workers:** 1 writer, the `implement` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter overview_tests` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 21: the writer that repeats equal poses each update

**Depends on:** Phase 20, which edits the same file and measures with the same probes.

**Status:** Done 2026-11-06. Each writer that repeated an equal value now compares first: the Shape control pose and material square scale in `tool/geometry.rs`, the jack affordance in `selection/arrange_jacks/affordance.rs`, the batch records in `hana_diegetic`, and the beam visibility in `show_beam.rs`. Two hidden pairs that undid each other are gone: `conceal_overview_drawings` against the geometry jack systems, and `keep_rear_card_face_depth` against `place_overview_panel_board`. Over 320 updates, equal observations fall to 0 (panel Transform 535, other Transform 668, Visibility 7925). Updates with a change: panel Transform stays 62, other Transform is 254, Visibility falls from 136 to 88. Speed shows no measured gain: the focused Mac test takes 15.8 s (was 15.7), and the overview group takes 80.8 s (was 82.5). The woken systems cost under 1 ms per update before this phase. The panel measurement gate is not applied: inputs change on 80 of 320 updates, and the gain is at most about 4.4 ms per update in a trace build. The gate needs a stored measurement and about nine signals. The user answered "drop" on 2026-11-06, so the gate is not built. Full tables are not kept in the plan.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the overview window, `Changed<Transform>` under a panel fires on 320 of 320 updates, and `Changed<Visibility>` fires on 320 of 320 updates across all entities. A writer that repeats an equal value wakes transform and visibility work for everything that reads it.
- **Change.** Name each writer with Bevy's change location tracking. Fix each writer that repeats an equal value at the writer, wherever it lives. Keep every write that changes a value. The showrunner ruled this on 2026-11-06.
- **Done when:** each writer is named with its file and line, each repeated write is gone, and a table gives the updates with a change and the cost of the woken systems before and after. The table also gives the panel measurement cost, and how many updates would still need it, so the third change of Phase 20 can be judged on numbers.

#### Work Order

**Goal:** an update that changes no pose writes no pose.

**Spec:**
- Measure first, on the overview window, with `--features bevy/track_location`.
- Compare values at the writer. Add no timing, counter or diagnostic to production code.
- Report the numbers to the showrunner.
- Put probes in `crates/hana/tests/assembly_face/overview.rs` and remove them before the checkpoint.

**Files:**
- `crates/hana/src/selection/patch_edit/session.rs`
- `crates/hana/tests/assembly_face/overview.rs`
- `crates/hana/src/tool/geometry.rs`
- `crates/hana/src/tool/mod.rs`
- `crates/hana/src/tool/rear_patch_panel/mod.rs`
- `crates/hana/src/selection/mod.rs`
- `crates/hana/src/selection/patch_edit/mod.rs`
- `crates/hana/src/selection/arrange_jacks/affordance.rs`
- `crates/hana_diegetic/src/render/batch_store.rs`
- `crates/hana_diegetic/src/render/panel_shapes/batching.rs`
- `crates/hana_diegetic/src/render/panel_text/batching.rs`
- `crates/hana_mimesis_tools/src/show_beam.rs`

**Workers:** 1 writer, the `implement` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter overview_tests` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 22: the float slider readout test and the close cable pixel test

**Depends on:** none.

**Status:** Done 2026-11-06. Mac, same selection and 12 threads: the slider test went from 27.41 s to 8.31 s, and the close cable test from 8.99 s to 3.29 s. The slider test removes `RenderApp` after its fixture and keeps all main schedules, because its checks read authored values and main-world field records. It uses component queries in place of whole-world scans. `capture_perspective_tube` waits on `wait_for_capture_pipelines` in place of 16 fixed updates, and all 15 call sites gain from it. The remaining slider time is the main schedules.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the natedev limit 4 full run of Phase 19 (log `20261106T113559-938880-3694`), `every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions` took 65.9 s and `a_close_cable_keeps_the_standard_materials_pixel_buckets` took 56.4 s. No earlier round has worked on either test. The four tests above them have had rounds: palette (Phase 11), every effect Add row (Phase 12), and the two registered tool tests.
- **The slider test.** It builds the `feedback_app` render app, but it reads only `ComputedDiegeticPanel` field records and the authored parameter value, and no pixels. It keeps every created tool, so the world grows with each kind. It scans the whole world with `iter_entities` for each parameter and each fraction, and it steps 2 frames per fraction.
- **The cable test.** It builds one render app for each of 8 settings (2 scales, 2 axes, 2 caps) and captures each one twice, with 16 updates before each capture.
- **Change.** Measure where the time goes first: app build, creation, each wait, each capture and each check. Then cut the largest measured costs in test code. Keep every assertion and every claim. A cost in a production system goes to the unit director, for a user question.
- **Done when:** each test passes with every assertion kept, and is measurably faster alone on the same machine, or the measurement shows no safe test-only cut and names the production cost.

#### Work Order

**Goal:** both tests are as fast as feasible, and still prove what they prove now.

**Spec:** the same seven rules as Phase 5x, for these tests. The slider test must still reach the production drag proposal boundary (`SliderChangeRequested`), the authored setting and the drawn tree refresh for every shipped float slider. The cable test must still compare real rendered pixels for all 8 settings.

**Files:**
- `crates/hana/tests/steady_readout_precision/mod.rs`
- `crates/hana/tests/cable_motion/pixels.rs`

**Workers:** 1 writer, the `implement` slot.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter every_shipped_float_slider --filter a_close_cable_keeps` green with no assertion edits, with each test's time before and after on the same machine in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter steady_readout_precision --filter conduit::motion::tests::pixels` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` green.

### Phase 23: the software renderer group limit of 8

**Depends on:** Phase 22, for the tree only.

**Status:** Done 2026-11-06. `.config/nextest.toml` now has `max-threads = 8` for `software-renderer` and `priority = 100` for `command-palette-reload`. The user answered "approve 8". The measurement is in Phase 19. If CI shows GPU memory failures, the limit goes back to 4. On 2026-11-06 CI run 42295850576 and the merge gate on 7e410c66f2 failed `rear_jack_pixels` tests with `OutOfMemory`, so checkpoint efed8fe08b (phase 23b, branch `tool-based-ui-build-speed-tests-limit4`) set the limit back to 4 by the showrunner's ruling. Another number needs a measured peak under load and the user's word.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The user answered the Phase 19 question: "approve 8". One full hana run on natedev took 1896 s at limit 4, and 1159 s at limit 8 with the reload tests first. Both passed 5133 of 5133.
- **Change.** Set `max-threads` of `test-groups.software-renderer` to 8, and give the `command-palette-reload` override `priority = 100`. Correct the comment that states the limit.
- **Done when:** the tests run under the new config, and the commit carries a `Change-Review:` line.

#### Work Order

**Goal:** full hana test runs use the limit the user approved.

**Spec:** apply the two lines in Change, the same as the Phase 19 limit 8 run. If CI shows GPU memory failures, the answer is to go back to 4, by the user's choice 1.

**Files:**
- `.config/nextest.toml`
- `docs/hana/frame-time-plan.md`

**Workers:** none; the unit director applies this approved config change.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter tool::command_palette::tests` green.

### Phase 24: render test apps that read no pixels

**Depends on:** Phase 23, for the tree only.

**Status:** Done 2026-11-06. Eleven tests now remove the render sub-app after their fixture, through `test_support::remove_render_sub_app`, and three earlier sites moved to it. Measured one at a time on the Mac: the changed tests take about 6 to 20 percent less time, and the three unchanged `opening_gap` tests stayed within 4 percent. Hover zoom 9.71 s to 7.76 s, the three translation drags about 5.9 s to 4.9 s, cross 4.08 s to 3.67 s. In a parallel run the same selection fell from 36.1 s to 25.0 s, which also includes lower contention. `shape_size_ranges` kept its render world, because its gain was 0.004 s. These cuts are much smaller than the 3.3 times of Phase 22, where the same removal came with narrower queries. The cross test keeps six apps, because the shared opening helpers need `RenderApp`.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 22 made the slider test 3.3 times faster on the Mac by removing the render sub-app after its render fixture. The test reads no pixels. A text search finds more tests with a render fixture and no pixel read, among them two of the slowest left in the Phase 19 natedev run: `open_cameras_translation_x_drags_after_continuous_hover_zoom_above_twelve_points` (48.4 s) and `closing_the_cross_around_any_face_keeps_every_cube_face_upright` (43.9 s).
- **Change.** Measure the tests in these files. Remove the render sub-app where a test reads no pixels, through one helper in `test_support`, and move the three current sites to that helper. Measure if the cross test can use one app for its six centres.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone with the same selection on the Mac, and each test left with its render world has a named reason.

#### Work Order

**Goal:** tests that read no pixels do not pay for a render world, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A check must still see real values after the removal. Change no production code.

**Files:**
- `crates/hana/tests/test_support/mod.rs`
- `crates/hana/tests/test_support/render_sub_app.rs`
- `crates/hana/tests/cameras_info_panel/member_sliders.rs`
- `crates/hana/tests/cable_motion/face_routes.rs`
- `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs`
- `crates/hana/tests/control_panel/opening_gap.rs`
- `crates/hana/tests/control_panel/face_layout.rs`
- `crates/hana/tests/steady_readout_precision/mod.rs`
- `crates/hana/tests/render_warmup/finer_units.rs`
- `crates/hana/tests/rear_jack_pixels/mod.rs`

**Workers:** impl for the tests and helper; review and review2 for the reviews.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter member_sliders --filter face_routes --filter frame_time_cables --filter shape_size_ranges --filter opening_gap --filter closing_the_cross`, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter member_sliders --filter face_routes --filter frame_time_cables --filter shape_size_ranges --filter opening_gap --filter closing_the_cross --filter steady_readout_precision --filter finer_units --filter rear_jack_pixels` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 25: the G framing tests

**Depends on:** Phase 24, for the tree only.

**Status:** Done 2026-11-06. The selection waits and the G wait in `fixture.rs` now end when production reports that the selection animation or the camera move is complete. They keep their limits of 60 and 80 updates, and all assertions stay. The tests that hold a camera pose after G keep their 80-update windows. One at a time on the Mac, the trial of these waits took the module from 40.654 s to 30.958 s (-24 percent), with the controls within +1.5 percent. The radius test rose 0.18 s in that trial, and the source gives no cause. The timing run of the final helper shared the Mac with other work, so it is not a time alone: the module took 65.033 s and the three controls 50.523 s, against 40.654 s and 22.857 s before. Against the controls the module is 28 percent faster, which agrees with the trial. The cost that stays is the assembly open wait, 3.5 to 4.3 s over 64 to 99 updates on the Mac. It stays because the update itself is slow. The question about `sync_frame_time_stock_presentation` and `conceal_overview_drawings` is on the production's list.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of 2026-11-06 at 17:02 EST (Bevy 0.20.1, 12 threads, 2115 s, 5119 of 5119), `camera::zoom_to_target::tests::g_framing` costs the most of any module: 13 tests, 946 s in sum. `g_in_a_frame_time_overview_tracks_the_moved_member_with_one_framing_owner` is the slowest test in the run at 199.4 s. Four more take 94 to 125 s. No earlier phase in this plan touched them. Their fixture draws nothing (`backends: None`), so the cost is in the main schedules. Where the time goes in those schedules is not measured.
- **Change.** Measure each test alone on the Mac, and measure what each stage of the fixture costs. Remove the largest costs first: repeated app builds, fixed frame counts where a condition can end the wait, and systems a test does not need.
- **Done when:** every test in the module passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the G framing tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code.

**Files:**
- `crates/hana/tests/g_framing/mod.rs`
- `crates/hana/tests/g_framing/fixture.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter g_framing --filter opening_gap`, one at a time, with each test's time before and after in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter g_framing` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 26: why a loaded run costs 19 times the alone cost

**Depends on:** Phase 25, for the tree only.

**Status:** Done 2026-11-06. `test_support::step_frame` now sets each test app's schedules to the single-threaded executor before its first frame, and it creates the compute task pool that the default executor would create. Production keeps its executors. On a fixed selection of 52 tests on the Mac, the summed test time was 1428.5 s with 12 tests at once and 288.2 s with one at a time, so concurrency multiplied the cost by 5. At 12 at once, the single-threaded executor took the selection's wall time from 160.4 s to 94.0 s (-41 percent). One thread for each task pool gave 97.4 s, but the G tests became slower, so that change is not kept. The full hana run on the Mac then took 941.2 s, 5119 of 5119, with 5506 test-seconds in sum, against 2115 s and 22140 test-seconds on 2026-11-06 at 17:02 EST. That earlier run had a software-renderer group limit of 8, and this one has 4. The slowest test is now `startup_palette_and_screen_overview_keep_log_in_plain_words` at 60.6 s. Tests that call `app.update()` directly keep the multi-threaded executor.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The cause is not measured. In the full Mac run of 2026-11-06 at 17:02 EST, `g_in_a_frame_time_overview_tracks_the_moved_member_with_one_framing_owner` took 199.4 s, and 10.43 s alone. That test uses `backends: None`, so it uses no GPU. The `g_framing` module took 946 s in that run and 40.65 s alone. `repair_three_every_effect_add_row` took 187.5 s in that run and 25.6 s alone. The Mac has 64 GiB, 12 cores and no swap in use, so the loss is not memory. Work on one test at a time cannot reach a loss of this size, and a wall time gain here reaches every test.
- **Change.** Measure the loss on one fixed selection as test concurrency changes. Then try each candidate cause, one at a time: Bevy task pools sized for the whole machine in each test process, the multi-threaded schedule executor, and the test count at once. Keep what lowers the wall time of the selection and the same way in a full hana run.
- **Done when:** the loss has a measured cause or a measured list of what it is not, and each change kept has a measured wall time gain on the Mac.

#### Work Order

**Goal:** a full hana test run on the Mac takes less wall time, because each test costs nearer its alone time.

**Spec:** change no production code and no assertion. Each number comes from a named Mac run. A run that shared the Mac with other work does not count as a time. A change to the number of tests at once goes to the unit director with its numbers and is not applied by a worker. A production cost goes to the unit director with its numbers.

**Files:**
- `.config/nextest.toml`
- `crates/hana/tests/test_support/mod.rs`

**Workers:** impl for the measurement and the test support change; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter g_framing --filter frame_time_assembly --filter landing_geometry --filter repair_three` for each trial, with wall time and summed test time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana` once on the final tree when a change is kept, with wall time against the 2115 s run and its limit named.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean when a file other than Markdown changes.

### Phase 27: overview systems work only on change

**Depends on:** Phase 26, for the tree only.

**Status:** Done 2026-11-07. `sync_frame_time_stock_presentation`, the panel board and frame placement, the plate feedback and `conceal_overview_drawings` now each run only when an input they read changed. Their run conditions read change ticks, asset changes and removed components, and store no copy of an input. The Frame time border, word and panel scans use marker queries in place of `iter_entities`; the hidden list was already a `HashSet`. On natedev with the trace, the opening Frame time update went from 99.4 ms to 79.0 ms: stock 19.5 ms to 2.8 ms, concealment 12.3 ms to 1.2 ms. With the timing probe, a settled Frame time overview update went from 87.0 ms to 31.8 ms. On the Mac, the 306 overview tests went from 253.2 s to 232.7 s, and the full hana run passed 5119 tests in 1010.7 s. No test or assertion changed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** A natedev trace of the 99 updates that open the Frame time assembly gave `sync_frame_time_stock_presentation` 20.1 ms per update and `conceal_overview_drawings` 11.6 ms per update, out of 102.7 ms per update with trace cost. Both are exclusive systems in `crates/hana/src/selection/patch_edit/session.rs`, and both do their whole work on each update while an overview is open. `conceal_overview_drawings` scans every entity with `iter_entities` for the Frame time scope and tests membership with a `Vec` lookup in a loop.
- **Change.** The user answered "yes" on 2026-11-06: "sync_frame_time_stock_presentation and conceal_overview_drawings run only when their inputs change, a marker query in place of iter_entities, a set in place of the Vec lookup. Every overview test passes; measure update cost before and after."
- **Done when:** both systems skip their work on an update where no input changed, every overview test passes with every assertion kept, and the update cost of the open overview is measured before and after on the same machine.

#### Work Order

**Goal:** an open Frame time or Screen overview costs less on each update, and the user sees the same overview.

**Spec:**
1. Measure first. Trace the open wait and the settled overview on natedev, and time the overview tests one at a time on the Mac. Record the per-update cost of both systems and of the whole update.
2. `sync_frame_time_stock_presentation` runs only when an input it reads changed. Name each input. A run condition that reads change ticks or a changed marker is the form to prefer; a stored copy of the inputs is not.
3. `conceal_overview_drawings` does its scans only when an input changed. It also places the panel board, the plate feedback and the frame drawings; each of these keeps working when its own input changes. Replace the `iter_entities` scan with a query on the marker or component the filter tests. Replace the `Vec` membership test with a set.
4. Restoring the drawings when the overview closes still happens on the update the scope ends.
5. Keep every assertion. A test that fails shows a missed input: add the input to the condition, and do not change the test.
6. Name each tuning value once. Write no duplicated helper.

**Files:**
- `crates/hana/src/selection/patch_edit/session.rs`

**Workers:** impl for the change and the measurements; review with the adversary and contract lenses, because this phase changes production code.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter frame_time_assembly --filter assembly_face_tests --filter screen_assembly --filter g_framing`, before and after, with each test's time and the per-update cost in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --features bevy/track_location,bevy/trace_chrome --local "the trace measures natedev cost and needs its NVIDIA GPU" --filter <one open Frame time overview test>`, before and after.
- `bash ~/.claude/scripts/direct/verify.sh test hana` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 28: the startup palette log test and the placement disk framing run

**Depends on:** Phase 27, for the tree only.

**Status:** Done 2026-11-07. Alone on the Mac, `startup_palette_and_screen_overview_keep_log_in_plain_words` went from 43.5 s to 26.0 s: each of the 79 creations now waits for its construction and rear panel to be ready, in place of 16 fixed frames, and the Screen overview waits for `open_pose_is_settled`. The 14 framing run tests each went down by 23 to 75 percent; the slowest two went from 8.7 s and 8.5 s to 2.9 s and 2.1 s. They wait for landing publication and camera playback to finish, and reuse `landing_geometry::settle_landing`, which keeps each wait's elapsed time with 50 ms updates. `LandingFixture::settle` now uses that helper too, so it keeps 800 ms with 18 updates in place of 80. The two-second waits that a test's claim needs stay. Every assertion stays; no test was split, merged or removed. The startup palette test and `every_registered_tool_creation_draws_its_body` check different things and both stay. All 159 placement disk and unfold tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of Phase 27 (2026-11-07 at 00:57 EST, 12 threads, 1010.7 s, 5119 of 5119), two items lead the rank outside demo-unit's files. `startup_palette_and_screen_overview_keep_log_in_plain_words` (`crates/hana/tests/unfold/mod.rs`) took 60.1 s; it creates every palette tool and effect one at a time with 16 frames each, then opens a Screen overview for 64 frames. `placement_disk::tests::framing_run` is the largest module after `rear_jack_pixels`: 14 tests, 232 s in sum, 16.6 s each on average; `placement_disk_five_adds_two_seconds_apart_keep_every_landed_tool_in_view` took 44.9 s and `placement_disk_user_pan_after_three_adds_starts_a_new_framed_set` 36.7 s. Where the time goes in each is not measured. `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`, 34.5 s) also creates every tool; whether the two tests repeat one proof is not checked.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated app builds, fixed frame counts where a condition can end the wait, and systems a test does not need. If two tests prove the same thing, report it with the overlap; removal needs an Assertion-Change ruling.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the startup palette log test and the placement disk framing run tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. `crates/hana/tests/placement_disk/demo_kit.rs` is demo-unit's and stays untouched. A change to a shared placement disk fixture under `crates/hana/tests/placement_disk/fixtures` is named before it is made, and every placement disk test passes after it.

**Files:**
- `crates/hana/tests/unfold/mod.rs`
- `crates/hana/tests/placement_disk/framing_run.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter startup_palette_and_screen_overview_keep_log_in_plain_words --filter framing_run`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk --filter unfold` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 29: the settled open pocket tests and the Cameras info panel usability tests

**Depends on:** Phase 28, for the tree only.

**Status:** Done 2026-11-07. On the Mac, the 26 tests of the two modules went from 37.6 s to 22.2 s as one group with 12 at once. The Cameras info panel `open` helper now steps 50 ms updates until the open-pose signal reports completion, then restores the test's time strategy. Screenshot capture waits two updates in place of eight, and the pointer, hover and overview-click waits use one update. Tests that read only main-world data remove the render sub-app, after any pixel assertion. Alone, `every_open_cameras_member_takes_selection_from_the_overview` went from 15.3 s to 5.8 s, and the hover test from 11.7 s to 6.4 s. The six settled pocket tests stay at about 6.3 s each and their source is unchanged. Their fixture has no render sub-app and no camera animation driver, so the cost is 60 fixed updates of main-world work. Every assertion, test name and observation window stays. All 92 pocket, Cameras info panel and frame_work tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of Phase 27 (2026-11-07 at 00:57 EST, 12 threads, 1010.7 s), `tool::pocket_quiet_frames` took 120 s for 8 tests, 15.0 s each on average: six tests that start from `settled_open_pocket` took 17.1 to 19.3 s each. `settled_open_pocket` opens the Screen patch universe and steps a fixed `60.max(SCREEN_OPEN_FRAMES)` frames at 50 ms. `tool::cameras_info_panel::tests::usability` took 135 s for 18 tests; seven took 9.6 to 19.0 s each. No earlier phase in this plan changed either module. Where the time goes in each is not measured.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated app builds, fixed frame counts where a condition can end the wait, and systems a test does not need.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the settled open pocket tests and the Cameras info panel usability tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. A change to a shared fixture (`frame_work`, `crates/hana/tests/cameras_info_panel/fixture.rs`) is named before it is made, and every test that uses it passes after it. The pocket tests prove that a settled pocket does no repeated work in a frame: a wait that ends on a condition must still reach the settled state the test reads.

**Files:**
- `crates/hana/tests/pocket_quiet_frames/mod.rs`
- `crates/hana/tests/cameras_info_panel/usability.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter pocket_quiet_frames --filter cameras_info_panel::tests::usability`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter pocket_quiet_frames --filter cameras_info_panel --filter frame_work` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 28b: the landing fixture waits for the landing to finish

**Depends on:** Phase 29, for the tree only.

**Status:** Done 2026-11-07. The tree merges `init/catalyst` at `0559304e3c` (demo P36). `LandingFixture::settle` now calls `landing_geometry::finish_landing`, which steps 50 ms updates until production removes `LandingInProgress`, with a limit of 200 updates that fails the test with a clear message. The test-only accessor `PlacementDisk::has_landing_in_progress` reports it, beside `has_pending_landing`. The Add and delete waits in `landing_geometry.rs` and `framing_run::finish_landing_frame` use the same signal, so no landing wait depends on the hold or glide times. The two-second camera waits stay, because the camera settles after the landing. On the Mac the 59 landing fixture tests went from 47.5 s to 38.1 s as one group; the 31 `add_lands_on_its_face` tests each went from about 2.0 s to 1.3 s. All 163 placement disk and unfold tests pass with every assertion kept.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 28 (`ed2e427cbd`) made `LandingFixture::settle` in `crates/hana/tests/placement_disk/landing.rs` call `landing_geometry::settle_landing(&mut self.app, LANDING_ADD_WAIT)`, a fixed 800 ms of elapsed time. Demo P36 (`0559304e3c`) changed the landing: after the frame commit the disk holds `LANDING_HOLD_SECONDS` (0.3 s) and glides `LANDING_MOVE_SECONDS` (0.45 s), and its `settle` steps until `PlacementDisk::has_pending_landing` is false and then for the hold and the glide. The two changes conflict in `settle`. The showrunner holds Phase 28 until `settle` waits for the landing to finish, so that a later change to the hold or the glide needs no test edit.
- **Change.** Merge `init/catalyst` at `0559304e3c`; the merge takes the P36 body of `settle`. Then `settle` steps 50 ms updates until no landing is in progress: no pending seating or frame commit, and production has removed its `LandingInProgress` state. A `#[cfg(test)]` accessor beside `PlacementDisk::has_pending_landing` in `crates/hana/src/placement_disk/landing.rs` is allowed when no existing signal reports this.
- **Done when:** every placement disk and unfold test passes on the merged tree with every assertion kept, and `settle` has no fixed duration that a change to the landing times can break.

#### Work Order

**Goal:** `LandingFixture::settle` ends when the production landing has finished, with as few updates as the landing needs.

**Spec:** the seven rules of Phase 5x. The wait has a limit that fails the test with a clear message when the landing never finishes. The only production change allowed is the `#[cfg(test)]` accessor above.

**Files:**
- `crates/hana/tests/placement_disk/landing.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/src/placement_disk/landing.rs`

**Workers:** impl; no review, because the only production change is a test-only accessor.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk --filter unfold` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 30: the two slow landing geometry tests, the math selection tests and the close control test

**Depends on:** Phase 28b, for the tree only.

**Status:** Done 2026-11-07. Alone on the Mac, `the_close_control_lines_up_with_the_card_controls` went from 18.7 s to 4.7 s: its geometry checks found the camera and each jack with a scan of every entity for each vertex, and now read them once per measurement. The two slow landing geometry tests went from 15.3 s and 16.0 s to 11.7 s and 12.0 s: after Home, the orbit change and each Add they wait for `framing_run::finish_landing_frame` in place of fixed 3 s and 2 s waits. The math selection glow test went from 6.6 s to 5.8 s and the picking test from 4.0 s to 1.8 s: creation waits for native construction and rear-panel readiness, two publication updates replace longer fixed waits, and the picking test removes the render sub-app. The cost that stays in the landing tests is ten Adds on the loaded demo scene with 50 ms updates through seating, glide and camera playback. Every assertion stays; no test was split, merged or removed. All 328 placement disk, math selection and assembly face tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of Phase 27 (2026-11-07 at 00:57 EST, 12 threads, 1010.7 s), the slowest tests that no phase of this plan has treated are: `placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view` 29.8 s and `placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views` 28.5 s in `landing_geometry.rs`; `math_and_native_control_bodies_draw_glow_only_while_selected` 27.9 s and `math_and_native_control_panel_picks_reach_bodies_without_stealing_jack_presses` 18.0 s in `math_selection`; and `the_close_control_lines_up_with_the_card_controls` 26.9 s in `card_layout`. After Phase 28b, the two landing geometry tests still take 17.7 s and 16.8 s alone on the Mac, against about 3 s for their neighbours. `demo_kit.rs` is demo-unit's and stays out. Where the time goes in each test is not measured.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated app builds, fixed frame counts where a condition can end the wait, and systems a test does not need.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** these five tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. A change to a shared fixture is named before it is made, and every test that uses it passes after it.

**Files:**
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/tests/math_selection/mod.rs`
- `crates/hana/tests/assembly_face/card_layout.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter placement_disk::tests::landing_geometry --filter math_selection_tests --filter assembly_face_tests::card_layout`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk --filter math_selection_tests --filter assembly_face_tests` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 31: the six slowest render warmup tests

**Depends on:** Phase 30, for the tree only.

**Status:** Done 2026-11-07, with a small gain. Alone on the Mac, `a_save_after_the_warmup_differs_only_in_the_tool_id_counter` went from 10.5 s to 9.2 s: its cold app removes the render sub-app and takes one construction update before the save, in place of one update for each warmed update. `assert_cleanup_still_covers_the_scene` in `finer_units.rs` runs its three readiness systems with `run_system_cached`. The other five tests are unchanged, and their times moved within noise. The cost that stays is the warmup itself: about 0.2 s for each warming update with the real render app (10.3 s over 43 updates in the saved launch test), which these tests read. The two pipeline tests use different command orders, and the two save tests check different contracts, so all stay. Every assertion stays. All 86 render warmup tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The full Mac run of 2026-11-07 at 06:50 EST (12 threads) passed 5127 tests in 913.7 s, against 1010.7 s after Phase 27. `render_warmup::tests` holds 64 tests and 233.0 s. Its six slowest take 18.1 to 22.1 s each: `a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection` 22.1 s, `creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline` 21.1 s, `a_save_after_the_warmup_differs_only_in_the_tool_id_counter` 20.7 s, `creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline` 19.8 s, `stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness` 18.4 s, and `deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render` 18.1 s. Phase 24 removed the render sub-app from the render warmup tests that read no render state; these six read pipelines or render readiness. Where the time goes in each is not measured. The slower `demo_kit`, landing geometry, registered body and repair-three tests were treated before or belong to demo-unit.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated warmups and app builds, fixed frame counts where a condition can end the wait, and systems a test does not need.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the six slowest render warmup tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. A change to a shared render warmup fixture is named before it is made, and every render warmup test passes after it. A test that proves pipelines or render readiness keeps the render sub-app.

**Files:**
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/render_warmup/native_creation.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter render_warmup::tests`, before and after, with each changed test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 32: the board feedback tests, the close return test and the slow member drag tests

**Depends on:** Phase 31, for the tree only.

**Status:** Done 2026-11-07. On the Mac the 17 tests in scope went from 39.0 s to 33.8 s as one group with 12 at once. Fixed frame waits gave way to waits for the state each test reads, through one bounded `wait_for_assembly_presentation` in `assembly_face/mod.rs` with a limit of 240 updates. Alone, `close_draws_the_screen_as_it_was_before_open` went from 14.3 s to 6.3 s (it waits for `open_pose_is_settled`), the seated cables test from 11.3 s to 3.2 s (`cable_route_is_settled`), the route test from 12.0 s to 4.5 s (`settle_focused_member`) and the focus and close outline test from 9.6 s to 5.6 s (the outline state it asserts). The costs that stay are measured: ten identity-order opens (11.0 s), pixel reads and reverse views in the hover test (5.0 s), and eight nested opens in `member_two_turned_assemblies_deep_tracks_the_pointer_each_frame` (14.2 s), which the drag assertions read. The `member_kinds.rs` edit showed no gain and was not kept. Every assertion and test name stays. All 234 assembly face and selection drag tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of 2026-11-07 at 06:50 EST (12 threads, 5127 tests, 913.7 s), the slowest tests that no phase of this plan has treated, outside demo-unit and cables-unit files, are these:
  - `board_feedback_tests` in `crates/hana/tests/assembly_face/board_feedback.rs`: 8 tests, 95.7 s, from 7.5 s to 17.1 s each. The slowest is `mac_overview_cell_assignment_repeats_in_saved_identity_chain_order`, 17.1 s. Phase 5s treated only `mac_overview_focus_and_close_restore_native_outline_boundaries`, now 12.0 s.
  - `close_draws_the_screen_as_it_was_before_open` in `crates/hana/tests/assembly_face/close_return.rs`, 17.6 s.
  - `member_two_turned_assemblies_deep_tracks_the_pointer_each_frame`, 20.3 s, and `every_cameras_member_kind_follows_pointer_from_front_and_back`, 8.5 s, in `crates/hana/tests/selection_drag/member_kinds.rs`.
  Where the time goes in each is not measured.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated stage builds, fixed frame counts where a condition can end the wait, render work a test does not read, and systems a test does not need.
- **Done when:** every test in scope passes with every assertion kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the tests in scope are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. A change to a shared fixture in `crates/hana/tests/assembly_face/mod.rs` or `crates/hana/tests/selection_drag/mod.rs` is named before it is made, and every test of that folder passes after it. A test that reads drawn pixels keeps the render sub-app.

**Files:**
- `crates/hana/tests/assembly_face/board_feedback.rs`
- `crates/hana/tests/assembly_face/close_return.rs`
- `crates/hana/tests/selection_drag/member_kinds.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter board_feedback_tests --filter close_return --filter stage_placement::member_kinds`, before and after, with each changed test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests --filter selection_drag` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 33: the demo kit effect Adds test

**Depends on:** Phase 32, for the tree only.

**Status:** Done 2026-11-07. Alone on the Mac, `placement_disk_demo_kit_effect_adds_stay_near_the_view_without_clearance_refusals` went from 18.2 s to 15.2 s, not from 240 s; the four demo kit tests went from 23.0 s to 17.1 s as one group. Each Add now calls `add_without_stepping` and waits for the landing to end through `finish_landing` in `landing_geometry.rs`, which now takes a time step: the demo kit tests step 250 ms (`Time<Virtual>::max_delta()`), and its other callers keep 50 ms. A wait for seating alone failed two restore checks, so the test waits for the landing to end. Kit load waits for scene commit and the active ready phase in place of 20 fixed updates, and the render work the tests do not read is removed. The cost that stays is 12.7 s of landing completion over 57 effect Adds, about 0.22 s each, which larger steps did not cut. Every assertion and command stays. All 128 placement disk tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The showrunner reports that `placement_disk_demo_kit_effect_adds_stay_near_the_view_without_clearance_refusals` in `crates/hana/tests/placement_disk/demo_kit.rs` takes over 240 s. In the full Mac run of 2026-11-07 at 06:50 EST it took 47.3 s. The three other demo kit tests took 15.1 s, 8.3 s and 7.1 s. Each test loads the demo kit once, then for each palette command runs the Add, ten 50 ms updates, the landing checks and a restore. Where the time goes is not measured.
- **Change.** Measure the test alone on the Mac, with its stages: app build, kit load, and for each command the Add, the waits, the checks and the restore. Remove the largest costs first: fixed frame counts where a condition can end the wait, render work the test does not read, and repeated work for each command.
- **Done when:** the four demo kit tests pass with every assertion and every command kept, the effect Adds test is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the demo kit tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. `demo_kit.rs` is shared with demo-unit; the berth reservation covers it. A change to a shared fixture in `crates/hana/tests/placement_disk/landing.rs`, `interaction.rs`, `lifecycle.rs` or `mod.rs` is named before it is made, and every placement disk test passes after it.

**Files:**
- `crates/hana/tests/placement_disk/demo_kit.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter demo_kit`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 34: remove the shader record-writing helpers

**Depends on:** Phase 33, for the tree only.

**Status:** Done 2026-11-07. `ShaderRecord::record`, `record_linked`, `finish` and `finish_in`, the `HANA_SHADER_RECORD_DIR` writing path, `schema.rs`, `types.rs` and the `serde_json` edge of `hana_shader_testing` are gone: 1360 lines removed, 74 added. Eight tests that only proved record writing are removed: `linked_order_preserves_parent_shader_records`, `shader_variants_resource_types_use_stable_wgsl_names`, `shader_variants_store_shared_contract_once_and_preserve_definition_kinds`, `shader_variants_merge_crates_and_replace_only_owned_entries`, `shader_variants_unknown_resource_type_reports_root_and_type`, `shader_variants_normal_record_skips_output_validation`, `shader_variants_ids_stay_stable_when_another_variant_is_added` and `shader_variants_keep_each_variant_on_one_line`. Together they took 3.98 s of test time on the Mac, 3.54 s of it the linked order test. Every shader validation, contract check and saved-record read stays, and the saved `variants.json` and `linked.sha256` are unchanged. The build time saved is not measured: the before runs compiled dependencies, so their build times do not compare. All 2811 tests of the six packages pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The user ruled on 2026-11-06 that the shader record-writing test helpers go. The showrunner passed this last hana-migration task to this unit on 2026-11-07. The helpers are `ShaderRecord::record`, `record_linked`, `finish` and `finish_in` in `crates/hana_shader_testing/src/lib.rs`, with the `HANA_SHADER_RECORD_DIR` writing path. Six test files and `crates/hana_liminal/src/shader_variants/` call them.
- **Change.** Remove the four helpers, the writing path, and the tests that only write records, such as `linked_order_preserves_parent_shader_records`. In each caller, remove only the record-writing calls. Every shader validation, every contract check and every check that reads a saved record stays and still runs. The saved `variants.json` and `linked.sha256` files stay. Remove code in `hana_shader_testing` that has no caller after the removal. Update `docs/hana/as-built/bevy-020.md` and `docs/hana/bevy-020-unit-migration-guide.md`, which describe `finish_in`.
- **Done when:** no record-writing helper, call or test remains; every read check still runs and passes; the compile time and test time saved are measured; and each removed test is listed by name.

#### Work Order

**Goal:** the shader tests keep every check that reads a saved record and stop writing records.

**Spec:** showrunner rulings of 2026-11-07: remove `record_linked` and the `HANA_SHADER_RECORD_DIR` writing path too; keep the saved records; remove only the record-writing calls in callers. Change no production behaviour. A removed test is listed with its name and what it proved.

**Files:**
- `crates/hana_shader_testing/src/lib.rs`
- `crates/hana_shader_testing/src/directory.rs`
- `crates/hana_shader_testing/src/schema.rs`
- `crates/hana_shader_testing/Cargo.toml`
- `crates/hana_diegetic/tests/shader_variants.rs`
- `crates/hana_effects/tests/linked_order.rs`
- `crates/hana_effects/tests/shader_variants.rs`
- `crates/hana_mimesis_tools/tests/shader_variants.rs`
- `crates/hana_origami/tests/shader_variants.rs`
- `crates/hana_liminal/src/shader_variants/mod.rs`
- `crates/hana_liminal/src/shader_variants/contracts.rs`
- `docs/hana/as-built/bevy-020.md`
- `docs/hana/bevy-020-unit-migration-guide.md`

**Workers:** impl; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test <package> --mac "the time comparison needs one machine" --no-cache` for each of `hana_shader_testing`, `hana_diegetic`, `hana_effects`, `hana_liminal`, `hana_mimesis_tools` and `hana_origami`, before and after, with build and test seconds in the summary.
- `bash ~/.claude/scripts/direct/verify.sh lint` clean for each changed package.

### Phase 35: the control panel opening gap tests

**Depends on:** Phase 34, for the tree only.

**Status:** Done 2026-11-07. On the Mac the three opening gap tests went from 10.5 s to 2.9 s as one group with 12 at once. Alone, `control_panel_opening_leaves_a_drawn_info_card_gap_at_both_home_window_sizes` went from 7.4 s to 1.6 s and `home_cross_leaves_at_least_one_drawn_info_card_gap_at_both_window_sizes` from 7.5 s to 2.5 s. Each test now reuses one rendered app for both window sizes and restores its layers between them, and the Home waits end on the camera, opening and fold signals with the app's maximum virtual time step, then restore the earlier time strategy. Alone, `annunciator_whole_fault_card_is_drawn_inside_home_and_clear_of_the_cube` stays at about 6.3 s; its measured stages fell from 6.3 s to 2.4 s, so its remaining cost is outside the measured stages. Rendering and pixel reads stay, because the gap checks read drawn pixels. All 14 assertions stay. All 113 control panel tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac run of 2026-11-07 at 06:50 EST (12 threads, 5127 tests, 913.7 s), the slowest tests that no phase of this plan has treated, outside demo-unit and cables-unit files, are the three tests in `crates/hana/tests/control_panel/opening_gap.rs`, 67.0 s in all: `home_cross_leaves_at_least_one_drawn_info_card_gap_at_both_window_sizes` 28.4 s, `annunciator_whole_fault_card_is_drawn_inside_home_and_clear_of_the_cube` 21.5 s and `control_panel_opening_leaves_a_drawn_info_card_gap_at_both_home_window_sizes` 17.1 s. Each reads drawn pixels at two window sizes. Where the time goes is not measured.
- **Change.** Measure each test alone on the Mac, and measure what each stage costs. Remove the largest costs first: repeated app or scene builds, fixed frame counts where a condition can end the wait, and systems a test does not need.
- **Done when:** every test in scope passes with every assertion and window size kept, each test changed is measurably faster alone on the Mac with the same selection, and each cost that stays has a named reason.

#### Work Order

**Goal:** the opening gap tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the same seven rules as Phase 5x, for these tests. A production cost goes to the unit director with its numbers. Change no production code. These tests read drawn pixels, so they keep the render sub-app. A change to a shared fixture in `crates/hana/tests/control_panel/mod.rs` is named before it is made, and every control panel test passes after it.

**Files:**
- `crates/hana/tests/control_panel/opening_gap.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter opening_gap`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter control_panel` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 36: the demo kit effect Adds test after demo 36c

**Depends on:** Phase 35, for the tree only.

**Status:** Done 2026-11-07, with no code change. On the tree with demo 36c, an uninstrumented Mac run of `--filter demo_kit`, which shared the Mac at 6 of 12 test threads, measured the effect Adds test at 12.3 s in the group of four, under the 17.1 s target; native tools took 5.7 s, surfaces and assemblies 3.9 s and info panels 3.7 s. A stage probe found that seating ends after 0.5 s of virtual time for 56 of the 57 effect Adds and after 1.0 s for Posterize; no Add reaches the 5 s ceiling. So 36c adds no fixed wait, and the 31.1 s and 24.3 s runs that opened this phase did not recur. The same unchanged tree later took 72.2 s for the effect test with no sharing line; builds found that an interactive demo at 220 to 250% CPU, and other test runs loaded the Mac from 22:21 to 22:36, and the Mac was on battery at 22:37. A single Mac run of these tests does not show a regression. Every check and command stays. All 133 placement disk tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Demo 36c (init/catalyst 9788655119) ends placement disk seating when the drawing is steady, with a 5 s time ceiling. After it, two Mac runs of `--filter demo_kit` on 2026-11-07 measured `placement_disk_demo_kit_effect_adds_stay_near_the_view_without_clearance_refusals` at 31.1 s and 24.3 s as a group of four, against 17.1 s at the Phase 33 checkpoint. The other three demo kit tests moved within noise. The test runs 57 effect Adds. Where the added time goes is not measured.
- **Change.** Measure the stages first. Remove the added cost in the test where the test can wait for the state it reads. The showrunner asks for 17.1 s or less as a group.
- **Done when:** the four demo kit tests pass with every check and command kept, the effect Adds test is back to 17.1 s or less on the Mac with the same selection, or the cost that stays is named with its numbers and its production source.

#### Work Order

**Goal:** the effect Adds test is back to its Phase 33 time, and every check still proves what it proves now.

**Spec:** the same seven rules as Phase 5x. Change no production code. `crates/hana/src/placement_disk/appearance.rs` belongs to demo-unit, which works on its Phase 37: if the cost is in app code there, such as the seating sample check, stop and report it to the unit director with its numbers. A change to a shared fixture in `crates/hana/tests/placement_disk/landing.rs`, `landing_geometry.rs`, `interaction.rs`, `lifecycle.rs` or `mod.rs` is named before it is made, and every placement disk test passes after it.

**Files:**
- `crates/hana/tests/placement_disk/demo_kit.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter demo_kit`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 37: the jack controls cable size tests and the float slider test, fourth pass

**Depends on:** Phase 36, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac through the phase, so every timing ran on natedev, twice before and twice after. The two before runs shared natedev (16 of 32 and 8 of 32 test threads); the two after runs printed no sharing line. `every_registered_tool_kind_has_see_through_jack_panel_bodies` went from 11.0 s and 16.1 s to 2.2 s and 3.0 s: it settles the transparent tools together, 4 updates in place of 328. The float slider test went from 19.2 s and 30.6 s to 16.7 s and 16.9 s: it deletes each tool after its audit and ends each creation wait on construction and rear reconciliation, 80 updates in place of 240. Its 752 proposal updates stay, because the authored value and the drawn field must refresh. The four cable batch tests now use component queries in place of world scans and a balanced batch split; the stage probe found their update time fell from 60.4 s to 53.1 s in total, but their wall times (12.1 s to 14.6 s after, 11.3 s to 24.0 s before) show no gain the shared before runs can prove. The three-sample cable rule stays. All assertions, 100 kinds, 428 cable inputs and the complete-assignment guard stay. All 208 jack controls tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The full Mac rank run of 2026-11-07, started at about 23:03 EST, took 3007 s for 5136 tests, against 913.7 s in the run of 06:50; an interactive demo ran on the Mac at about 240% CPU. Divided by the 3.6 load ratio, these tests rank high: `cable_keeps_tool_size_for_registered_kind_batch_two` 28.3 s (06:50: 16.8 s), `every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions` 40.4 s (06:50: 21.2 s), `every_registered_tool_kind_has_see_through_jack_panel_bodies` 22.9 s (06:50: 14.1 s), and batches four, three and one at 18 to 20 s. The five `cable_keeps_tool_size` tests hold 388 s of loaded test time. Phases 5h, 5m and 5w treated the batch tests; Phase 22 treated the slider test. Where their time goes now is not measured.
- **Change.** Measure each test alone and its stages, on a quiet Mac. Then cut the largest measured costs in the test code.
- **Done when:** the six tests pass with every assertion, kind and input kept, and each is faster with the same selection on the same machine, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the six tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x. Change no production code. A timing comparison runs only when no interactive Hana runs on the Mac, and both runs use the same power source.

**Files:**
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`
- `crates/hana/tests/steady_readout_precision/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter cable_keeps_tool_size --filter steady_readout_precision`, twice before and twice after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter jack_controls` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 38: the crowded device chooser tests, the info panel backs test and the loaded device reports test

**Depends on:** Phase 37, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac, so the timing ran on natedev with 32 threads and no sharing line, one run before and one after; natedev shared its threads in 8 of 9 other before runs. `closing_a_crowded_device_chooser_restores_the_prior_view` went from 19.1 s to 10.1 s and `a_crowded_output_opens_through_the_declared_choose_device_command` from 17.4 s to 9.8 s: the chooser waits now publish the queued requests and end when the camera finishes, 11 updates in place of 180 for opening and closing. `info_panels_show_plain_backs_and_front_words_at_home` went from 34.1 s to 7.2 s: one renderer serves all six cards, 1 render app in place of 18, with all 18 pixel reads kept. `loaded_device_reports_distinguish_unselected_unobserved_absent_and_later_present_for_both_load_origins` went from 15.3 s to 12.2 s: both load origins share one authored save and keep separate load apps, 84 presentation updates in place of 96. The card framing, assembly opening and presentation waits stay, because the fixture must publish and reconcile. All assertions, device states and load origins stay. All 233 tests of the three folders pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, these are the slowest tests that no earlier phase treated: `closing_a_crowded_device_chooser_restores_the_prior_view` 25.4 s and `a_crowded_output_opens_through_the_declared_choose_device_command` 19.2 s (`crates/hana/tests/device_chooser/crowded.rs`), `info_panels_show_plain_backs_and_front_words_at_home` 22.4 s (`crates/hana/tests/log_panel/panel_pixels.rs`), and `loaded_device_reports_distinguish_unselected_unobserved_absent_and_later_present_for_both_load_origins` 20.4 s (`crates/hana/tests/device_free_recipe/devices.rs`). In the run of 06:50 they took 11.4 s, 19.0 s, 10.9 s and 15.3 s. Where their time goes is not measured.
- **Change.** Measure each test alone and its stages on a quiet machine. Then cut the largest measured costs in the test code.
- **Done when:** the four tests pass with every assertion kept, and each is faster with the same selection on the same machine, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the four tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x. Change no production code. A Mac timing comparison runs only when no interactive Hana runs on the Mac, and both runs use the same power source.

**Files:**
- `crates/hana/tests/device_chooser/crowded.rs`
- `crates/hana/tests/log_panel/panel_pixels.rs`
- `crates/hana/tests/device_free_recipe/devices.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter device_chooser_tests::layout::crowded --filter panel_pixels --filter device_free_recipe::devices`, twice before and twice after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter device_chooser --filter log_panel --filter device_free_recipe` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 39: the settled pocket tests, the pocket reopen test and the fold drawing test

**Depends on:** Phase 38, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac, and every natedev run shared its test threads (load 19 to 62 on 32 CPUs), so the proof is the stage counts; no timing run qualified. The six settled pocket tests now settle with the app's maximum virtual time step over the same 3 s of virtual time, then restore the 50 ms step before the observation: 12 settle updates in place of 60, and 3.9 s to 4.7 s in place of 10.2 s to 11.7 s for each fixture in the probe. The fixture has no camera animation driver, and its camera stays `AwaitingBegin`, so `open_pose_is_settled` cannot end the wait; the 3 s stays. The fold drawing test ends its camera and fold waits on `opening_gap::wait_for_home_and_panel`: 15 updates in place of 300 and 20 in place of 180 over five shapes. All four-frame observation windows, assertions and fold shapes stay. `first_open_close_and_reopen_preserve_complete_cards_and_endpoints` is unchanged: its three 6-update waits hold later card identity checks. All 224 pocket, frame_work and control panel tests pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, the six tests in `crates/hana/tests/pocket_quiet_frames/mod.rs` take 19.4 s to 20.1 s each, about 120 s together. Phase 29 found that their shared fixture `settled_open_pocket` costs 60 fixed updates of main-world work and left it unchanged. Next come `first_open_close_and_reopen_preserve_complete_cards_and_endpoints` 17.0 s (`crates/hana/tests/pocket_open_work/mod.rs`) and `hidden_and_inward_fold_content_never_draws_over_the_front` 16.7 s (`crates/hana/tests/control_panel/fold.rs`), which no phase has treated. Where their time goes now is not measured.
- **Change.** Measure the stages. End the settle wait on the signal that the pocket open finished, where the tests' claim allows it; keep each observation window as the claim states it. Then cut the largest measured costs in the other two tests.
- **Done when:** the eight tests pass with every assertion and observation window kept, and each is faster with the same selection on the same machine, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the eight tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one unshared before run is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code.

**Files:**
- `crates/hana/tests/pocket_quiet_frames/mod.rs`
- `crates/hana/tests/pocket_open_work/mod.rs`
- `crates/hana/tests/control_panel/fold.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter pocket_quiet_frames --filter pocket_open_work --filter control_panel::tests::fold`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter pocket --filter frame_work --filter control_panel` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 40: the arrange glyph rows test, the out-of-view landing camera test, the moving jacks frame budget test and the close inside a level test

**Depends on:** Phase 39, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac, so the timing ran on natedev: one before run with all 32 threads at load 68, and two after runs that shared natedev (16 and 10 of 32 threads, load 59 and 114). Even in the shared runs: `close_after_opening_inside_a_level_returns_to_that_level` went from 12.3 s to 3.1 s and 3.3 s, because its three waits end on the assembly and camera completion signals (17 updates in place of 180); `placement_disk_out_of_view_add_frames_the_new_thing_and_resting_marker_even_when_hidden` went from 13.0 s to 3.7 s and 5.5 s, because its camera waits use `finish_landing_frame` (12 updates in place of 400); and `arrange_glyph_readable_jack_rows_wrap_evenly_align_columns_and_restore_every_tool` went from 16.7 s to 6.2 s and 9.1 s, because one layout app serves the 2-, 6- and 12-tool cases (1 app in place of 3) and its settle waits use the maximum virtual time step (73 presentation updates in place of 124). The glyph arrangement still costs 6.3 s over three cases. `assembly_open_moving_jacks_share_the_frame_budget_and_land_at_the_open_pose` is unchanged: its 60 measured frames and 68 route solves are the budget claim. The `arrange_glyph/mod.rs` timeout fixture now creates `Time<Virtual>`. All assertions, cases and viewport sizes stay. All 273 tests of the gate pass.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, these are the slowest tests that no earlier phase named: `assembly_open_moving_jacks_share_the_frame_budget_and_land_at_the_open_pose` 16.2 s (`crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs`), `close_after_opening_inside_a_level_returns_to_that_level` 15.2 s (`crates/hana/tests/assembly_face/session.rs`), `placement_disk_out_of_view_add_frames_the_new_thing_and_resting_marker_even_when_hidden` 15.1 s (`crates/hana/tests/placement_disk/landing_camera.rs`), and `arrange_glyph_readable_jack_rows_wrap_evenly_align_columns_and_restore_every_tool` 14.9 s (`crates/hana/tests/arrange_glyph/envelope.rs`). In the run of 06:50 they took 9.6 s, 6.9 s, 10.6 s and 13.7 s. Where their time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the four tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the four tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one unshared before run is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. The frame budget test measures frame work: keep its budget claim as it states it.

**Files:**
- `crates/hana/tests/assembly_face/frame_time_assembly/frame_time_cables.rs`
- `crates/hana/tests/assembly_face/session.rs`
- `crates/hana/tests/placement_disk/landing_camera.rs`
- `crates/hana/tests/arrange_glyph/envelope.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter assembly_open_moving_jacks --filter close_after_opening_inside_a_level --filter out_of_view_add_frames --filter arrange_glyph_readable_jack_rows`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests --filter landing_camera --filter arrange_jacks` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 41: five render warmup tests and the Cameras catalogue members test

**Depends on:** Phase 40, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac, so the timing ran on natedev: one before run with all 32 threads at load 82, and two after runs that shared natedev (16 of 32 threads, load 78 and 77). `cameras_info_panel_opens_as_the_thirteen_editable_catalogue_members` went from 14.3 s to 3.6 s and 5.2 s: it reads no pixels, so its app now has no GPU (app build 2.15 s to 0.42 s), and it opens the assembly with `usability::open`, which ends on completion (60 updates and 9.2 s to 33 updates and 3.8 s). The pixel tests of the file keep their renderer. `warmup_draws_a_selected_screen_box_without_glow_before_reveal` is removed: its body only called `warmup_draws_a_box_with_a_selected_screen_before_reveal`, so the same checks ran twice. The other four render warmup tests are unchanged at 18 to 22 s in the shared runs: each builds one render app, and the production warm-up spends 37 to 46 frames (7.6 to 9.4 s) warming and 81 to 114 frames (5.4 to 10.4 s) retiring under its 4 ms clock-time allowance per frame (`WARMUP_FRAME_BUDGET`, `crates/hana/src/render_warmup.rs`). Test code cannot cut that cost; a question to the user asks whether tests may set the allowance. All assertions stay. All 128 render_warmup and cameras_info_panel tests pass, and lint is clean.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, these are the slowest tests that no earlier phase named: `cameras_info_panel_opens_as_the_thirteen_editable_catalogue_members` 15.6 s (`crates/hana/tests/cameras_info_panel/pixels.rs`), and in `crates/hana/tests/render_warmup/mod.rs` `cover_lifts_only_once_the_first_revealed_frame_can_draw_its_words` 13.5 s, `warmup_draws_a_selected_screen_box_without_glow_before_reveal` 13.4 s, `repeated_scene_mesh_instances_do_not_keep_warmup_tools_under_the_cover` 13.4 s, `warmup_camera_and_screen_tools_choose_no_device_keep_capture_off_and_open_no_window` 13.3 s and `warmup_draws_a_box_with_a_selected_screen_before_reveal` 13.0 s. In the run of 06:50 they took 10.1 s to 15.3 s. Phase 31 treated six other render warmup tests. Where their time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the six tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the six tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. The warmup tests prove what the cover hides and when it lifts: keep each frame they read before and at the reveal.

**Files:**
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/cameras_info_panel/pixels.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter cover_lifts_only_once --filter warmup_draws_a --filter repeated_scene_mesh_instances --filter warmup_camera_and_screen_tools --filter opens_as_the_thirteen`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup --filter cameras_info_panel` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 42: the five-Add landing tests, the arrange glyph view budget test and the overview focus cells test

**Depends on:** Phase 41, for the tree only.

**Status:** Done 2026-11-08. An interactive Hana ran on the Mac, so the timing ran on natedev with all 32 threads in both runs (load 59 before, 36 after). The three five-Add tests went from 7.8 to 8.3 s to 2.4 to 2.5 s: their fixtures read no pixels, so they run without the render sub-app, the landings step at the maximum landing step (19 updates in place of 75), and the final camera wait uses `framing_run::finish_landing_frame` (6 updates in place of 40). `arrange_glyph_arranged_rows_use_the_view_budget_and_keep_every_jack_label_readable` went from 13.7 s to 2.9 s, because one layout app serves its three tool counts (1 app and 0.3 s in place of 3 apps and 5.7 s). `mac_overview_focus_keeps_other_member_cells_fixed_at_both_sizes` went from 17.0 s to 7.6 s, because the overview opens at the maximum step until it is complete and then restores the 100 ms reading clock (14 updates in place of 38); the shared helper in `stage_readability.rs` takes the opening step, and its other callers keep their clock. The 16 member focuses stay at 164 updates and 8.1 s, because each focus needs its five stable samples. All assertions, Adds, viewport sizes and test names stay. All 400 placement disk, arrange jacks and assembly face tests pass, and lint is clean.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, these are the next slowest tests: `mac_overview_focus_keeps_other_member_cells_fixed_at_both_sizes` 13.9 s (`crates/hana/tests/assembly_face/overview.rs`), `arrange_glyph_arranged_rows_use_the_view_budget_and_keep_every_jack_label_readable` 13.3 s (`crates/hana/tests/arrange_glyph/envelope.rs`), and in `crates/hana/tests/placement_disk/landing_geometry.rs` `placement_disk_five_oblique_adds_leave_one_arrange_step_between_every_body` 12.0 s, `placement_disk_five_oblique_adds_keep_disk_uncovered_on_the_camera_side` 12.0 s and `placement_disk_five_straight_on_adds_centre_the_tools_with_disk_in_view` 11.7 s. The landing waits of the five-Add tests end on `LandingInProgress` since an earlier phase, but their two-second camera waits stay; Phase 40 replaced such waits with `framing_run::finish_landing_frame` (400 updates to 12). Phase 40 also gave `envelope.rs` one layout app and settle waits at the maximum virtual time step.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the five tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the five tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A camera wait that a test's claim needs (the final view after the camera settles) stays, but it ends on a camera completion signal where one exists.

**Files:**
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/tests/arrange_glyph/envelope.rs`
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter five_oblique_adds --filter five_straight_on_adds --filter arranged_rows_use_the_view_budget --filter mac_overview_focus_keeps_other_member_cells_fixed`, before and after, with each test's time in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk --filter arrange_jacks --filter assembly_face_tests` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 43: a test setting for the render warm-up frame allowance

**Depends on:** Phase 42, for the tree only.

**Status:** Done 2026-11-08. `WarmupFrameAllowance` in `crates/hana/src/render_warmup.rs` is a crate-private resource with the named default `DEFAULT_WARMUP_FRAME_ALLOWANCE` (4 ms). `RenderWarmupPlugin` initializes it, and no production caller sets another value, so the app does not change. The shared render fixture moved to `crates/hana/tests/render_warmup/render_app.rs`; it sets a larger allowance through `test_support::set_warmup_frame_allowance` for the three tests whose claim does not depend on how the work spreads over frames. On natedev with all 32 threads: `creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline` went from 26.1 s to 16.7 s and `creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline` from 28.7 s to 16.6 s (warming 33 and 35 frames to 7, retirement 57 and 62 frames to 0), and `warmup_camera_and_screen_tools_choose_no_device_keep_capture_off_and_open_no_window` from 10.9 s to 6.3 s (warming 33 to 8, retirement 101 to 0). Every other render_warmup test keeps the 4 ms default, because it checks the allowance, frames during the warm-up or retirement, the splash screen, or the reveal frame. The group time went from 76.2 s to 81.5 s under different loads (108 and 70), so the runs show no group gain. The slowest test that remains, `live_jack_control_retirement_preserves_help_links_until_row_roles_retire`, runs 3,555 retirement updates in 14.8 s, because it checks live controls between retirement units. The adversary review found no failing case; the contract review found three style points, which one repair round fixed. All 86 render_warmup tests pass with every assertion kept, and lint is clean.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 41 measured the render warmup tests: each spends 37 to 46 frames (7.6 to 9.4 s) warming and 81 to 114 frames (5.4 to 10.4 s) retiring, out of 13 to 22 s. The production warm-up runs units of work on each frame until 4 ms of clock time is spent (`WARMUP_FRAME_BUDGET`, `crates/hana/src/render_warmup.rs`). Unoptimized test builds do less work in 4 ms, and a loaded machine does less again. The 84 render_warmup tests hold about 275 s of test time in the 2026-11-07 Mac rank run (load-corrected). The showrunner settled the change on 2026-11-08 (option A): the allowance becomes a setting with the same 4 ms default, and the app does not change.
- **Change.**
  1. In `crates/hana/src/render_warmup.rs`, replace the `WARMUP_FRAME_BUDGET` constant in the per-frame loop with a crate-private resource that holds the allowance, with a 4 ms default. `RenderWarmupPlugin` initializes it. Keep the visibility `pub(crate)`.
  2. In the render_warmup test fixtures, set a larger allowance only for tests whose claim does not depend on how the work spreads over frames.
  3. Keep the default in every test that checks the allowance, the overrun of one unit, the shared allowance between creation and retirement, work spread over frames, the splash screen animation, or a frame count before the reveal.
- **Done when:**
  1. The app behaves as before: the default is 4 ms, and no production caller sets another value.
  2. Every render_warmup test passes with every assertion kept.
  3. The stage counts show fewer warming and retirement frames in the tests that use the larger allowance.
  4. The summary lists each test that keeps the default, with the reason.

#### Work Order

**Goal:** the render warmup tests that do not check the allowance run their warm-up in few frames, and the app does not change.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule, except rule 4: this phase may change `crates/hana/src/render_warmup.rs` as the Change states, and no other production file. Name the allowance once. Write no second copy of the fixture setup; put the larger allowance in the shared fixture that builds the app.

**Files:**
- `crates/hana/src/render_warmup.rs`
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/render_warmup/finer_units.rs`
- `crates/hana/tests/render_warmup/native_creation.rs`
- `crates/hana/tests/render_warmup/reveal_hold.rs`
- `crates/hana/tests/render_warmup/show_retirement.rs`

**Workers:** impl for the code and tests; one code review, because production code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter render_warmup`, before and after, with the group time and the five slowest tests in the summary.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 44: the three G framing tests, the two-monitor restart test, the second Add drawing test and the Screen pocket reopen test

**Depends on:** Phase 43, for the tree only.

**Status:** Done 2026-11-08. ssh to the Mac timed out, so every run used natedev. All three before runs shared threads (10 or 16 of 32), so the times show the direction only; the update counts are the proof. The three G framing tests went from 5.5 to 6.9 s to 1.5 to 1.9 s: the overview opening and the camera completion waits run at the maximum virtual step, then restore the observation clock (opening 64 updates to 6, camera completion 44 to 47 updates to 3 or 4); the step setting is in `g_framing/fixture.rs`. `two_monitor_palette_choices_survive_restart_and_capture_after_fresh_monitor_picks` went from 5.6 to 6.4 s to 4.0 to 4.3 s: the save, load and chooser waits end on completion signals (the saved file, `ReadyPhase::Active` with the tools resolved, and a solved chooser layout), so the presentation settles fall from 72 updates to 42. It keeps both monitors, three apps and the fresh monitor choices. `placement_disk_second_add_draws_whole_face_words_and_one_icon_row` went from 4.5 to 6.1 s to 2.8 to 4.5 s: the setup uses the landing completion helpers (75 updates to 22), and each of the 23 captured images is classified once (face checks 0.44 s to 0.03 s, icon checks 0.88 s to 0.11 s). `reopening_a_screen_pocket_builds_each_rear_card_once` went from 3.3 to 4.5 s to 2.8 to 3.1 s: it runs at the maximum virtual step and waits on the pocket completion helper, which now observes complete opens; its 18 updates stay (7, 4 and 7 in place of 6, 6 and 6), and the pocket build itself costs about 2 s. No production code changed, and no assertion, case, tool kind or window size changed. All 267 G framing, device-free recipe, placement disk and pocket open tests pass, and lint is clean. The maximum-step setting is now written inline in 13 test files; Phase 45 gives it one shared helper.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the full Mac rank run of 2026-11-07, started at about 23:03 EST and divided by its load ratio of 3.6, these are the slowest tests that no earlier phase named, after the files of other units: in `crates/hana/tests/g_framing/mod.rs` `replacing_selection_during_g_frames_only_the_new_members_and_titles` 11.8 s, `one_g_frames_a_clicked_member_in_an_open_cameras_patch` 11.6 s and `g_never_inserts_temporary_fit_bounds_on_its_target_or_titles` 11.4 s; `two_monitor_palette_choices_survive_restart_and_capture_after_fresh_monitor_picks` 12.4 s (`crates/hana/tests/device_free_recipe/screen_capture.rs`); `placement_disk_second_add_draws_whole_face_words_and_one_icon_row` 12.4 s (`crates/hana/tests/placement_disk/first_drawing.rs`); and `reopening_a_screen_pocket_builds_each_rear_card_once` 12.3 s (`crates/hana/tests/pocket_open_work/mod.rs`). Where their time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the six tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the six tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A camera wait that a test's claim needs stays, but it ends on a camera completion signal where one exists. Use what worked in Phases 40 to 43: waits that end on a signal (`framing_run::finish_landing_frame`, `LandingInProgress`), settle waits at the maximum virtual time step, one app reused across cases, no render sub-app where no pixel is read, and `test_support::set_warmup_frame_allowance` where the claim is not about the warm-up.

**Files:**
- `crates/hana/tests/g_framing/mod.rs`
- `crates/hana/tests/device_free_recipe/screen_capture.rs`
- `crates/hana/tests/placement_disk/first_drawing.rs`
- `crates/hana/tests/pocket_open_work/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter g_framing --filter two_monitor_palette_choices_survive_restart --filter placement_disk_second_add_draws_whole_face_words --filter reopening_a_screen_pocket_builds_each_rear_card_once`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter g_framing --filter device_free_recipe --filter placement_disk --filter pocket_open_work` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 45: one test helper for the maximum virtual step and one for the no-GPU render setup

**Depends on:** Phase 44, for the tree only.

**Status:** Done 2026-11-08. `crates/hana/tests/test_support/mod.rs` has three new helpers: `set_maximum_frame_step` sets the maximum virtual step and returns the previous update strategy, `maximum_virtual_frame_step` gives the step to waits that take a frame duration, and `no_gpu_render_plugin` builds the render plugin with no GPU backend. They replace 14 inline maximum-step settings and 41 inline no-GPU settings in 32 files, including `cable_motion/opened_routes.rs` and `placement_disk/demo_kit.rs`, which the showrunner gave this phase. The `max_delta()` read in `rounded_box/registered_bodies.rs` stays, because it saves the clamp to restore it. No assertion, test name, wait or plugin setting changed. All 5,156 Hana tests pass, and lint is clean.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phases 29 to 44 made many waits run at the virtual clock's maximum step. Each test file writes that setting inline: it reads `Time<Virtual>::max_delta()` and inserts `TimeUpdateStrategy::ManualDuration`, and some files also restore the old strategy. On 2026-11-08 the read appears in 13 test files and the insert in 15 places. Also, 32 test files build the render plugin with `WgpuSettings { backends: None, .. }` inline to run with no GPU. `crates/hana/tests/test_support/mod.rs` has a helper for neither. This is duplicated code, which the user's rule of 2026-10-30 forbids.
- **Change.** Add one helper for each pattern to `crates/hana/tests/test_support/mod.rs`, and use it at every site. Keep each site's behaviour: the same step, the same restore, the same plugins.
- **Done when:** no test file outside `test_support` reads `max_delta()` to set the update strategy or writes `backends: None`, and every changed test passes with every assertion kept.

#### Work Order

**Goal:** each of the two settings is written once, in `test_support`, and every test that uses it calls the helper.

**Spec:**
1. A helper that sets the maximum virtual step returns the previous `TimeUpdateStrategy`, so a caller that restores it can do so. Where several sites restore it after a wait, one helper that runs a closure at the maximum step and then restores the strategy may serve them; use it only where it removes the restore code.
2. A helper that builds the no-GPU render plugin returns the plugin or adds it to the app, as the sites need. Keep every other plugin setting of each site.
3. The showrunner gave this phase two files of other units on 2026-11-08: `crates/hana/tests/cable_motion/opened_routes.rs` (cables-unit, paused) and `crates/hana/tests/placement_disk/demo_kit.rs` (demo-unit, no phase). Reserve them through berth before the edit, and change only the two settings in them.
4. Change no production code, assertion, wait condition or frame count.

**Files:**
- `crates/hana/tests/test_support/mod.rs`
- `crates/hana/tests/cable_motion/opened_routes.rs`
- `crates/hana/tests/placement_disk/demo_kit.rs`
- `crates/hana/tests/arrange_glyph/mod.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`
- `crates/hana/tests/assembly_face/mod.rs`
- `crates/hana/tests/assembly_face/overview.rs`
- `crates/hana/tests/assembly_face/session.rs`
- `crates/hana/tests/assembly_face/startup_cable_drift.rs`
- `crates/hana/tests/assembly_face/startup_cables.rs`
- `crates/hana/tests/assembly_stage/mod.rs`
- `crates/hana/tests/audio_plugin/mod.rs`
- `crates/hana/tests/camera_panel_rear_lifecycle/mod.rs`
- `crates/hana/tests/cameras_info_panel/pixels.rs`
- `crates/hana/tests/chooser_framing/mod.rs`
- `crates/hana/tests/control_panel/opening_gap.rs`
- `crates/hana/tests/control_panel_universe/mod.rs`
- `crates/hana/tests/control_tool_creation/mod.rs`
- `crates/hana/tests/control_tool_face/mod.rs`
- `crates/hana/tests/device_chooser/crowded.rs`
- `crates/hana/tests/effect_creation/mod.rs`
- `crates/hana/tests/environment_tools/mod.rs`
- `crates/hana/tests/frame_work/mod.rs`
- `crates/hana/tests/geometry_front_jack/mod.rs`
- `crates/hana/tests/g_framing/fixture.rs`
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`
- `crates/hana/tests/jack_controls/mod.rs`
- `crates/hana/tests/lfo_face/mod.rs`
- `crates/hana/tests/output_readout/mod.rs`
- `crates/hana/tests/placement_disk/first_drawing.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/tests/pocket_open_work/mod.rs`
- `crates/hana/tests/pocket_quiet_frames/mod.rs`
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/schedule_ordering/mod.rs`
- `crates/hana/tests/selection_drag/mod.rs`
- `crates/hana/tests/selection_drawing/box_fit.rs`
- `crates/hana/tests/selection_fit/focus_sequences.rs`
- `crates/hana/tests/title_row_room/mod.rs`
- `crates/hana/tests/tool_switch/mod.rs`
- `crates/hana/tests/top_jack_panel/mod.rs`
- `crates/hana/tests/unfold/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 46: five frame-time readout and layout tests and the overview hover feedback test

**Depends on:** Phase 45, for the tree only.

**Status:** done 2026-11-08. A measured run showed that each frame-time scene opening took 72 to 74 updates (3.1 to 6.8 s), and the overview hover test built 12 capture renderers (2.54 s) and read pixels for 5.90 s. The four readout and layout tests and the startup centring test now open at the maximum virtual step and restore the clock before any check: openings take 20 updates (3.1 to 3.8 s). The startup centring test reads no pixels, so it drops its render sub-app after setup. The hover test builds 4 capture renderers in place of 12 (1.42 s) and reuses one ready renderer for its reads (3.57 s), through a new `read_ready_board_pixels` in `panel_board.rs`. Every assertion, window size and read frame is unchanged, and no test was renamed. Timed on natedev with 32 of 32 threads, load 10 before and 23 after: readout border while readings change 10.8 to 10.6 s, layout face without a stipple strip 10.0 to 10.9 s, solid slate 8.6 to 7.8 s, border ink unobstructed 8.7 to 9.1 s, startup centring 7.6 to 5.4 s, overview hover 13.8 to 8.3 s. The load was higher after, so the update and renderer counts are the proof. Costs that stay: each frame-time test still builds two fixtures (2.7 to 3.5 s), and the captures while readings change cost 6.0 s. `verify.sh test hana --filter assembly_face` passed (202 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The full natedev run of Phase 45 (2026-11-08 at 15:41 EST, 16 of 32 threads shared, 5156 tests, 6572 test-seconds) ranks these as the slowest tests that no earlier phase named, after the files of other units: in `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs` `opened_frame_time_readout_keeps_its_border_drawn_while_readings_change` 24.7 s, `open_frame_time_layout_face_draws_without_a_stipple_strip` 23.7 s, `opened_frame_time_readout_uses_solid_slate_without_transmission` 19.9 s, `opened_frame_time_readout_border_leaves_its_ink_unobstructed` 17.8 s and `opened_startup_frame_time_stage_centres_its_visible_members_and_jack_panels` 17.3 s; and `mac_overview_hover_and_selection_feedback_draw_on_the_plate_edge` 27.9 s (`crates/hana/tests/assembly_face/board_feedback.rs`). Where their time goes is not measured. The two placement disk tooltip tests near them (33.4 s and 20.9 s) are in `placement_disk/tooltip.rs`, which info-panels-unit changed in the last day; they wait for the showrunner.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the six tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the six tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A wait that a test's claim needs stays, but it ends on a completion signal where one exists. Use the `test_support` helpers of Phases 43 and 45 (`set_maximum_frame_step`, `maximum_virtual_frame_step`, `no_gpu_render_plugin`, `set_warmup_frame_allowance`) and what worked in Phases 40 to 44: settle waits at the maximum virtual step, one app reused across cases, and pixels classified once. Do not change `opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows`.

**Files:**
- `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter opened_frame_time_readout --filter open_frame_time_layout_face_draws_without_a_stipple_strip --filter opened_startup_frame_time_stage_centres --filter mac_overview_hover_and_selection_feedback`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face_tests` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 47: the two placement disk help tests that measure the help gap

**Depends on:** Phase 46, for the tree only.

**Status:** done 2026-11-08. A measured run showed that fixed fixture waits held the most work: 960 updates in the instant-camera test and 1,020 in the glow-gap test. The help waits now end when the help layout and its words are ready (at most `HELP_PRESENTATION_UPDATE_LIMIT` updates at the maximum virtual step), and camera, picking and capture changes take one update each. The instant-camera test reuses one render fixture across its four camera cases (4 builds to 1) and restores the lens before each case. The shared control gap removes its reference control and restores the disk's visibility, so the fixture serves the next case. The Home pose fixture reads no pixels, so it drops its render sub-app. Updates: instant-camera fixed waits 960 to 0, captures 336 to 26, shared control gap 676 to 58; glow-gap fixed waits 1,020 to 20, captures 588 to 46, gap cases 889 to 81. All 30 pixel reads, every camera case, the bloom, the label checks, the 2-pixel bounds, all 26 assertions and every test name are unchanged. Timed on natedev (the Mac did not answer ssh): instant-camera 20.8 to 24.5 s before (three runs, 16 of 32 threads shared, load 46 to 71) and 5.2 s after (32 of 32 threads, load 56); glow-gap 16.5 to 17.5 s before and 6.7 s after. The before runs were shared, so the update counts are the proof. Costs that stay: the glow-gap test still builds a full app to find the production Home pose (5.9 s under load 56), and the GPU readback waits stay because both tests read drawn pixels. `verify.sh test hana --filter placement_disk` passed (135 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The full natedev run of Phase 45 (2026-11-08 at 15:41 EST, 16 of 32 threads shared) ranks two tests in `crates/hana/tests/placement_disk/tooltip.rs` as the slowest that no earlier phase named: `placement_disk_open_help_follows_instant_camera_moves_without_respawning` 33.4 s and `placement_disk_help_keeps_one_gap_from_the_drawn_glow` 20.9 s. The first builds a new `DiskRenderFixture` for each of its four camera cases. The second builds a `LandingFixture` to find the Home pose, then measures seven gaps; each gap takes two isolated captures, and each capture waits for frames twice. Where their time goes is not measured. The showrunner gave this file to this unit on 2026-11-08, after the merge of init/catalyst.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the two tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the two tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A wait that a test's claim needs stays, but it ends on a completion signal where one exists. Keep every camera case, the bloom, each drawn gap and the 2-pixel bounds. Use the `test_support` helpers of Phases 43 and 45 (`set_maximum_frame_step`, `maximum_virtual_frame_step`, `no_gpu_render_plugin`, `set_warmup_frame_allowance`) and what worked in Phases 40 to 46: settle waits at the maximum virtual step, one app reused across cases, one ready renderer reused for pixel reads, and pixels classified once. Change the other tests of `tooltip.rs` only through a shared helper that both tests use, and keep them green.

**Files:**
- `crates/hana/tests/placement_disk/tooltip.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter placement_disk_open_help_follows_instant_camera_moves --filter placement_disk_help_keeps_one_gap_from_the_drawn_glow`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter placement_disk` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 48: the seven box fit drawing tests and the axis point save test

**Depends on:** Phase 47, for the tree only.

**Status:** done 2026-11-08. A measured run showed that fixed settle frames held most of the work. Each box fit test spent 800 updates (2.9 to 3.2 s) to build its three-LFO fixture, and each selection settle took 100 to 400 updates. The fixture settles now cover the same virtual time at the maximum virtual step (800 updates to 56), and each selection settle ends through the existing `complete_selection_transition` helper (2 to 14 updates). The 16 ms observation clock and all 160 observed transition frames are unchanged. In the axis point test, each open ends when `selection::open_pose_is_settled` is true (three opens: 180 updates to 15), each close covers its old virtual time at the maximum step (120 to 24), the save ends when the file exists (20 to 1), and the load ends when the app is active and every placed tool resolves (30 to 3). All 222 assertion expressions and every test name are unchanged. Timed on the Mac on AC power, with no interactive Hana: the before runs shared 6 of 12 threads (load 13 to 16), the second after run had 12 of 12 (load 5). Cable power round trip 10.6 to 11.7 s to 0.7 s, add tool growth 9.2 to 9.9 s to 1.3 s, plug gate 9.4 to 12.0 s to 0.7 s, remove tool shrink 7.7 to 10.1 s to 1.2 s, below floor 7.0 to 7.4 s to 0.6 s, twelve world edges 6.9 to 7.4 s to 0.6 s, fixed margin 6.5 to 8.4 s to 0.6 s, axis point save and load 14.5 to 16.5 s to 2.9 s. Costs that stay: each box test builds one app and the axis test builds two, about 0.12 s together; the observed transitions keep their 160 frames (0.7 s). `verify.sh test hana --filter selection_feedback --filter patch_edit::stage` passed (167 tests; nextest marked `coplanar_texts_far_from_the_origin_keep_their_ink_rectangle`, which this phase did not change, as leaky), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The full natedev run of Phase 45 (2026-11-08 at 15:41 EST, 16 of 32 threads shared) ranks these as the slowest tests that no earlier phase named. In `crates/hana/tests/selection_drawing/box_fit.rs`, seven tests hold 118 s: `box_fit_cable_power_round_trip_restores_the_settled_tight_box` 22.3 s, `box_fit_adding_a_tool_grows_from_the_first_tool_without_a_jump_to_the_group` 19.1 s, `box_fit_plugging_a_gate_into_the_selected_lfo_keeps_its_world_pose_and_box_centre` 19.0 s, `box_fit_removing_a_tool_draws_every_shrink_frame_then_hides_at_the_remaining_tool` 15.9 s, `box_fit_below_floor_keeps_the_tools_true_drawn_bottom` 14.2 s, `box_fit_draws_twelve_world_edges_with_real_depth` 14.0 s and `box_fit_two_real_lfos_keep_the_old_small_fixed_margin` 13.4 s. In `crates/hana/tests/assembly_stage/mod.rs`, `axis_point_places_survive_save_and_load` takes 18.5 s. Where their time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the eight tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the eight tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A wait that a test's claim needs stays, but it ends on a completion signal where one exists. A test that checks each frame of a box grow or shrink keeps every frame it checks. Use the `test_support` helpers of Phases 43 and 45 (`set_maximum_frame_step`, `maximum_virtual_frame_step`, `no_gpu_render_plugin`, `set_warmup_frame_allowance`) and what worked in Phases 40 to 47: settle waits at the maximum virtual step, waits that end when the state is ready, one app reused across cases, one ready renderer reused for pixel reads, and no render sub-app where no pixel is read.

**Files:**
- `crates/hana/tests/selection_drawing/box_fit.rs`
- `crates/hana/tests/assembly_stage/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter box_fit --filter axis_point_places_survive_save_and_load`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter selection_feedback --filter patch_edit::stage` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 49: the command palette pixel tests and the other frame-time opening tests

**Depends on:** Phase 48, for the tree only.

**Status:** done 2026-11-09. A measured run showed three costs: 42 palette app builds (about 5.4 s each), the whole-image ink bounds (75 calls, 29.6 s), and the frame-time scene openings (723 updates). The palette ink bounds now come from a cache that builds the colour runs once per image (75 calls: 29.6 s to 1.9 s). The mirrored-text source fixture reads no pixels, so it uses no GPU (6.5 s to 0.1 s). In `frame_time_assembly`, 13 more tests open their scene through `open_scene_at_maximum_step` (19 openings: 723 updates to 209, 82.7 s to 52.2 s). All 128 assertion expressions, test names, cases, viewports and the 180 palette pixel reads are unchanged. Timed on the Mac on AC power, with no interactive Hana. Before: 55.5 s for the selection (12 of 12 threads, load 11.1). After: 74.2 s (12 of 12 threads, load 15.9) and 69.3 s (6 of 12 threads shared, load 11.1). Most palette tests went from 5 to 7 s to 2 to 4 s in the second after run. The elapsed time did not fall, because the frame-time tests rose when they ran beside each other: `open_frame_time_layout_face_draws_without_a_stipple_strip`, whose code this phase did not change, went from 8.4 s to 24 s, and two unchanged `frame_time_cables` tests rose by 60 %. Run without the other tests (12 of 12 threads, load 7.2), the layout face test took 12.6 s, members wrap 6.4 s (7.4 s before) and fitted panels 6.0 s (7.3 s before). Costs that stay: the 42 palette app builds (227 s in all), 172 four-frame query waits (688 updates, 9 s; solved CPU layout does not prove complete GPU pixels after a viewport change), and the 180 palette readbacks (8.7 s). `verify.sh test hana --filter command_palette --filter assembly_face_tests` passed (393 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** A fresh full natedev run (2026-11-08 at 23:05 EST, 32 of 32 threads, load 60, 1401 s) ranks the groups by test time, each test at the lower of its time here and in the 15:41 run. The slowest single tests were all treated before: the two `repair_three_pixels` tests (45.8 s and 31.5 s; Phase 12 found GPU readback in Bevy as the remaining cost) and the render warmup tests. Two groups hold the most time that no phase changed. `palette_pixels` (`crates/hana/src/tool/command_palette/palette_pixels.rs`) has 42 tests and 180 s, 4.3 to 6.4 s each. `frame_time_assembly` (`crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`) has 22 tests and 236 s; Phase 46 moved five of them to `open_scene_at_maximum_step`, and the other tests still open their scene in 72 to 74 updates. Where the palette time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code. In `frame_time_assembly/mod.rs`, move each other test whose claim does not depend on the opening frames to `open_scene_at_maximum_step`.
- **Done when:** the tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the palette pixel tests and the other frame-time opening tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code; the `palette_pixels.rs` module is test code. A wait that a test's claim needs stays, but it ends on a completion signal where one exists. A test that samples the opening or closing motion keeps its clock. Do not change `opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows` or the `frame_time_cables` tests. Use the `test_support` helpers of Phases 43 and 45 and what worked in Phases 40 to 48: settle waits at the maximum virtual step, waits that end when the state is ready, one app reused across cases, one ready renderer reused for pixel reads, and no render sub-app where no pixel is read.

**Files:**
- `crates/hana/src/tool/command_palette/palette_pixels.rs`
- `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter palette_pixels --filter frame_time_assembly`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter command_palette --filter assembly_face_tests` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 50: the rear jack pixel tests outside repair three and the mirrored creation text test

**Depends on:** Phase 49, for the tree only.

**Status:** done 2026-11-09. Measured runs showed that camera and pose waits at the 16 ms step, render sub-apps in fixtures that read no pixels, and one renderer per panel held most of the work. Camera waits now run at the maximum virtual step and restore the previous clock: single and double click camera waits 44 updates to 18 (10.6 s to 2.1 s), keymap camera waits 44 to 18 (6.8 s to 1.9 s), margin pose waits 39 to 12 (9.2 s to 3.8 s), math Screen pose wait 23 to 8 and math camera waits 14 to 3. Input-only and keymap fixtures drop their render sub-app. Stable screenshot comparisons reuse one camera and target (decimal capture cameras 69 to 32, hover 44 to 22), and the math gap test keeps one editor target per gap (display-table waits 6 to 2). `test_support/panel_faces.rs` gains `assert_plain_backs`, so the creation text test reuses one renderer for its seven panels (7 builds to 1). All 540 assertion expressions, every test name, all pixel reads and the two `repair_three_pixels` tests are unchanged. Timed on the Mac on AC power, with no interactive Hana, 12 of 12 threads: the 17 selected tests took 49.7 s before (load 9.3) and 32.9 s after (load 7.7). Number box single and double click 30.5 s to 5.9 s, open Screen content margins 28.2 s to 8.9 s, keymap fixture 23.7 s to 6.2 s, number box five and hotkey 22.2 s to 3.6 s. Three tests rose in the group run and fell when run alone: light reach band 6.7 s to 4.6 s, uncabled decimal rows 9.5 s to 5.8 s, creation text 6.0 s to 1.9 s. The math and open Screen gap test took 19.0 s in the group and 7.2 s alone after the repair; its probes account for the whole path (7.8 s to 7.5 s). Costs that stay: the two rendered app builds of the math gap test, the Screen opening (8 updates, 2.0 s), the 4 light-band host fixtures and their 12 pixel reads (3.6 s and 2.7 s), the 69 decimal and 44 hover pixel reads (3.1 s and 3.9 s), and the keymap check's child process. `verify.sh test hana --filter rear_jack_pixels --filter control_tool_creation` passed (166 tests), the palette and preferences callers of `panel_faces.rs` passed, and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of the full natedev runs of 2026-11-08 (15:41 and 23:05 EST, each test at the lower time), `rear_jack_pixels` holds 378 s in 123 tests outside the two `repair_three_pixels` tests. No phase changed these slow tests: `math_and_open_screen_draw_the_same_jack_to_label_gap` 17.3 s, `number_box_open_screen_single_click_inserts_and_double_click_replaces_five_with_decimal` 16.1 s, `light_reach_band_capsule_separates_backdrop_fill_and_knob_through_the_editor_camera_on_every_host` 13.0 s, `rear_jack_fixture_does_not_write_user_keymap` 11.9 s, `open_screen_jack_panel_draws_one_content_margin_on_all_four_sides` 11.9 s, `uncabled_decimal_rows_fill_their_column_and_recover_after_lending_room_to_reach` 10.2 s, `p35_button_hover_is_visible_on_normal_and_dimmed_panels` 9.6 s and `number_box_open_screen_takes_five_then_restores_the_surface_hotkey` 8.5 s. `control_tool_creation_panel_text_never_draws_mirrored` takes 17.4 s; in Phase 49 the palette mirrored-text source fixture moved to no GPU (6.5 s to 0.1 s). Where the time goes is not measured.
- **Change.** Measure the stages. Then cut the largest measured costs in the test code.
- **Done when:** the tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the nine tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. Change no production code. A wait that a test's claim needs stays, but it ends on a completion signal where one exists. A test that samples motion keeps its clock. Do not change the two `repair_three_pixels` tests. Use the `test_support` helpers of Phases 43 and 45 and what worked in Phases 40 to 49: settle waits at the maximum virtual step, waits that end when the state is ready, one app reused across cases, one ready renderer reused for pixel reads, pixels classified once per image, and no render sub-app where no pixel is read.

**Files:**
- `crates/hana/tests/rear_jack_pixels/mod.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/button_hover.rs`
- `crates/hana/tests/control_tool_creation/mod.rs`

**Workers:** impl for the tests; no review, because this is a test-only phase under the production's review rule.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter math_and_open_screen_draw_the_same_jack_to_label_gap --filter number_box_open_screen --filter light_reach_band_capsule --filter rear_jack_fixture_does_not_write_user_keymap --filter open_screen_jack_panel_draws_one_content_margin --filter uncabled_decimal_rows_fill --filter p35_button_hover_is_visible --filter control_tool_creation_panel_text_never_draws_mirrored`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels --filter control_tool_creation` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 51: the palette pixel app build in each test process

**Depends on:** Phase 50, for the tree only.

**Status:** done 2026-11-09. Measured runs showed two costs: each test process builds its own renderer (42 builds, about 150 s, mostly plugin setup and GPU start), and the shared case captures made each test draw cases it does not read. Each test now captures only the cases it reads; a group capture stays where one test reads all of its cases. The `CAPTURES` and `FOOTER_CAPTURES` caches are removed, because nextest runs each test in its own process, so they shared nothing. Pixel reads went from 180 to 95, readback updates from 670 to 234, query publication updates from 688 to 328, and four-frame wait updates from 1,276 to 908. A reduced plugin list gave no measured gain (plugin setup 130 s before, 166 s after at a higher load), so the fixture keeps `DefaultPlugins`. All 79 assertion expressions, the 42 test names and every pixel read that an assertion reads are unchanged. Timed on natedev with the reduced plugin list: 11.7 s before (32 of 32 threads, load 15.8) and 9.8 s after (32 of 32 threads, load 25.9). The Mac after run (load 39.9) and the natedev run after the plugin revert (16 of 32 threads shared, load 70.9) do not count. Cost that stays: the 42 renderer builds (about 3.5 s each). Fewer builds needs merged tests, which needs an `Assertion-Change:` ruling. `verify.sh test hana --filter command_palette` passed (191 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 49 measured 42 palette app builds at 227 s, about 5.4 s each, in the 42 tests of `crates/hana/src/tool/command_palette/palette_pixels.rs`. The showrunner chose one shared palette render app per test binary (2026-11-09). nextest runs each test in its own process, so no app can be shared between tests, and the module's `OnceLock` caches (`CAPTURES`, `RESULT_READBACKS`, `FOOTER_CAPTURES`, `TOGGLE_CAPTURES` and the others) share nothing under nextest. Each test process builds its app and, through its group cache, draws every case of that group, also the cases it does not read. `renderer_app_with_setup` adds all of `DefaultPlugins` with synchronous pipeline compilation. Where the 5.4 s goes inside one build is not measured.
- **Change.** Measure one app build and one group draw by stage. Then cut the largest measured costs in the test code: each test draws only the cases it reads, and the app adds only the plugins the palette drawing needs. Change no production code unless a measured cost lives there; a production change needs its own reservation and one code review.
- **Done when:** the tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** each palette pixel test builds and draws only what its claim reads, as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. A test that reads drawn pixels keeps its renderer and its pixel reads. Keep every case, query, viewport and pixel read that a test's assertions read. Keep the production palette spawn path (`toggle_command_palette`) and the private palette camera split. Use the `test_support` helpers and what worked in Phases 40 to 50.

**Files:**
- `crates/hana/src/tool/command_palette/palette_pixels.rs`

**Workers:** impl for the tests; no review while only test code changes. A production change gets one code review with two lenses before the checkpoint.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter palette_pixels`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter command_palette` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 52: the two repair three rear jack pixel tests, fifth pass

**Depends on:** Phase 51, for the tree only.

**Status:** done 2026-11-09. Measured runs showed that row settles at the 16 ms step, one readback wait per image, and capture preparation held most of the time; the screenshots stay. Label and chrome images now share readback updates at each of the 132 camera poses, and row and stock-reference images share them for all 149 row cases. Row settles run at the maximum virtual step and restore the previous clock. Label-gap test: readback updates 1,277 to 751 (18.5 s to 6.0 s), capture preparation 802 to 670 updates (12.8 s to 5.4 s), row settles 25 to 15 updates. Add-row test: readback updates 1,995 to 1,185 (19.9 s to 5.2 s), capture preparation 1,196 to 897 updates (12.3 s to 3.6 s), row settles 1,789 to 895 updates (19.0 s to 5.3 s). Every screenshot (528 and 596), stable image pair, tool, row, viewport, all 88 assertion expressions and both test names are unchanged. Timed on natedev: the add-row test took 45.8 s and the label-gap test 31.5 s in the full runs of 2026-11-08 (32 of 32 threads); after, 16.5 s and 16.0 s (32 of 32 threads, load 21.8). The three before runs in this phase shared threads (16 of 32) and do not count. Costs that stay: two matching screenshots per image, the asset, pipeline and GPU waits of each target, separate captures for distinct cable states, and five label-gap app builds. `verify.sh test hana --filter rear_jack_pixels` passed (126 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of the full natedev runs of 2026-11-08 (15:41 and 23:05 EST, each test at the lower time), the two tests in `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs` are the two slowest tests: `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` 45.8 s and `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` 31.5 s. Phases 5i, 5r, 5t and 12 cut them; Phase 12 named GPU readback in Bevy as the remaining time (596 and 528 screenshots). Phase 50 did not change them, because a shared-app phase was planned for them; the showrunner dropped that phase on 2026-11-09. Phases 46 to 50 found more test-only costs in tests of this kind: camera and pose waits at the 16 ms step, one capture camera per screenshot, and one screenshot per case where cases share a view. Where the time of these two tests goes now is not measured.
- **Change.** Measure each test by stage: app build, tool creation and settle, each row's view change, each stability screenshot with its update count, pixel classification, and tool deletion. Then cut the largest measured costs in the test code: waits at the maximum virtual step where the claim does not sample motion, one capture setup reused across rows, and one stability screenshot pair per view where rows share that view. Change no production code; name any production cost with its numbers.
- **Done when:** the tests pass with every assertion kept, and the stage counts or the times show each is faster, or each cost that stays is named with its numbers.

#### Work Order

**Goal:** the two repair three tests are as fast as feasible, and each still proves what it proves now.

**Spec:** the seven rules of Phase 5x, with the Phase 38 timing rule: one before run with all threads granted is the baseline, the stage counts are the main proof, and the after timing gets at most two attempts. A test that reads drawn pixels keeps its renderer and its pixel reads. Keep every tool, row, capture comparison and assertion. A stability check keeps two matching screenshots of the same view. Use the `test_support` helpers of Phases 43 and 45 and what worked in Phases 40 to 51.

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/ready_pixel_capture.rs`

**Workers:** impl for the tests; no review while only test code changes. A production change gets one code review with two lenses before the checkpoint.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --mac "the time comparison needs one machine" --no-cache --filter repair_three`, before and after, with each test's time in the summary. When ssh to the Mac fails, or an interactive Hana runs there, use `--local "the time comparison needs one machine"` for both runs.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 53: the 42 palette pixel tests merged into one test per capture group

**Depends on:** Phase 52, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done 2026-11-09. The 42 palette pixel tests are now 19 group tests, one per capture group. Each old test name is a named case in a `ScenePropertyChecks` group: every case runs, and the group reports each failed case by name. A forced failure in two cases of one group reported both names. All 42 assertions stay. App builds fall from 42 to 19. Timed on natedev with `verify.sh test hana --local --no-cache --filter palette_pixels`: old tree 17.9 s (load 36.1) and 9.9 s (load 29.9); merged tree 6.5 s (load 52.6) and 4.7 s (load 17.5), all at 32 of 32 threads. No pair met a load difference of 10 or less. The director accepted pair 1, because the merged run had the higher load and was still faster. Every merged run (4.4 to 6.5 s) is faster than every old run (9.9 to 26.7 s). The palette tests stay outside the `software-renderer` group. `verify.sh lint hana` passed, and the 19 palette tests passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 51 measured the cost that stays in `crates/hana/src/tool/command_palette/palette_pixels.rs`: each of the 42 test processes builds its own renderer, about 3.5 s each and 150 s in all, mostly plugin setup and GPU start. nextest runs each test in its own process, so only fewer tests can share a renderer. The showrunner gave the Assertion-Change ruling on 2026-11-09: merge the 42 tests into group tests, one per capture group.
- **Change.** Merge the tests into one test per capture group. Each group builds one renderer and draws its cases once. The ruling's four conditions hold: (1) every old test name becomes a named case, and every assertion stays; (2) a group runs every case and reports each failed case by name, so one failure does not hide the others; (3) judge by gate wall time as the gate runs the tests now, with the old tree and the new tree timed under the same load, and do not land the merge if the wall time does not fall (the showrunner corrected this condition on 2026-11-09: the palette pixel tests are not in the `software-renderer` group, and stay out of it); (4) the checkpoint carries one `Assertion-Change:` line for each old test that maps it to its group case.
- **Done when:** the group tests pass with every assertion kept, a forced failure in two cases of one group names both cases, and the gate wall time is lower than the old tree's under the same load.

#### Work Order

**Goal:** the palette pixel claims cost as few renderer builds as feasible, and each claim keeps its name and proves what it proves now.

**Spec:** the seven rules of Phase 5x, with rule 5 replaced by the showrunner's ruling above. A group test reads drawn pixels, so it keeps its renderer and its pixel reads. Keep every case, query, viewport and pixel read that an assertion reads. Keep the production palette spawn path (`toggle_command_palette`) and the private palette camera split. Reuse a named-case helper from `crates/hana/tests/test_support/` or the crate's test code if one exists; write no duplicate. Do not add the palette pixel tests to the `software-renderer` test group.

**Files:**
- `crates/hana/src/tool/command_palette/palette_pixels.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter palette_pixels`, on the old tree and on the new tree, both with all threads granted and under the same load, with the nextest wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter command_palette` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 54: the 130 rear jack pixel tests merged into one test per capture group

**Depends on:** Phase 53, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done 2026-11-09. Only 19 of the 130 tests can share an app, so they are now three group tests with `ScenePropertyChecks`: `clock_button_pixel_cases` (9 cases), `material_card_pixel_cases` (7) and `camera_jack_pixel_cases` (3). Each old test name is a named case, and all assertions stay (371 assertion macros in the two changed files, before and after). A forced failure in two Clock cases reported both names. The other 111 tests stay as they were: a group with one case saves no app build. Active tests fall from 126 to 110, so 16 app builds go. Timed on natedev with `verify.sh test hana --local --no-cache --filter rear_jack_pixels`, both runs at 16 of 32 threads: old tree 165.2 s (load 24.6); merged tree 158.3 s (load 84.1), 4.2% less with the merged run at the higher load. That run had all 130 tests in groups; the 111 single-case groups changed no app build, and the director restored them. Causes that keep the other tests apart: 7 button tests need fresh input state, 10 number-box tests need independent input sequences, 3 camera tests need distinct device states, 1 keymap test needs a child process, and 90 build scene-specific fixtures that the app has no tested way to reset in place. `verify.sh test hana --filter rear_jack_pixels` passed (110 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The 130 tests in `crates/hana/tests/rear_jack_pixels/` each build their own renderer, because nextest runs each test in its own process. They are in the `software-renderer` test group, which runs at most 4 at once, so each app build adds to the gate wall time. Phases 50 and 52 cut the waits inside the tests; the app builds stay. The showrunner's Assertion-Change ruling of 2026-11-09 covers this module: merge the tests into group tests, one per capture group, one phase per module.
- **Change.** Merge the tests into one test per capture group with the `ScenePropertyChecks` named-case helper, as Phase 53 did. The ruling's four conditions hold: (1) every old test name becomes a named case, and every assertion stays; (2) a group runs every case and reports each failed case by name; (3) judge by gate wall time under the `software-renderer` limit of 4, with the old tree and the new tree timed side by side, and do not land the merge if the wall time does not fall; (4) the checkpoint carries one `Assertion-Change:` line for each old test. A timing pair is valid when both runs have the same thread grant and their loads differ by 10 or less, or when the merged run has the higher load and is still faster.
- **Done when:** the group tests pass with every assertion kept, a forced failure in two cases of one group names both cases, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the rear jack pixel claims cost as few renderer builds as feasible, and each claim keeps its name and proves what it proves now.

**Spec:** the seven rules of Phase 5x, with rule 5 replaced by the showrunner's ruling above. A group test reads drawn pixels, so it keeps its renderer and its pixel reads. Keep every tool kind, window size, case and pixel read that an assertion reads. Reuse `crates/hana/tests/test_support/property_checks.rs`; write no duplicate. Keep the `software-renderer` group membership as it is.

**Files:**
- `crates/hana/tests/rear_jack_pixels/*.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter rear_jack_pixels`, on the old tree and on the new tree, side by side, with the nextest wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 55: the frame-time assembly tests merged into one test per capture group

**Depends on:** Phase 54, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done 2026-11-09. 16 of the 22 tests now share an app in four `ScenePropertyChecks` group tests: `opened_frame_time_layout_cases` (7 cases), `closed_frame_time_border_cases` (3), `frame_time_close_restore_cases` (4) and `opened_frame_time_stock_pixel_cases` (2). Each group opens the scene once per window size and runs each old test as a named case. A forced failure in two layout cases reported both names at both window sizes. The other 6 tests stay as they were, including `opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows`; `frame_time_cables.rs` does not change. The module goes from 22 tests to 10, and all 86 assertion macros stay. Timed on natedev with `verify.sh test hana --local --no-cache --filter frame_time_assembly` (27 tests before, 15 after, with the 5 cable tests), both runs at 16 of 32 threads: pair 1 was not valid (34.7 s at load 36.5 against 22.7 s at load 17.0); pair 2, 34.7 s to 22.8 s, 34% less. `verify.sh test hana --filter assembly_face` passed (193 tests), and `verify.sh lint hana` passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The 22 tests in `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs` each build their own renderer and open the frame-time scene, because nextest runs each test in its own process. They are in the `software-renderer` test group, which runs at most 4 at once. Phase 49 measured about 7 to 11 s per test, most of it the scene opening. The showrunner's Assertion-Change ruling of 2026-11-09 covers this module: merge the tests into group tests, one per capture group.
- **Change.** Merge the tests that can share one app into group tests with the `ScenePropertyChecks` named-case helper, as Phases 53 and 54 did. A test that cannot share an app stays as it is: a group with one case saves no app build. The ruling's four conditions hold: (1) every old test name becomes a named case, and every assertion stays; (2) a group runs every case and reports each failed case by name; (3) judge by gate wall time under the `software-renderer` limit of 4, with the old tree and the new tree timed side by side, and do not land the merge if the wall time does not fall; (4) the checkpoint carries one `Assertion-Change:` line for each merged test. A timing pair is valid when both runs have the same thread grant and their loads differ by 10 or less, or when the merged run has the higher load and is still faster. `frame_time_cables.rs` belongs to cables-unit and does not change. `opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows` does not change.
- **Done when:** the group tests pass with every assertion kept, a forced failure in two cases of one group names both cases, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the frame-time assembly claims cost as few scene openings as feasible, and each claim keeps its name and proves what it proves now.

**Spec:** the seven rules of Phase 5x, with rule 5 replaced by the showrunner's ruling above. A group test reads drawn pixels, so it keeps its renderer and its pixel reads. Keep every window size, pose, case and pixel read that an assertion reads. Reuse `crates/hana/tests/test_support/property_checks.rs`; write no duplicate. Keep the `software-renderer` group membership as it is.

**Files:**
- `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter frame_time_assembly`, on the old tree and on the new tree, side by side, with the nextest wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 56: the drawn small glyph cases, first pass

**Depends on:** Phase 55, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. `drawn_small_glyph_cases_share_a_renderer` keeps its 13 cases, 27 assertion expressions and 523 screenshots. Three cases now move one panel through their samples in place of a new scene for each sample: the fit-boundary case and the dark-glyph case use two scenes in place of 48, and the zero-dot case uses one scene in place of 24. Each sample still sets its own layout, pose, camera distance, glyph size and phase, then waits for display compensation and four settled frames. Scene setups went from 156 to 41 and settle updates from 2,911 to 847. Timing pair (higher-load rule): old tree 60.319 s at 16 of 32 threads, load 30.5; new tree 27.705 s at 10 of 32 threads, load 79.6; 54.07% less wall time. Costs that stay: the settled size sweep (850 updates across 170 sizes) and the motion case (196 screenshots and its clock). `drawn_support` and production code do not change. `hana_diegetic`: 2,019 tests passed; lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `drawn_small_glyph_cases_share_a_renderer` in `crates/hana_diegetic/tests/small_glyph_pixels.rs` is the slowest test that no earlier phase has worked on: median 57.5 s over 38 recorded runs on natedev. It already runs its cases on one renderer through `drawn_support::run_cases`, so the cost is inside the cases: frames, waits and captures. No stage measurement exists yet.
- **Change.** Measure each case and each stage first (app setup, settle frames, captures, readbacks). Then cut the largest measured costs inside the test code: settle at the maximum virtual step where the claim allows it, end waits on a completion signal, and share captures that two reads can use. Keep every case, glyph size, phase, tilt and pixel read.
- **Done when:** the test passes with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the small glyph claims cost as little time as feasible, and each case proves what it proves now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. A case that reads drawn pixels keeps its renderer and its pixel reads. Reuse `crates/hana_diegetic/tests/drawn_support/`; write no duplicate. A change there must keep every test that uses it green. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana_diegetic/tests/small_glyph_pixels.rs`
- `crates/hana_diegetic/tests/drawn_support/*.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter drawn_small_glyph_cases_share_a_renderer`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana_diegetic` clean.

### Phase 57: the cube face cross test, second pass

**Depends on:** Phase 56, for the tree only.

**Status:** done, no code change. Alone, the test takes about 5 s (5.3 s at load 56); its 23 to 34 s rank times come from full-suite runs under load. Stage measurement (six centres): app build 2.5 s, first unfold 0.8 s over 216 updates, the two folds 1.1 s over 432 updates, app drop 0.6 s. A trial ran each fold at the maximum virtual step and ended it when `ControlPanelFoldStep` left the root: fold updates 432 to 24, about 1 s less. No valid timing pair showed the gain: pair 1 had different grants and the lower trial load (5.96 s to 4.45 s); pair 2 had different grants and the trial was slower (4.59 s to 9.54 s). Run-to-run spread is larger than the 1 s cut, so the original bytes are restored. The costs that stay are the six fresh apps and the first unfold. A shared app would need a reset of the camera journey state between centres; the scene-reset question on the user's list covers that.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `closing_the_cross_around_any_face_keeps_every_cube_face_upright` in `crates/hana/tests/control_panel/face_layout.rs` has a median of 33.9 s over 54 recorded natedev runs; the last run took 23.2 s. Phase 24 removed its render sub-app. It builds six apps, one for each centre face. Each app opens the control panel, unfolds it to a cube, folds it to a Cross and closes the Cross around one face, with 36 frames for each fold. No stage measurement exists yet.
- **Change.** Measure each stage first: app build, panel open, unfold, each fold, and the face checks. Then cut the largest measured costs inside the test code: end each fold wait on the fold's completion signal or run it at the maximum virtual step, and share setup between centres where the start state stays the same. Keep all six centres and every face check.
- **Done when:** the test passes with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the cube face claim costs as little time as feasible, and each centre proves what it proves now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Each centre starts its Cross from the same state as now. Reuse the helpers in `crates/hana/tests/control_panel/` and `crates/hana/tests/test_support/`; write no duplicate. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana/tests/control_panel/face_layout.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter closing_the_cross_around_any_face_keeps_every_cube_face_upright`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter control_panel` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 58: the linked shader order test, first pass

**Depends on:** Phase 57, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. `linked_order_is_identical_across_processes` starts its eight child processes together and then collects them, in place of one after the other. Each child sets `RenderPlugin` with no GPU backend, because the shader link uses CPU validation only. The eight processes keep their own hash seeds, the byte comparison and its line diagnostic. A new child writes the same 100,595 bytes as the old child. App build across the eight children fell from 2.94 s to 0.67 s, and the shader wait from 0.43 s to 0.06 s. Timing pair (32 of 32 threads both, loads 20.8 and 28.5): 6.909 s to 0.351 s, 94.92% less. `hana_effects`: 90 tests passed; lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `linked_order_is_identical_across_processes` in `crates/hana_effects/tests/linked_order.rs` has a median of 29.7 s over 43 recorded natedev runs; the last run took 24.1 s. No earlier phase has worked on it. It starts eight child processes one after the other. Each child builds a full Bevy app, waits for the effect shaders and links one shader. No stage measurement exists yet.
- **Change.** Measure first: the time of each child and, inside one child, app build, shader wait and link. Then cut the largest measured costs. Start the eight children together and wait for all of them, and give each child only the plugins that its shader link needs.
- **Done when:** the test passes, eight separate processes still link the shader and compare their bytes, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the linked shader order claim costs as little time as feasible, and it proves what it proves now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep eight separate processes, each with its own hash seed, and keep the byte comparison and its line diagnostic. A child with fewer plugins must link the same shader text as now; show this with one byte comparison between the old and the new child output. Reuse `crates/hana_shader_testing/`; write no duplicate. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana_effects/tests/linked_order.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_effects --local "the time comparison needs one machine" --no-cache --filter linked_order_is_identical_across_processes`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana_effects` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana_effects` clean.

### Phase 59: the rear jack shared app count

**Depends on:** Phase 58, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done, no code change. The measurement says: do not build a shared rear jack app.

- **Groups.** The 114 tests in `crates/hana/tests/rear_jack_pixels/` (110 active, 4 ignored) use about 60 different app setups. The largest same-setup group is E1 (identity effects, `loaded_effects_jack_app`) with 11 tests. Then come N1 (number box behaviour) with 8, E5 (host matrices) with 6 and S1 (switch hover) with 5. Every other group has 4 tests or fewer, and 43 setups have one test each. The full table is in the phase measurements.
- **Trial.** One shared app ran the 11 E1 tests. The reset between tests used `Graph::clear` as it is, plus resets of definitions, transport, clocks, input, widget focus, camera state and scene entities. It took five attempts to find all the state that a reset must restore. Both final trials passed all 11 tests.
- **Result.** The shared app cut renderer builds from 13 to 1 (0.588 s to build, 0.046 s for 23 resets). But the wall time went up in both pairs: 12.001 s to 14.755 s, and 11.269 s to 12.485 s. Neither pair is valid under the pair rule. But in the second pair the shared app ran at the lower load (14.50 against 25.47) and was still slower. One app runs the 11 tests one after the other, while separate apps run them on separate test threads. The saving is in CPU time, not wall time.
- **Decision.** Build no shared-app phase. All test bytes are restored; lint passes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** About 90 tests in `crates/hana/tests/rear_jack_pixels/` each build their own app (Phase 54). Each build costs about 3 s, and the software-renderer group runs at most four of them at a time. hana ruled (2026-11-09): count the fixtures that share one App setup and measure what a shared app would save before any build. Hana's Reset Scene cannot do this: it runs only in the readiness lifecycle and clears only the graph.
- **Change.** Count the tests by App setup: plugins, systems, resources, states, camera and render target. For the largest group of tests with the same setup, measure one shared app that runs `Graph::clear` as it is and resets the group's own resources between tests. Change no test in the tree at the end of the phase.
- **Done when:** the plan doc has the table of setup groups and the measured saving for the largest group, and the tree has no test change.

#### Work Order

**Goal:** a measured answer to whether a shared rear jack app is worth a phase.

**Spec:** the seven rules of Phase 5x. This phase measures only: restore every file before it ends. Add no production code path. Use `Graph::clear` as it is.

**Files:**
- `crates/hana/tests/rear_jack_pixels/mod.rs`

**Workers:** impl for the count and the trial; no review, because the tree does not change.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter rear_jack_pixels`, with the filter narrowed to the largest group's tests, on the old tree and on the trial tree, side by side, with the wall time and the `nextest:` line of each.
- `git diff --quiet -- crates/` at the end.

### Phase 60: the startup palette log test, second pass

**Depends on:** Phase 59, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done, no code change. The cut fewer frames but showed no wall-time gain, so the original test stays.

- **Stages before** (timed run, load 29.72, 27.7 s): app build 3.0 s, warm-up 4.8 s (73 updates), Home 0.1 s, the 79 creations 13.7 s (316 publication updates, construction wait 0 s), 79 deletions 3.0 s, Screen creation 0.4 s, overview and final Home 3.9 s (43 updates). Construction ends inside the first publication update, so the fixed updates hold the cost.
- **Trial.** One publication update on each side of the construction wait, and the maximum virtual step after warm-up. Creation updates went from 316 to 166 and overview updates from 43 to 20. The timed trial run took 17.0 s at load 42.26.
- **Pairs.** Old first: 23.980 s to 24.147 s at loads 12.33 and 12.25, 32 of 32 threads. This pair is valid and shows no gain. New first: 32.485 s (16 of 32 threads, load 67.77) and 28.373 s (32 of 32, load 48.16); invalid. A separate run of the new test body took 41.7 s at load 49.54; app drop took 0.4 s. The 8.6 s gap between the timed and untimed trial runs has no cause found; the two versions run the same calls in the same order.
- **Remaining costs.** Each publication update drains log lines and publishes deferred panel bounds; no signal reports an empty log queue, so the updates stay. The deletion update drains deletion logs. The trial bytes are kept in the session record. All test bytes are restored.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `startup_palette_and_screen_overview_keep_log_in_plain_words` in `crates/hana/tests/unfold/mod.rs` is the slowest current test by its last recorded run: 26.5 s on natedev, median 50.3 s over 54 runs. Phase 28 took it from 43.5 s to 26.0 s alone on the Mac. It creates all 79 palette tools and effects one at a time. Each creation steps `PALETTE_PUBLICATION_UPDATES` twice around a construction wait, then deletes the tool. No stage measurement exists since Phase 28.
- **Change.** Measure first: warm-up, Home, each creation split into its fixed publication frames, its construction wait and its deletion, and the Screen overview. Then cut the largest measured costs inside the test code. End fixed frame counts on a completion signal where one exists, and step at the maximum virtual step where the claim allows it.
- **Done when:** the test passes with every assertion kept, all 79 creations still run through the palette commands, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the startup palette log claim costs as little time as feasible, and it proves what it proves now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every palette command, the Screen creation, the Screen overview and the log subscriber with its warning check. Reuse `crates/hana/tests/test_support/` and the helpers in `crates/hana/tests/unfold/`; write no duplicate. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana/tests/unfold/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter startup_palette_and_screen_overview_keep_log_in_plain_words`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter unfold` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 61: the diegetic shader variants test, first pass

**Depends on:** Phase 60, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. `shader_variants` keeps every assertion, descriptor source, link check, scenario coverage check and OIT check. The fixture now uses asynchronous GPU compilation, and the test validates each exact shader and definition pair once. Both trees check the same 258 pairs, from 623 prepass descriptors and 777 total descriptors. Cache calls went from 1,243 to 258.

- **Stages before** (timed run, load 52.92, 28.1 s): app build 1.1 s, first 3 updates 12.9 s, next 8 updates 2.6 s, 4 OIT updates 2.3 s, validation 8.6 s (`ShaderCache::get` 8.5 s). The first three updates held the synchronous GPU compile.
- **Stages after** (timed run, load 98.44, 16 of 32 threads, 28.2 s): app build 4.8 s, first 3 updates 2.3 s, next 8 updates 0.3 s, 4 OIT updates 0.1 s, validation 17.4 s. All 15 updates stay. The load and thread grant of this run differ from the before run, so the stage values do not compare one to one.
- **Timing pair** (higher-load rule, 32 of 32 threads on both): old tree 26.074 s at load 57.03; new tree 14.445 s at load 130.34; 44.60% less wall time. The two changes were not timed separately.
- **Costs that stay.** CPU shader composition and validation of the 258 pairs through `ShaderCache::get` is the largest cost. No production code changes.
- **Gates.** `hana_diegetic`: 2,018 tests passed and 2 skipped. Lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** `shader_variants` in `crates/hana_diegetic/tests/shader_variants.rs` has a median of 39.8 s over 49 recorded natedev runs; the last run took 20.1 s. No earlier phase has worked on its time. It builds a `DefaultPlugins` app with `DiegeticUiPlugin` and synchronous pipeline compilation, spawns panels, cameras and a tooltip host, and steps 11 updates. Then it specializes the prepass descriptors and parses and validates every owned shader variant through `ShaderCache`. No stage measurement exists yet.
- **Change.** Measure first: app build, each group of updates, the prepass specialization, and the `ShaderCache` calls with their count and the number of repeated shader and definition pairs. Then cut the largest measured costs inside the test code. Examples: validate each distinct shader and definition pair once, and step only the updates that queue the descriptors the test reads.
- **Done when:** the test passes with every assertion kept, it checks the same set of shader and definition pairs as now, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the diegetic shader variant claim costs as little time as feasible, and it proves what it proves now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every descriptor source, every link check, the scenario coverage check and the OIT check. Show that the new test checks the same set of shader and definition pairs: record the set on the old and the new tree and compare them. Reuse `crates/hana_shader_testing/`; write no duplicate. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana_diegetic/tests/shader_variants.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter shader_variants`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana_diegetic` clean.

### Phase 62: the cube fold test and the rear panel stretch test, first pass

**Depends on:** Phase 61, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. Both tests keep every assertion condition, both yaw values, all three fold shapes and all 69 tool keys. Stretch messages now name the tool key.

- **Rear panel stretch.** The test stretches all 69 tools in one frame group and asserts each tool afterwards, in place of 18 updates for each tool. Updates went from 1,242 to 18. Each tool still gets ten stretch updates and eight idle updates. The tools have separate hierarchies and no shared parent or cable, so one tool's stretch does not change another tool's inputs.
- **Rotated side fold.** Each fold stage ends when `ControlPanelFoldStep` is removed, in place of a fixed 36 updates. Fold motion updates went from 216 to 172, and every motion update still checks rigidity. The render sub-app is removed after the pointer gesture, because the remaining checks read main-world data. Both yaw values keep their own app.
- **Timing pair** (higher-load rule): old tree 32 of 32 threads, load 72.20; new tree 16 of 32 threads, load 78.57. The fold test went from 13.389 s to 6.681 s (50.10%). The stretch test went from 30.795 s to 1.631 s (94.70%).
- **Costs that stay.** The fold test keeps two app builds, and the panel opening, unfolding, camera and posing stages. No production code changes.
- **Gates.** `control_panel` and `rear_panel_stretch`: 121 tests passed. Lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Two tests that no earlier phase has worked on are near the top of the live rank. `a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle` in `crates/hana/tests/control_panel/fold.rs` has a median of 20.2 s over 61 recorded natedev runs; the last run took 15.1 s. It builds one app for each of two yaw values, and it opens and unfolds the panel in each. `rear_patch_panel_stretch_keeps_controls_rigid_and_fits_world_face` in `crates/hana/tests/rear_panel_stretch/mod.rs` has a median of 26.9 s over 49 runs; the last run took 14.9 s. It stretches one standard tool at a time and steps 18 frames for each tool. No stage measurement exists yet.
- **Change.** Measure first: app build, opening and unfolding, each fold stage, and for the stretch test the setup, the frames for each tool and the assertions. Then cut the largest measured costs inside the test code. Examples: stretch all tools in one frame group and assert each tool afterwards; make the two yaw values share what they can without changing what each yaw proves.
- **Done when:** both tests pass with every assertion kept, each yaw and each tool key is still checked, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** the rotated side fold claim and the rear panel stretch claim cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep both yaw values, every rigid-root check on every update, all three fold shapes, every tool key from `standard_cube_keys`, and each per-tool assertion with its key in the message. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana/tests/control_panel/fold.rs`
- `crates/hana/tests/rear_panel_stretch/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle --filter rear_patch_panel_stretch_keeps_controls_rigid_and_fits_world_face`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter control_panel --filter rear_panel_stretch` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 63: the size slider thumbs test, the cube face root test and two cameras panel tests, first pass

**Depends on:** Phase 62, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The size slider thumbs test runs its four independent cases on four threads: 6.445 s to 2.983 s (53.72%). Its total work does not change. The two cameras panel tests open at the largest virtual frame step and reach the production completion signal in 6 updates, not 21: 9.679 s to 9.069 s (6.30%) and 9.004 s to 8.562 s (4.91%). The cube face root trial showed no gain (4.029 s to 4.060 s), so its original bytes stay. The timing pair used 16 of 32 threads on both sides, at loads 18.29 and 12.92. Every assertion, case, saved value, pixel check and checked hold frame stays. All 164 gate tests passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Four tests that no earlier phase has worked on are near the top of the live rank. `default_and_saved_size_thumbs_start_at_their_log_positions` in `crates/hana/tests/size_slider_mapping/mod.rs` has a median of 25.9 s over 57 recorded natedev runs and builds a separate fixture for each of its four cases. `each_cube_face_can_root_the_cross_and_reopening_returns_to_inspectors` in `crates/hana/tests/control_panel/fold.rs` has a median of 15.5 s over 62 runs and settles a fixed 36 updates for each fold of each face. `cameras_info_panel_selected_member_value_change_keeps_drawing_and_box_in_row` and `selected_open_cameras_member_box_stays_still_through_pointer_hold` in `crates/hana/tests/cameras_info_panel/usability.rs` have medians of 16.6 s over 55 runs and 15.2 s over 55 runs. No stage measurement exists yet.
- **Change.** Measure first: for each test, app build, setup, each settle group with its update count, and any pixel capture. Then cut the largest measured costs inside the test code. Examples from Phases 61 and 62: end a wait on a completion signal, share one frame group among independent subjects and assert each one afterwards, and stop rendering after the last pixel read.
- **Done when:** the four tests pass with every assertion kept, each slider, saved value and cube face is still checked, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep both slider inputs, both saved values, the drawn thumb check for each case, every cube face and each reroot, reopen and pane check, and every drawn box and row check in the cameras tests. Change no production code; report any production cost with its numbers.

**Files:**
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/control_panel/fold.rs`
- `crates/hana/tests/cameras_info_panel/usability.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter default_and_saved_size_thumbs_start_at_their_log_positions --filter each_cube_face_can_root_the_cross_and_reopening_returns_to_inspectors --filter cameras_info_panel_selected_member_value_change_keeps_drawing_and_box_in_row --filter selected_open_cameras_member_box_stays_still_through_pointer_hold`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter size_slider_mapping --filter control_panel --filter cameras_info_panel` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 64: the math glow test, the overview feedback test, the float slider digits test and the two-turned member drag test, next pass

**Depends on:** Phase 63, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The float slider digits test falls from 8.023 s to 5.459 s (31.96%), and publication updates fall from 752 to 288. The two-turned member drag test falls from 14.896 s to 9.322 s (37.42%), and opening updates fall from 146 to 48. The math glow trial (5.560 s to 5.772 s) and the overview feedback trial (8.513 s to 8.770 s) showed no gain, so their original bytes stay. The timing pair used 16 of 32 threads on both sides, at loads 31.84 and 32.65. Every assertion, case and checked drag frame stays. All 19 gate tests passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Four tests are near the top of the live rank by their last run on natedev. `math_and_native_control_bodies_draw_glow_only_while_selected` in `crates/hana/tests/math_selection/mod.rs` has a median of 18.7 s over 68 runs. `mac_overview_hover_and_selection_feedback_draw_on_the_plate_edge` in `crates/hana/tests/assembly_face/board_feedback.rs` has a median of 17.3 s over 79 runs. `every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions` in `crates/hana/tests/steady_readout_precision/mod.rs` has a median of 28.5 s over 69 runs. `member_two_turned_assemblies_deep_tracks_the_pointer_each_frame` in `crates/hana/tests/selection_drag/member_kinds.rs` has a median of 21.3 s over 61 runs. No stage measurement exists for this code.
- **Change.** Measure first: for each test, app build, setup, each settle group with its update count, and any pixel capture. Then cut the largest measured costs inside the test code. Examples from Phases 61 and 62: end a wait on a completion signal, share one frame group among independent subjects and assert each one afterwards, and stop rendering after the last pixel read.
- **Done when:** the four tests pass with every assertion kept, each subject, value and frame check is still present, the stage counts show the cut, and a valid timing pair shows a lower wall time.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every tool, slider, value, viewport, pointer step, hover and selection state, and every drawn glow, digit and tracking check. Change no production code; report any production cost with its numbers. Do not run cases on threads inside a test: overlap cuts no work, and it can slow the full suite.

**Files:**
- `crates/hana/tests/math_selection/mod.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`
- `crates/hana/tests/steady_readout_precision/mod.rs`
- `crates/hana/tests/selection_drag/member_kinds.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter math_and_native_control_bodies_draw_glow_only_while_selected --filter mac_overview_hover_and_selection_feedback_draw_on_the_plate_edge --filter every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions --filter member_two_turned_assemblies_deep_tracks_the_pointer_each_frame`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter math_selection --filter board_feedback --filter steady_readout_precision --filter member_kinds` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 65: the size slider start test, the replay cover test, the close return test and the world panel words test

**Depends on:** Phase 64, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The close return test falls from 41.579 s to 16.752 s (59.71%), and its Screen waits fall from 480 updates to 96 for the same virtual time. The world panel words test falls from 15.897 s to 4.135 s (73.99%), and its panel waits fall from 690 updates to 50. Both pairs pass the higher-load rule. The replay cover trial (20.009 s to 18.544 s) did not keep a change, so its original bytes stay. The size slider start test keeps its threaded form and original bytes: the one-app form without threads ran 9.572 s against 5.223 s, and the showrunner ruled that wall time decides. The no-threads clause in this Work Order was the director's own and did not hold. One shared helper, `test_support::step_interval_at_maximum_frame_step`, holds the settle calculation. Every assertion stays. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-09 at 16:04 EST gives these natedev times. `default_and_saved_size_thumbs_start_at_their_log_positions` in `crates/hana/tests/size_slider_mapping/mod.rs` has a median of 23.8 s over 66 runs. Phase 63 put its four cases on threads, which overlaps the work and does not cut it. `every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes` in `crates/hana/tests/startup_animation/cover_frames.rs` has a median of 29.4 s over 64 runs. `close_draws_the_screen_as_it_was_before_open` in `crates/hana/tests/assembly_face/close_return.rs` has a median of 18.4 s over 72 runs. `world_panel_words_match_drawn_pixels` in `crates/hana_diegetic/tests/tooltip_drawn_words.rs` has a median of 17.3 s over 44 runs, and no phase has worked on it.
- **Change.** Measure first: for each test, app build, setup, each settle group with its update count, and any pixel capture. Then cut the largest measured costs inside the test code. Remove the threads from the size slider test, and cut its work: one app for the four cases where the cases do not change each other's inputs.
- **Done when:** the four tests pass with every assertion kept, each case, size, frame and word check is still present, the stage counts show the cut, the size slider test has no threads, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every slider, saved value, replay frame, pause frame, size, close step, panel word and pixel check. Change no production code; report any production cost with its numbers. Do not run cases on threads inside a test: overlap cuts no work, and it can slow the full suite.

**Files:**
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/startup_animation/cover_frames.rs`
- `crates/hana/tests/assembly_face/close_return.rs`
- `crates/hana_diegetic/tests/tooltip_drawn_words.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter default_and_saved_size_thumbs_start_at_their_log_positions --filter every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes --filter close_draws_the_screen_as_it_was_before_open`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter world_panel_words_match_drawn_pixels`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter size_slider_mapping --filter cover_frames --filter close_return` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --filter tooltip_drawn_words` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` and `bash ~/.claude/scripts/direct/verify.sh lint hana_diegetic` clean.

### Phase 66: the focused overview tests and the two render warmup tests, next pass

**Depends on:** Phase 65, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The live jack control retirement test falls from 13.291 s to 2.331 s (82.46%), and its app updates fall from 3,556 to 83: the real control refresh still runs after each unit through the final row retirement. The saved launch test falls from 11.677 s to 11.389 s (2.47%): the source app has no render sub-app, and the launch fixture uses Completion pacing, so its updates fall from 252 to 142. Both runs of the pair had 16 of 32 threads, at loads 19.47 and 19.58. The three focused overview trials were slower (12.378 s to 19.946 s, 12.415 s to 19.998 s, 11.322 s to 15.882 s), so `overview.rs` keeps its original bytes. Every assertion stays. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-09 at 16:04 EST gives these natedev times. In `crates/hana/tests/assembly_face/overview.rs`, `mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport` has a median of 21.3 s over 76 runs, the same test at the demo viewport has a median of 20.8 s over 68 runs, and `mac_focused_show_words_and_outputs_share_a_readable_frame_at_both_sizes` has a median of 17.3 s over 73 runs. `live_jack_control_retirement_preserves_help_links_until_row_roles_retire` in `crates/hana/tests/render_warmup/finer_units.rs` has a median of 31.2 s over 66 runs. `a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection` in `crates/hana/tests/render_warmup/mod.rs` has a median of 25.7 s over 71 runs.
- **Change.** Measure first: for each test, app build, setup, each settle group with its update count, and any pixel capture. Then cut the largest measured costs inside the test code. Phase 65 cut unchecked waits with `test_support::step_interval_at_maximum_frame_step`.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every viewport, size, member, output, help link, row role, saved tool, text and selection check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana/tests/assembly_face/overview.rs`
- `crates/hana/tests/render_warmup/finer_units.rs`
- `crates/hana/tests/render_warmup/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter mac_focused_members_frame_drawn_parts_and_readable_words --filter mac_focused_show_words_and_outputs_share_a_readable_frame_at_both_sizes --filter live_jack_control_retirement_preserves_help_links_until_row_roles_retire --filter a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter overview_tests --filter render_warmup` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 67: the fresh scene startup test, the cell assignment test, the bar fade test and the uncabled decimal rows test

**Depends on:** Phase 66, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The fresh scene startup test falls from 15.261 s to 8.934 s (41.46%): it checks completion and log words, so it sets a larger warmup frame allowance. The cell assignment test falls from 15.362 s to 9.703 s (36.84%): its close waits and reopen settles use the maximum virtual frame step. Both runs of the pair had 32 of 32 threads, at loads 25.66 and 27.64. The bar fade trial cut no updates, and the shared-app trial for the uncabled decimal rows test exhausted GPU memory, so `bar_fade.rs` and `modulation_affordance_pixels.rs` keep their original bytes. Every assertion stays. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-09 at 18:53 EST gives these natedev times, median and then last run. `fresh_scene_startup_reaches_home_with_plain_log_words` in `crates/hana/tests/unfold/mod.rs`: 20.8 s and 28.6 s. `mac_overview_cell_assignment_repeats_in_saved_identity_chain_order` in `crates/hana/tests/assembly_face/board_feedback.rs`: 20.3 s and 17.0 s. `both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed` in `crates/hana/tests/startup_animation/bar_fade.rs`: 26.8 s and 11.1 s. `uncabled_decimal_rows_fill_their_column_and_recover_after_lending_room_to_reach` in `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`: 13.7 s and 14.4 s.
- **Change.** Measure first: for each test, app build, setup, each settle group with its update count, and each pixel capture. Then cut the largest measured costs inside the test code. In Phase 66, the maximum virtual step made the focused overview tests slower, so time each use of it.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every viewport, boot mode, dismiss case, host, reopen, cover, log word, warning and pixel check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana/tests/unfold/mod.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`
- `crates/hana/tests/assembly_face/panel_board.rs`
- `crates/hana/tests/assembly_face/stage_readability.rs`
- `crates/hana/tests/startup_animation/bar_fade.rs`
- `crates/hana/tests/startup_animation/mod.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter fresh_scene_startup_reaches_home_with_plain_log_words --filter mac_overview_cell_assignment_repeats_in_saved_identity_chain_order --filter both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed --filter uncabled_decimal_rows_fill_their_column_and_recover_after_lending_room_to_reach`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter fresh_scene_startup --filter overview_tests --filter startup_animation --filter rear_jack_pixels` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 68: the startup palette log test and four render warmup tests, warmup allowance pass

**Depends on:** Phase 67, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The startup palette log test falls from 52.422 s to 28.483 s (45.67%) with a larger warmup frame allowance; it checks completion, log words and panel measurements. The saved scene test falls from 11.310 s to 8.970 s (20.69%), and the repeated scene mesh test from 8.882 s to 8.013 s (9.78%), with Completion pacing. The old run had 32 of 32 threads at load 15.35; the new run had 16 of 32 threads at load 65.63, and each kept change is faster at the higher load. Warmup falls from 75 to 6 updates, 146 to 10 updates and 145 to 14 updates. The two pipeline tests already use Completion pacing, so they keep their original bytes. `warmup_draws_a_box_with_a_selected_screen_before_reveal` keeps the production allowance and steps the real warmup loop, so the split warmup path stays covered. Every assertion stays. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-09 at 18:53 EST has `startup_palette_and_screen_overview_keep_log_in_plain_words` in `crates/hana/tests/unfold/mod.rs` as the slowest live test: median 47.0 s, last run 62.7 s. In `crates/hana/tests/render_warmup/mod.rs`, `a_save_after_the_warmup_differs_only_in_the_tool_id_counter` has a median of 19.8 s, and the three tests that use frame-budget pacing or `pipelines_the_warmup_missed` take 8 to 10 s each on the Mac.
- **Change.** Phase 67 cut the fresh scene startup test by 41.46% with `test_support::set_warmup_frame_allowance`, and Phase 66 cut updates with Completion pacing. Measure first, then apply these to each test whose claim is not the per-frame allowance. Phase 60 found no gain in the startup palette test from other cuts.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every palette, overview, log word, saved byte, mesh instance, cover, tool kind and pipeline check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana/tests/unfold/mod.rs`
- `crates/hana/tests/render_warmup/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter startup_palette_and_screen_overview_keep_log_in_plain_words --filter a_save_after_the_warmup_differs_only_in_the_tool_id_counter --filter repeated_scene_mesh_instances_do_not_keep_warmup_tools_under_the_cover --filter creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline --filter creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter startup_palette --filter fresh_scene_startup --filter render_warmup` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 69: the two registered tool body tests and the two slow landing geometry tests, fifth pass

**Depends on:** Phase 68, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The body creation test falls from 21.897 s to 17.008 s (22.33%): its checks read main-world meshes, materials and view visibility, so it removes the render sub-app. The body pixel test falls from 19.929 s to 16.424 s (17.59%): it keeps all 18 captures and uses two publication updates in place of eight for each camera or selection change. The landing distance test falls from 9.711 s to 7.896 s (18.69%), and the oblique centring test from 9.682 s to 7.900 s (18.41%): their shared mixed run removes the render sub-app and adds each body at the maximum virtual frame step, and each Add keeps its landing completion signal. The first timing pair was invalid and is discarded (load difference 34.39). In the second pair the old run had 32 of 32 threads at load 10.62 and the new run had 16 of 32 threads at load 13.41, and each change is faster at the higher load. All 84 creation commands and every assertion stay. Production creation and reconciliation remain the largest body-test cost. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-09 at 19:54 EST has the two repair three tests first, at 53.6 s and 41.1 s under load; Phase 52 timed them alone at 16.5 s and 16.0 s after five passes, so this phase leaves them. Next are `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`, last 34.1 s, median 44.7 s) and `every_registered_tool_body_has_depth_and_edge_contrast` (`crates/hana/tests/rounded_box/body_pixels.rs`, last 31.6 s, median 37.1 s), last changed in Phase 6. In `crates/hana/tests/placement_disk/landing_geometry.rs`, `placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views` has a median of 25.0 s and `placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view` a median of 24.0 s. Where the time of these four tests goes now is not measured.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 68 where they fit: asynchronous GPU compile for a test that reads no pixels, the maximum virtual frame step, one frame group for independent cases, removal of the render sub-app, and an end on a completion signal. Change no production code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every registered tool kind, body mesh, depth and contrast check, landing distance, view, disk and framing check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/tests/placement_disk/landing.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter every_registered_tool_creation_draws_its_body --filter every_registered_tool_body_has_depth_and_edge_contrast --filter placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views --filter placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool --filter rounded_box --filter placement_disk` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 70: the crowded device chooser gap test, the home floor info panel test and the four registered kind cable size batches

**Depends on:** Phase 69, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The chooser gap test falls from 2.369 s to 1.123 s (52.60%): its four separate apps share one production typography build in place of four. The home floor test falls from 4.680 s to 2.177 s (53.48%): its 960 ms panel wait and 2400 ms Home wait use the maximum virtual frame step (60 to 4 updates and 150 to 10 updates), and the layer change uses two publication updates in place of eight. The cable size batches fall from 5.868 s to 3.011 s (48.69%), 6.121 s to 4.792 s (21.71%), 5.919 s to 2.850 s (51.85%) and 6.022 s to 2.957 s (50.90%): each update group holds at most four independent registered kinds, and app updates fall from 919 to 318, 693 to 399, 926 to 283 and 935 to 283. The timing pair is valid: 32 of 32 threads for each run, at loads 20.94 and 18.87. All 173 assertion bodies stay. A settle timeout in a cable batch now names the tool entities in its group, and the log names the kinds that the group holds. `device_chooser/mod.rs` keeps its original bytes. Production app updates remain the largest cable cost. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of 2026-11-09 at 19:54 EST, `device_choosers_leave_the_same_gap_on_all_four_sides_of_the_card` (`crates/hana/tests/device_chooser/crowded.rs`) has a median of 17.4 s and builds one app for each of four cards. `info_panel_rear_jacks_do_not_draw_on_the_home_floor` (fixture in `crates/hana/tests/frame_time_info_panel/pixels.rs`) has a median of 15.0 s. The four `cable_keeps_tool_size_for_registered_kind_batch_*` tests in `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs` have medians of 16.0 to 16.5 s. No phase has changed the first two tests. Where the time of these six tests goes now is not measured.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 69 where they fit: asynchronous GPU compile for a test that reads no pixels, the maximum virtual frame step, one frame group or app for independent cases, removal of the render sub-app, fewer publication updates before a capture, and an end on a completion signal. Change no production code.
- **Done when:** the six tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these six claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every card position, side, gap, floor pixel, registered tool kind, port, cable and size check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana/tests/device_chooser/crowded.rs`
- `crates/hana/tests/device_chooser/mod.rs`
- `crates/hana/tests/frame_time_info_panel/pixels.rs`
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter device_choosers_leave_the_same_gap_on_all_four_sides_of_the_card --filter info_panel_rear_jacks_do_not_draw_on_the_home_floor --filter cable_keeps_tool_size_for_registered_kind_batch`, on the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter device_chooser --filter info_panel --filter cable_keeps_tool_size` green with no assertion edits.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 71: the texture downscale pixel test, the Blender pan label test, the selected faults card bounds test and the scroll indicator pixel test

**Depends on:** Phase 70, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The Blender label test falls from 2.580 s to 1.246 s (51.71%): one app draws its three labels in place of three apps. The selected faults card bounds test falls from 12.884 s to 2.830 s (78.03%): it reads main-world bounds only, so each app removes its render sub-app. The scroll indicator pixel test falls from 2.140 s to 1.808 s (15.51%): its virtual waits use the maximum frame step, and interval updates fall from 285 to 15. Timing pairs: 16 of 32 threads for each run, at loads 56.36 and 47.07 (label) and 55.15 and 48.72 (faults). The scroll pair is valid under the higher-load rule, at 33.32 and 78.49. All 281 assertion bodies stay. The downscale test keeps its original bytes: its app setup cost is in a private renderer helper outside this phase's path list. That is a candidate for a later phase. Phase 72 removes the label fixture's added `Identity` readiness case, because the measured trial shows no update saved by it.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of 2026-11-10 at 08:17 EST, `texture_pass_pixels_downscale_ties_select_right_and_lower_luma` (`crates/hana_effects/tests/effects_pixels.rs`) has a median of 15.6 s. `blender_pan_label_draws_lowercase_middle_after_shift` (test module of `crates/hana_lagrange/src/input/control_summary.rs`) has a median of 15.8 s. `selected_faults_card_bounds_match_short_and_overflowing_drawn_faces` (test module of `crates/hana/src/selection/entity/selection_bounds.rs`) has a median of 12.8 s. `scroll_indicator_pixels` (`crates/hana_diegetic/tests/scroll_indicator_pixels.rs`) has a median of 12.6 s. No phase has changed these four tests. Where their time goes now is not measured.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 70 where they fit. Change only test code; in the two `src` files, change only the test module.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every pixel check, luma tie case, label word, card bound, scroll case and thumb contrast check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay.

**Files:**
- `crates/hana_effects/tests/effects_pixels.rs`
- `crates/hana_lagrange/src/input/control_summary.rs`
- `crates/hana/src/selection/entity/selection_bounds.rs`
- `crates/hana_diegetic/tests/scroll_indicator_pixels.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana_effects --local "the time comparison needs one machine" --no-cache --filter texture_pass_pixels_downscale_ties_select_right_and_lower_luma`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_lagrange --local "the time comparison needs one machine" --no-cache --filter blender_pan_label_draws_lowercase_middle_after_shift`
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter selected_faults_card_bounds_match_short_and_overflowing_drawn_faces`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter scroll_indicator_pixels`
- Green with no assertion edits: `verify.sh test hana_effects --filter texture_pass_pixels`, `verify.sh test hana_lagrange --filter control_summary`, `verify.sh test hana --filter selection_bounds`, `verify.sh test hana_diegetic --filter scroll_indicator_pixels`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.
### Phase 72: mark the tests that need real hardware as ignored

**Depends on:** Phase 71, for the tree only: a source edit in the shared worktree cancels the other phase's runs. The sweep is read-only and runs beside Phase 71.

**Status:** done. Five tests that need real hardware now carry an ignore reason: three Linux camera tests, one Windows camera test and one two-monitor screen capture test. The command in this section runs only these five; the user runs it on their word, and nobody ran it in this phase. Two tests with a fake backend used a node number that a real camera can hold, so the Linux claim probe could open that real node; they now use `u32::MAX`. The two `platform_selection.rs` enumeration tests stay unmarked, because they read device lists and open no device. A `real-camera` nextest group runs the three Linux camera tests one at a time. The label fixture in `control_summary.rs` waits for `Compensated` again. Every assertion body stays. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The user, 2026-11-10: a test in the suite must not depend on real hardware. A hardware test is marked ignore and runs only when the user can guarantee the hardware is available. A test that only skips when the device is absent counts, because it still runs when a device is attached.
- **Change.** Mark `linux_camera_delivers_a_frame_through_production_reporter_and_driver` and `linux_camera_production_busy_open_reports_failure_then_recovers_after_holder_exits`, and every other workspace test that needs real hardware, with `#[ignore = "..."]`. Keep every assertion body.
- **Done when:** the default suite runs no test that needs real hardware, this section names one exact command that runs only the ignored hardware tests, and the checkpoint notice lists each marked test.

**Run the hardware tests.** Run this only when the user says the hardware is present. It needs a free UVC camera at `/dev/video0` and two real monitors with screen capture authorization on natedev. The Windows test compiles only on Windows, so this command does not run it on natedev. An ignored run is a filtered run. It is never a full package pass. The three Linux camera tests run one at a time, in the `real-camera` test group.

```sh
bash ~/.claude/scripts/direct/verify.sh test --filter linux_camera_delivers_a_frame_through_production_reporter_and_driver --filter linux_camera_production_busy_open_reports_failure_then_recovers_after_holder_exits --filter a_real_camera_reads_again_after_two_silent_bounds --filter windows_camera_delivers_a_frame_through_production_reporter_and_driver --filter linux_two_real_monitors_advance_publications_concurrently_without_a_hana_window --run-ignored only --local "these tests compile only on Linux and need the natedev camera and monitors"
```

#### Work Order

**Goal:** the default suite needs no real hardware.

**Spec:** add or reword `#[ignore = "..."]` attributes on the five tests that need real hardware. Two fake-backend tests can reach the real claim probe at `/dev/video9`: give their fixtures a node number that cannot exist, `u32::MAX`, as `catalog.rs` does. Change no assertion, no production code and no test name.

**Files:**
- `crates/hana_video/tests/linux_camera/delivery.rs`
- `crates/hana_video/tests/linux_camera/bounded_open.rs`
- `crates/hana_video/tests/windows_camera/delivery.rs`
- `crates/hana/tests/device_free_recipe/screen_capture.rs`
- `crates/hana/tests/device_free_recipe/camera_palette.rs`
- `.config/nextest.toml`
- `crates/hana_lagrange/src/input/control_summary.rs`

**Workers:** impl2 for the sweep and the marks; no review while only test attributes change.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana_video` green.
- `bash ~/.claude/scripts/direct/verify.sh test hana --filter device_free_recipe` green.
- `bash ~/.claude/scripts/direct/verify.sh test hana_lagrange --filter control_summary` green.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.
### Phase 73: the stepped warmup parity test, the native installation deadline test, the deep member drag test and two size slider tests

**Depends on:** Phase 72, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. The stepped warmup parity test falls from 12.643 s to 7.003 s (44.61%): its simulated unit cost falls to one sixty-fourth of the frame allowance, so updates fall from 156 to 32, and the stepped warmup still spans more than one update. The native installation deadline test falls from 11.711 s to 7.413 s (36.70%): it reads main-world state and supplies its render reports through the fence helper, so it removes the render sub-app; all 39 boundaries stay. The deep member drag test falls from 8.508 s to 6.126 s (28.00%): unchecked settles use the maximum virtual frame step (122 to 92 updates), and checked drag frames keep their 16 ms step. The slider double-click test falls from 4.080 s to 3.460 s (15.20%): it removes the render sub-app. The default and saved slider thumb test keeps its original bytes, because its private fixture owns the setup. The pair is valid: 16 of 32 threads for each run, at loads 20.70 and 16.48. All 420 assertion bodies stay. Production slider setup remains the largest slider cost, at 10.23 s across six app builds; its private helper is a candidate for a later phase. The test and lint gates passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of 2026-11-10 at 10:27 EST, `stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness` (`crates/hana/tests/render_warmup/mod.rs`) has a median of 19.1 s and a last run of 103.4 s. `deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render` (`crates/hana/tests/render_warmup/native_creation.rs`) has a median of 20.2 s and a last run of 46.5 s. `member_two_turned_assemblies_deep_tracks_the_pointer_each_frame` (`crates/hana/tests/selection_drag/member_kinds.rs`) has a median of 18.8 s and a last run of 23.5 s. `default_and_saved_size_thumbs_start_at_their_log_positions` and `size_thumb_double_click_restores_the_exact_authored_default` (`crates/hana/tests/size_slider_mapping/mod.rs`) have medians of 19.9 s and 15.4 s. Where their time goes now is not measured.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 71 where they fit. Change only test code.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. The stepped warmup must still span more than one update, and the reference warmup must still finish in one update. Every native installation boundary in the deadline test stays. The deep member drag test still checks the pointer on each frame. Keep every size slider position and restored value. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. `warmup_draws_a_box_with_a_selected_screen_before_reveal` keeps the production allowance; do not change it.

**Files:**
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/render_warmup/finer_units.rs`
- `crates/hana/tests/render_warmup/native_creation.rs`
- `crates/hana/tests/render_warmup/render_app.rs`
- `crates/hana/tests/selection_drag/member_kinds.rs`
- `crates/hana/tests/selection_drag/mod.rs`
- `crates/hana/tests/size_slider_mapping/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of the run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness --filter deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render --filter member_two_turned_assemblies_deep_tracks_the_pointer_each_frame --filter default_and_saved_size_thumbs_start_at_their_log_positions --filter size_thumb_double_click_restores_the_exact_authored_default`
- Green with no assertion edits: `verify.sh test hana --filter render_warmup --filter selection_drag --filter size_slider_mapping`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.
### Phase 74: the size slider fixture, the float slider readout test, two mirrored text tests and the texture downscale pixel test

**Depends on:** Phase 73, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. Three changes stay. The control tool mirrored text test falls from 10.061 s to 2.776 s: its source panels wait two publication updates, not eight, and all seven panels and 35 face captures stay. The float slider readout test falls from 14.085 s to 4.079 s: each proposal group waits one publication update, not two, so publication updates fall from 288 to 144, and all 20 tools and 18 parameter groups stay. The texture downscale test falls from 2.215 s to 1.074 s: one renderer serves the three sources, in place of three, and all three pixel reads and every luma tie case stay. The Hana pair is valid under the higher-load rule: 10 of 32 threads for each run, at loads 31.13 and 69.12. The downscale pair is valid under the same rule: 16 of 32 threads for each run, at loads 35.56 and 53.82. The old run of the Hana pair was slow, so its ratios are larger than the true gain. The stage timers give a closer size: control 3.20 s to 2.18 s, float 6.25 s to 3.40 s, downscale 1.72 s to 0.69 s. Two changes did not stay. The palette mirrored text test was slower (2.405 s to 4.324 s), so `palette_pixels.rs` keeps its original bytes. The size slider fixture made its two target tests faster, but all eight of its measured users were slower in a valid pair at 32 of 32 threads, at loads 27.90 and 27.02, so the slider files keep their original bytes. `pixels::feedback_app` does not change. All 294 assertion bodies stay. No test name changes. Production setup remains the largest cost in these tests: seven feedback app builds take 13.079 s in total. The gates ran on the tree before the merge of rustc 1.99.1: 107 Hana tests, five effects tests and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the rank of 2026-11-10 at 10:54 EST, `control_tool_creation_panel_text_never_draws_mirrored` (`crates/hana/tests/control_tool_creation/mod.rs`) has a median of 26.1 s. `every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions` (`crates/hana/tests/steady_readout_precision/mod.rs`) has a median of 23.5 s. `palette_panel_text_never_draws_mirrored` (`crates/hana/src/tool/command_palette/palette_pixels.rs`) has a median of 19.1 s. `default_and_saved_size_thumbs_start_at_their_log_positions` and `size_value_field_commits_native_units_without_track_conversion` (`crates/hana/tests/size_slider_mapping/mod.rs`) have medians of 18.0 s and 15.3 s; Phase 73 measured 10.23 s across six slider app builds in their private fixture, which was outside its path list. `texture_pass_pixels_downscale_ties_select_right_and_lower_luma` (`crates/hana_effects/tests/effects_pixels.rs`) has a median of 14.9 s; Phase 71 found its app setup cost in `render_support/mod.rs`, which was outside its path list.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 73 where they fit. Change only test code; `palette_pixels.rs` holds only tests.
- **Done when:** the six tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these six claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every mirrored-text check, readout digit case, slider position, luma tie case and pixel read. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture must not slow the other tests that use the fixture; `pixels::feedback_app` has other users, so change it only with a timed check on those users.

**Files:**
- `crates/hana/tests/control_tool_creation/mod.rs`
- `crates/hana/tests/steady_readout_precision/mod.rs`
- `crates/hana/src/tool/command_palette/palette_pixels.rs`
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/size_slider_mapping/fixture.rs`
- `crates/hana/tests/size_slider_mapping/pointer.rs`
- `crates/hana/tests/size_slider_mapping/value_field.rs`
- `crates/hana/tests/size_slider_mapping/drawn_thumb.rs`
- `crates/hana/tests/frame_time_info_panel/pixels.rs`
- `crates/hana_effects/tests/effects_pixels.rs`
- `crates/hana_effects/tests/render_support/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter control_tool_creation_panel_text_never_draws_mirrored --filter every_shipped_float_slider_draws_three_significant_digits_at_defaults_limits_and_drag_positions --filter palette_panel_text_never_draws_mirrored --filter default_and_saved_size_thumbs_start_at_their_log_positions --filter size_value_field_commits_native_units_without_track_conversion`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_effects --local "the time comparison needs one machine" --no-cache --filter texture_pass_pixels_downscale_ties_select_right_and_lower_luma`
- Green with no assertion edits: `verify.sh test hana --filter control_tool_creation --filter steady_readout_precision --filter palette_pixels --filter size_slider_mapping --filter frame_time_info_panel` and `verify.sh test hana_effects --filter texture_pass_pixels`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.
### Phase 75: two text beam tests, the layout face stipple test, the cameras zoom drag test, the loaded device report test and the focused show words test

**Depends on:** Phase 74, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. All six changes stay. The text beam hide test falls from 5.639 s to 2.532 s, and the text beam corner test falls from 5.127 s to 2.778 s: each placement wait runs at the maximum frame step, so 64 updates fall to 6, and every pixel read, beam corner and turned angle stays. The layout face stipple test falls from 10.988 s to 5.198 s: one scene serves both angles, in place of two scene builds. The clear reference hides the preview parent and restores its visibility before the next angle, so the first angle does not change the input of the second, and all four captures stay. The cameras zoom drag test falls from 8.226 s to 3.463 s: the two hover zoom settles run at the maximum frame step, so 240 updates fall to 16, and every drag step stays. The loaded device report test falls from 8.737 s to 5.624 s: each annunciator check waits two publication updates in place of the full presentation settle, so 60 updates fall to 20, and every device state and load origin stays. The focused show words test falls from 12.866 s to 7.910 s: a one-second maximum virtual step cuts the focus updates from 218 to 164, and both viewport sizes stay. The pair is valid: 32 of 32 threads for each run, at loads 26.67 and 31.66, and the new run has the higher load. An earlier pair was not valid (16 and 32 threads) and does not count. All 439 assertion bodies stay. No test name changes. No production code changes. Production waits remain the largest cost: the device presentation settles take 8.285 s, and the focused show settles take 11.293 s. The gates ran before the merge of init/catalyst d931ff103b: 184 tests passed on the Mac, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 12:43 EST gives these natedev medians and last runs. In `crates/hana/tests/control_tool_creation/show_creation/beam_pixels.rs`, `a_text_beam_hides_on_the_culled_back_and_returns_with_its_target` has a median of 13.1 s and a last run of 18.3 s, and `a_text_beam_lights_every_far_corner_without_washing_out_the_words` has a median of 13.8 s and a last run of 15.6 s. `open_frame_time_layout_face_draws_without_a_stipple_strip` (`crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`) has a median of 14.3 s and a last run of 19.1 s. `open_cameras_translation_x_drags_after_continuous_hover_zoom_above_twelve_points` (`crates/hana/tests/cameras_info_panel/member_sliders.rs`) has a median of 15.8 s and a last run of 12.5 s. `loaded_device_reports_distinguish_unselected_unobserved_absent_and_later_present_for_both_load_origins` (`crates/hana/tests/device_free_recipe/devices.rs`) has a median of 13.9 s and a last run of 8.9 s. `mac_focused_show_words_and_outputs_share_a_readable_frame_at_both_sizes` (`crates/hana/tests/assembly_face/overview.rs`) has a median of 14.8 s and a last run of 9.6 s; Phase 66 restored the two other focused overview tests in this file, because a larger step made them slower.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 74 where they fit. Change only test code.
- **Done when:** the six tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these six claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every pixel read, beam corner, turned angle, drag step, device state, load origin and viewport size. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture must not slow the other tests that use the fixture, so time those users before a shared fixture change stays. `frame_time_scene`, `open_scene_at_maximum_step` and `face_drawing` have cable test users that belong to cables-unit, and `opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows` stays as it is.

**Files:**
- `crates/hana/tests/control_tool_creation/show_creation/beam_pixels.rs`
- `crates/hana/tests/control_tool_creation/show_creation/mod.rs`
- `crates/hana/tests/assembly_face/frame_time_assembly/mod.rs`
- `crates/hana/tests/cameras_info_panel/member_sliders.rs`
- `crates/hana/tests/cameras_info_panel/usability.rs`
- `crates/hana/tests/cameras_info_panel/fixture.rs`
- `crates/hana/tests/device_free_recipe/devices.rs`
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter a_text_beam_hides_on_the_culled_back_and_returns_with_its_target --filter a_text_beam_lights_every_far_corner_without_washing_out_the_words --filter open_frame_time_layout_face_draws_without_a_stipple_strip --filter open_cameras_translation_x_drags_after_continuous_hover_zoom_above_twelve_points --filter loaded_device_reports_distinguish_unselected_unobserved_absent_and_later_present_for_both_load_origins --filter mac_focused_show_words_and_outputs_share_a_readable_frame_at_both_sizes`
- Green with no assertion edits: `verify.sh test hana --filter show_creation --filter frame_time_assembly --filter cameras_info_panel --filter device_free_recipe --filter assembly_face::overview`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 76: the texture rounding pixel test, the two focused member overview tests, the rotated side fold test and the two startup camera turn tests

**Depends on:** Phase 75, for the tree only: a source edit in the shared worktree cancels the other phase's runs, and both phases time tests.

**Status:** done. All six changes stay. The director implemented this phase without workers, because the Codex accounts reached their usage limit. The two focused member overview tests fall from 19.687 s to 9.792 s (compact) and from 19.736 s to 9.761 s (demo): a one-second maximum virtual step cuts the focus updates from 640 to 448, and both viewport sizes and every bound and word size stay. The rotated side fold test falls from 7.414 s to 4.466 s: its camera wait runs at the maximum frame step, so 120 updates fall to 8, and every fold step stays. The startup camera turn test falls from 3.182 s to 1.993 s, and the landed word test falls from 3.813 s to 2.455 s: the cover cameras stay off while playback advances, so no frame renders until the next capture, and every capture stays. `capture_landed_word` does not change for its seven other users. The texture rounding pixel test falls from 1.518 s to 1.123 s: one renderer renders the reference frames, lowers the interpolated UV and renders the actual frames, in place of two renderers. The Hana pair is valid: 32 of 32 threads at load 34.14 for the old run, 16 of 32 threads at load 51.45 for the new run, and the new run has the higher load and is faster for each test. The effects pair is valid: 32 of 32 threads for each run, at loads 22.60 and 20.91. An earlier effects pair was not valid (16 and 32 threads) and does not count. All 309 assertion bodies stay. No test name changes. No production code changes. Lint passed, and 245 Hana tests and five effects tests passed. The gates ran before the merge of init/catalyst fa777e4276 (cables P2).

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 13:27 EST gives these natedev medians and last runs. In `crates/hana_effects/tests/effects_pixels.rs`, `texture_pass_pixels_ignore_interpolated_uv_rounding` has a median of 12.2 s and a last run of 25.7 s; it builds one renderer for the reference and one for the lower UV. In `crates/hana/tests/assembly_face/overview.rs`, `mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport` has a median of 18.7 s and a last run of 17.4 s, and `mac_focused_members_frame_drawn_parts_and_readable_words_at_demo_viewport` has a median of 18.2 s and a last run of 17.8 s. Phase 66 restored these two, because a larger step made them slower; Phase 75 cut the focused show words test in the same file with a one-second maximum virtual step. `a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle` (`crates/hana/tests/control_panel/fold.rs`) has a median of 16.1 s and a last run of 18.2 s. In `crates/hana/tests/startup_animation/camera_turn.rs`, `the_landed_word_and_bar_match_a_front_on_only_landing` has a median of 14.4 s and a last run of 9.9 s, and `the_turn_keeps_the_launch_bar_fixed_and_lit` has a median of 12.8 s and a last run of 7.5 s.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 75 where they fit. Change only test code.
- **Done when:** the six tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change.

#### Work Order

**Goal:** these six claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every pixel read, texture case, viewport size, overview member, fold shape, turn frame and landing check. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture must not slow the other tests that use the fixture, so time those users before a shared fixture change stays. `mac_overview_with_native_cases` serves the focused show words test and the title ink test, and the `startup_animation` fixtures serve the bar fade and cover frame tests.

**Files:**
- `crates/hana_effects/tests/effects_pixels.rs`
- `crates/hana_effects/tests/render_support/mod.rs`
- `crates/hana/tests/assembly_face/overview.rs`
- `crates/hana/tests/control_panel/fold.rs`
- `crates/hana/tests/control_panel/mod.rs`
- `crates/hana/tests/startup_animation/camera_turn.rs`
- `crates/hana/tests/startup_animation/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport --filter mac_focused_members_frame_drawn_parts_and_readable_words_at_demo_viewport --filter a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle --filter the_landed_word_and_bar_match_a_front_on_only_landing --filter the_turn_keeps_the_launch_bar_fixed_and_lit`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_effects --local "the time comparison needs one machine" --no-cache --filter texture_pass_pixels_ignore_interpolated_uv_rounding`
- Green with no assertion edits: `verify.sh test hana --filter assembly_face::overview --filter control_panel --filter startup_animation` and `verify.sh test hana_effects --filter texture_pass_pixels`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 77: the two bar fade tests, the shipped replay cover test, the widest letter gap test and the closing cross test

**Depends on:** Phase 76, for the tree only: Phase 76 changed `camera_turn.rs`, and this phase moves its cover camera helper.

**Status:** done. All changes stay. The director implemented this phase without workers, because the Codex accounts reached their usage limit. The shipped replay cover test falls from 10.838 s to 5.245 s: it lands the word with the cover cameras off, the covered-frame check compares 16-pixel runs to exact black as one byte compare and checks pixel by pixel only in other runs (1 to 2 ms against 13 to 27 ms for each frame), and a pause frame with the same bytes as the first pause frame skips the word-mask compare. Its pause loop no longer calls the covered-frame check, because `assert_cover_fade_over_scene` already checks every frame from frame 1. The closing cross test falls from 8.564 s to 2.433 s: it builds its six control panel apps with no GPU, because it reads only the main world, and `settle_frames` steps normally when an app has no render sub-app. `capture_landed_word` now advances with the cover cameras off, so the two bar fade tests fall from 7.412 s to 5.601 s and from 5.153 s to 3.813 s, and the widest letter gap test falls from 4.759 s to 3.643 s. The camera turn landed test uses `capture_landed_word` again, and the cover camera helpers move to `startup_animation/mod.rs`. The six other users of the two changed shared helpers are all faster in the same pair (for example 4.778 s to 3.559 s and 3.566 s to 2.566 s). The pair is valid: 16 of 32 threads for each run, at loads 36.46 and 30.87. A faster per-channel pixel compare was tried, was not faster, and was not kept. No test name changes. No production code changes. Lint passed, and 245 Hana tests passed. The gates ran before the merge of init/catalyst ee6106bb7a (cables P3).

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 15:30 EST gives these natedev medians and last runs. In `crates/hana/tests/startup_animation/bar_fade.rs`, `both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed` has a median of 22.1 s and a last run of 21.6 s, and `unavailable_fades_both_lines_without_drawing_unfinished_work_full` has a median of 14.5 s and a last run of 10.1 s. `every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes` (`crates/hana/tests/startup_animation/cover_frames.rs`) has a median of 23.4 s and a last run of 20.1 s. `the_bar_clears_the_widest_letter_gap_on_the_word_grid` (`crates/hana/tests/startup_animation/mod.rs`) has a median of 12.3 s and a last run of 10.0 s. `closing_the_cross_around_any_face_keeps_every_cube_face_upright` (`crates/hana/tests/control_panel/face_layout.rs`) has a median of 21.9 s and a last run of 20.0 s; Phase 57 found no valid pair for it. Phase 76 cut the landed word test by turning the cover cameras off while the word plays to its landing frame. `capture_landed_word` does that wait for seven tests and renders each frame of it.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 76 where they fit. Change only test code.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. A change to `capture_landed_word` must not slow its other users.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every pixel read, boot mode, dismiss path, incomplete line, replay frame, window size and cube face. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture must not slow the other tests that use the fixture, so time those users before a shared fixture change stays.

**Files:**
- `crates/hana/tests/startup_animation/bar_fade.rs`
- `crates/hana/tests/startup_animation/cover_frames.rs`
- `crates/hana/tests/startup_animation/mod.rs`
- `crates/hana/tests/startup_animation/camera_turn.rs`
- `crates/hana/tests/control_panel/face_layout.rs`
- `crates/hana/tests/control_panel/mod.rs`

**Workers:** none. The Codex accounts reached their usage limit, so the director implements this phase under no-worker mode. No review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed --filter unavailable_fades_both_lines_without_drawing_unfinished_work_full --filter every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes --filter the_bar_clears_the_widest_letter_gap_on_the_word_grid --filter closing_the_cross_around_any_face_keeps_every_cube_face_upright`
- Green with no assertion edits: `verify.sh test hana --filter startup_animation --filter control_panel`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 78: the demo kit effect Adds test, the rear button hover test and the overview hover feedback test

**Depends on:** Phase 77, for the tree only.

**Status:** done 2026-11-10. The director implemented this phase without workers, because the Codex accounts reached their usage limit. Stage timers showed where each test spends its time. The demo kit effect Adds test spent 9.1 s of 15.0 s in landing waits (230 updates, 4 for each Add). `assert_demo_kit_landings` now sets the virtual clock's largest step to 1 s (`KIT_LANDING_FRAME_STEP`), so each landing ends in 3 updates (230 to 173 for the test). This change applies to all four demo kit tests. `feedback_board` builds its source app with `no_gpu_render_plugin`, because the board renderers draw copies of that app's parts; its app build fell to about 0.17 s for each board. The pair is valid: 16 of 32 threads for each run, at loads 32.07 and 25.93. Demo kit tests: effect 15.753 s to 13.615 s, native 8.197 s to 6.255 s, surface and assembly 6.099 s to 4.017 s, info panel 5.888 s to 3.781 s. The three `feedback_board` tests: hover feedback 8.896 s to 8.668 s, member highlights 7.380 s to 7.395 s, plate mattes 6.714 s to 6.180 s; that gain is within the load noise of the pair. The rear button hover test does not change, and its time in the same pair went from 9.612 s to 6.900 s from load alone. Its time is in the shared `rear_jack_pixels` fixtures and settle loops; its Trigger and Open fixtures match, but one shared fixture would change the setup state of the second case. No test name changes. No production code changes. Lint passed, and 253 tests passed in the `placement_disk`, `rear_jack_pixels` and `board_feedback` filters. Phase 78b withdrew both changes after the showrunner held this checkpoint.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 16:43 EST gives these natedev medians and last runs. `placement_disk_demo_kit_effect_adds_stay_near_the_view_without_clearance_refusals` (`crates/hana/tests/placement_disk/demo_kit.rs`) has a median of 33.4 s and a last run of 18.4 s; Phase 36 left 12.7 s of landing completion over 57 effect Adds. `p35_button_hover_is_visible_on_normal_and_dimmed_panels` (`crates/hana/tests/rear_jack_pixels/button_hover.rs`) has a median of 12.4 s and a last run of 9.0 s; no phase changed it. `mac_overview_hover_and_selection_feedback_draw_on_the_plate_edge` (`crates/hana/tests/assembly_face/board_feedback.rs`) has a median of 14.3 s and a last run of 12.5 s; Phase 32 was its last pass. The slower tests above them in the rank had four or more passes each.
- **Change.** Measure each test by stage. Then apply the methods of Phases 61 to 77 where they fit. Change only test code.
- **Done when:** the three tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these three claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every effect Add, landing bound, refusal check, cleanup check, button kind, hover fill, viewport, colour and plate part. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture must not slow the other tests that use the fixture, so time those users before a shared fixture change stays.

**Files:**
- `crates/hana/tests/placement_disk/demo_kit.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`
- `crates/hana/tests/rear_jack_pixels/button_hover.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`

**Workers:** none. The Codex accounts reached their usage limit, so the director implements this phase under no-worker mode. No review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, side by side, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter placement_disk_demo_kit_effect_adds_stay_near_the_view_without_clearance_refusals --filter p35_button_hover_is_visible_on_normal_and_dimmed_panels --filter mac_overview_hover_and_selection_feedback_draw_on_the_plate_edge`
- Green with no assertion edits: `verify.sh test hana --filter placement_disk --filter rear_jack_pixels --filter board_feedback`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 78b: the Phase 78 recheck

**Depends on:** Phase 78.

**Status:** done 2026-11-10. Both Phase 78 changes are withdrawn, and `demo_kit.rs` and `board_feedback.rs` have their Phase 77 bytes again. The showrunner held the Phase 78 checkpoint: its new run had the lower load (25.93 against 32.07), and the unchanged rear button hover test fell 28% from load alone. The rule for a valid pair is now the same thread grant and a new-run load equal to or higher than the old-run load. In the valid pair of the demo kit tests (16 of 32 threads, loads 17.42 old and 32.38 new), the change showed no measurable gain: effect 11.722 s to 11.493 s, native 5.258 s to 5.241 s, surface and assembly 3.465 s to 3.561 s, info panel 3.182 s to 3.381 s, and the unchanged control 7.237 s to 6.877 s. The landing update count fell from 230 to 173, but the wall time did not follow. No pair showed a gain for `feedback_board` with no GPU: the plate mattes test was slower in two of three comparisons (for example 6.479 s to 10.852 s). No production code changes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The showrunner held the Phase 78 checkpoint `a5fe655735`, because its timing pair did not prove a gain.
- **Change.** Time a pair with an equal or higher new-run load. Keep each change only where that pair shows a lower wall time.
- **Done when:** each Phase 78 change shows a lower wall time in a valid pair, or it has its old bytes again.

#### Work Order

**Goal:** the tree keeps only the Phase 78 changes that a valid pair shows to be faster.

**Spec:** a pair is valid only when both runs have the same thread grant and the new-run load is equal to or higher than the old-run load. Change only test code.

**Files:**
- `crates/hana/tests/placement_disk/demo_kit.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`

**Workers:** none. The director makes this recheck.

**Acceptance gate:**
- `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter placement_disk_demo_kit --filter p35_button_hover_is_visible_on_normal_and_dimmed_panels`, on the old tree and on the new tree.
- Each changed file has its Phase 77 bytes again, so the Phase 77 gates apply.

### Phase 79: the two repair three rear jack pixel tests, sixth pass, and the cell assignment test

**Depends on:** Phase 78, for the tree only.

**Status:** done 2026-11-10. A Codex worker measured the three tests by stage and tried three cuts; the director timed the valid pair. `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` now builds one app for its five tools in place of five, registers the Material and atomic effect tools once, makes one row capture, and removes each checked tool with `delete_assembly_roots` before the next tool spawns, so no tool sees another tool's entities. Its editor camera draws no layer (`RenderLayers::none()`), because each read uses the row capture's own camera. `mac_overview_cell_assignment_repeats_in_saved_identity_chain_order` sets the virtual clock's largest step to 1 s (`CELL_ASSIGNMENT_FRAME_STEP`) on each overview board, so its close waits take 18 updates in place of 72. The same editor-camera change on the Add-row test showed no gain and was withdrawn. The pair is valid: 16 of 32 threads for each run, at loads 18.96 old and 22.11 new. Label gap 18.786 s to 14.919 s; cell assignment 10.865 s to 9.354 s; Add rows 20.690 s to 20.716 s (no change kept). The worker's own two pairs had unequal thread grants and do not count. Every assertion, tool, viewport, screenshot read and cell assignment stays. No test name changes. No production code changes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 17:13 EST gives these natedev medians and last runs. `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` (`crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`) has a median of 44.1 s and a last run of 26.7 s. `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` (same file) has a median of 34.1 s and a last run of 24.4 s. These two are the slowest live tests outside the cables tests. Phase 52 left 16.5 s and 16.0 s at load 21.8, and named the costs that stay: two matching screenshots per image, the asset, pipeline and GPU waits of each target, separate captures for distinct cable states, and five label-gap app builds. `mac_overview_cell_assignment_repeats_in_saved_identity_chain_order` (`crates/hana/tests/assembly_face/board_feedback.rs`) has a median of 16.8 s and a last run of 17.2 s; Phase 67 cut its close waits and reopen settles. It builds two boards for each of two viewports with the GPU render app.
- **Change.** Measure each test by stage, with the update count of each wait. Then apply the methods of Phases 61 to 78 where they fit: the maximum virtual step where the claim does not sample motion, a source app with no GPU where separate renderers draw, one capture setup for several reads, and fewer app builds. Change only test code.
- **Done when:** the three tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these three claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test. Keep every tool, row, viewport, screenshot comparison, stability pair, cell assignment and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`).

**Files:**
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/modulation_affordance_pixels.rs`
- `crates/hana/tests/rear_jack_pixels/ready_pixel_capture.rs`
- `crates/hana/tests/assembly_face/board_feedback.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter repair_three --filter mac_overview_cell_assignment_repeats_in_saved_identity_chain_order`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels --filter board_feedback`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 80: the drawn small glyph cases, second pass, and the two registered tool body tests, sixth pass

**Depends on:** Phase 79, for the tree only.

**Status:** done 2026-11-10. A Codex worker measured the three tests by stage and tried two cuts. `drawn_small_glyph_cases_share_a_renderer` keeps its change: after the first glyph size, the settled size sweep runs its five settle updates in the main world only (`SETTLED_SIZE_UPDATES`), and the renderer draws only the captured frame. This removes 840 render extractions. The test keeps all 850 settle updates, 523 screenshots, 13 cases and every assertion. The stage timers show the sweep settles cut from 4.541 s to 1.551 s. No valid pair was possible: in six pairs (two by the worker and four by the director), the thread grant changed between runs (8, 10, 16 or 32 threads) or the new-run load was lower. Old runs: 16.361, 18.767, 13.748, 40.018, 18.668 and 33.720 s (median 18.7 s). New runs: 27.972, 10.159, 12.491, 18.598, 12.836 and 24.419 s (median 15.7 s). The showrunner kept the change on the counted work removed and the stage-timer cut (ruling 2026-11-10: a change that removes counted work and shows a stage-timer cut may stand without a valid pair). The body tests do not change: a one-second virtual step for the body settles was slower in a valid pair (16 of 32 threads each, loads 31.77 old and 36.82 new): creation 23.784 s to 27.902 s, depth and edge contrast 20.843 s to 26.250 s. Their 84 production creation settles take 14.9 to 16.3 s and stay. No test name changes. No production code changes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 19:25 EST gives these natedev last runs and medians. `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`) has a last run of 28.7 s and a median of 28.7 s. `every_registered_tool_body_has_depth_and_edge_contrast` (`crates/hana/tests/rounded_box/body_pixels.rs`) has a last run of 27.6 s and a median of 25.7 s. `drawn_small_glyph_cases_share_a_renderer` (`crates/hana_diegetic/tests/small_glyph_pixels.rs`) has a last run of 25.3 s and a median of 29.2 s. Outside the repair three tests of Phase 79, these are the slowest live tests. Phase 56 left the small glyph costs that stay: the settled size sweep (850 updates across 170 sizes) and the motion case (196 screenshots and its clock). Phase 69 left production creation and reconciliation as the largest body-test cost.
- **Change.** Measure each test by stage, with the update count of each wait. Then apply the methods of Phases 61 to 79 where they fit: the maximum virtual step where the claim does not sample motion, one frame group for independent cases, one capture setup for several reads, and fewer app builds. Change only test code.
- **Done when:** the three tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these three claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every tool kind, case, glyph size, phase, tilt, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay. A change to a shared fixture needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`) and `crates/hana_diegetic/tests/drawn_support/`.

**Files:**
- `crates/hana_diegetic/tests/small_glyph_pixels.rs`
- `crates/hana_diegetic/tests/drawn_support/mod.rs`
- `crates/hana_diegetic/tests/drawn_support/paired_capture.rs`
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter drawn_small_glyph_cases_share_a_renderer`
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter every_registered_tool_creation_draws_its_body --filter every_registered_tool_body_has_depth_and_edge_contrast`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic` when a `hana_diegetic` file changed, and `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests` when a `hana` file changed.
- `bash ~/.claude/scripts/direct/verify.sh lint hana_diegetic` and `bash ~/.claude/scripts/direct/verify.sh lint hana` clean, for each package that changed.

### Phase 81: the shader variants test, second pass, the rotated side fold test, the size value field test and the math glow test

**Depends on:** Phase 80, for the tree only.

**Status:** done 2026-11-10. A Codex worker measured the four tests by stage and tried four cuts; two stay under the showrunner ruling of 2026-11-10 (counted work removed and a stage-timer cut). `a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle` removes its render sub-app before it opens the panel, not after the fold loop, because its checks read main-world poses and pointer picks. This removes 222 render extractions, and fold setup falls from 2.786 s to 0.849 s by stage timer. `math_and_native_control_bodies_draw_glow_only_while_selected` runs its publication updates before each capture in the main world only. This removes 78 render extractions, keeps all 39 screenshots, and capture time falls from 5.825 s to 2.498 s. Both timing pairs were not valid (32 of 32 threads each, but the new-run load was lower: 33.41 to 26.65 and 27.19 to 25.21). In both pairs the new run was faster: fold 7.087 s to 4.019 s and 3.988 s to 2.802 s; glow 8.098 s to 5.637 s and 4.918 s to 4.298 s. Two cuts did not stay. The size value field test ran its two slider fixtures on two threads (6.199 s to 3.214 s, 3.965 s to 2.289 s); this removes no work, adds a second GPU app at once, and has no valid pair, so its old bytes stay. The `hana_origami` `shader_variants` test takes about 1 s and validates four pairs; asynchronous compilation showed no gain (0.849 s to 0.995 s, 1.244 s to 5.041 s), so its old bytes stay. The slow `shader_variants` test of the rank is the one in `hana_effects`. App construction stays the largest cost: 9.791 s for the fold test and 16.720 s for the two slider fixtures. Every assertion stays. No test name changes. No production code changes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 21:20 EST gives these natedev last runs and medians. `shader_variants` (`crates/hana_origami/tests/shader_variants.rs`) has a last run of 22.2 s and a median of 30.2 s; Phase 61 cut its cache calls from 1,243 to 258. `a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle` (`crates/hana/tests/control_panel/fold.rs`) has a last run of 30.0 s and a median of 15.1 s; Phase 76 cut its camera wait from 120 updates to 8. `size_value_field_commits_native_units_without_track_conversion` (`crates/hana/tests/size_slider_mapping/mod.rs`) has a last run of 30.0 s and a median of 14.1 s; Phase 74 found that a shorter size slider fixture settle slowed its users. `math_and_native_control_bodies_draw_glow_only_while_selected` (`crates/hana/tests/math_selection/mod.rs`) has a last run of 29.0 s and a median of 15.4 s; the Phase 64 trial showed no gain. The bar fade test (last run 34.9 s) had a pass in Phase 77, and the startup palette log test had three passes, so this phase takes the next four.
- **Change.** Measure each test by stage, with the update count of each wait. Then apply the methods of Phases 61 to 80 where they fit: main-world-only updates where no frame is read, the maximum virtual step where the claim does not sample motion, one frame group for independent cases, one capture setup for several reads, and fewer app builds. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every shader and definition pair, descriptor source, link check, fold step, size value, tool kind, selection state, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`).

**Files:**
- `crates/hana_origami/tests/shader_variants.rs`
- `crates/hana/tests/control_panel/fold.rs`
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/math_selection/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana_origami --local "the time comparison needs one machine" --no-cache --filter shader_variants`
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter a_rotated_side_fold_keeps_a_rigid_root_and_completes_the_cycle --filter size_value_field_commits_native_units_without_track_conversion --filter math_and_native_control_bodies_draw_glow_only_while_selected`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana_origami` when a `hana_origami` file changed, and `bash ~/.claude/scripts/direct/verify.sh test hana --filter control_panel --filter size_slider_mapping --filter math_selection` when a `hana` file changed.
- `bash ~/.claude/scripts/direct/verify.sh lint hana_origami` and `bash ~/.claude/scripts/direct/verify.sh lint hana` clean, for each package that changed.

### Phase 82: the two bar fade tests and the shipped replay cover test, second pass, and the effects shader variants test

**Depends on:** Phase 81, for the tree only.

**Status:** done 2026-11-10. A Codex worker measured the four tests by stage. Alone, the three startup tests take 4.8 s to 10.3 s and the effects shader test takes 1.2 s; most of their rank time comes from load. Both changes stay. `advance_without_cover_rendering` in `startup_animation/mod.rs` now also turns off each scene camera while the word plays to its landing frame, and then puts back the state of each camera. All updates, render extractions, captures and assertions stay. This removes 360, 180 and 182 scene-camera frames from the full lines, unavailable lines and shipped replay tests, and their playback stages fall from 1.378 s to 0.720 s, from 0.938 s to 0.364 s and from 0.963 s to 0.340 s. A trial that also stopped asset extraction made five pixel tests capture black frames, so it was withdrawn. Neither startup pair was valid (thread grants 16 and 10, then 16 and 32), so this change stays under the showrunner ruling of 2026-11-10: it removes counted renders and shows a stage-timer cut, and no valid pair was possible. In pair 1 the new run was faster for all three tests (13.532 s to 9.852 s, 7.363 s to 5.494 s, 9.944 s to 7.634 s). In pair 2 the new run had 32 threads and all 132 startup tests at once, and was slower (13.840 s to 21.351 s, 7.874 s to 17.844 s, 10.393 s to 20.069 s). All 132 startup tests, the users of the shared helper, passed on both trees. The effects `shader_variants` fixture now uses asynchronous GPU compilation; it validates the same two exact shader and definition pairs. App construction falls from 0.692 s to 0.312 s. The valid pair (32 of 32 threads, loads 24.78 and 29.50) gives 2.059 s to 1.065 s; the other pair had a lower new-run load (1.480 s to 1.537 s). App construction stays the largest startup cost: 3.58 s for the four full lines apps, 3.76 s for the two unavailable lines apps and 1.56 s for the two replay apps. Every assertion stays. No test name changes. No production code changes. 132 startup tests and 90 `hana_effects` tests passed, and both lints passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 22:51 EST gives these natedev last runs and medians. In `crates/hana/tests/startup_animation/bar_fade.rs`, `both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed` has a last run of 41.9 s and a median of 20.5 s, and `unavailable_fades_both_lines_without_drawing_unfinished_work_full` has a last run of 26.7 s and a median of 13.3 s. `every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes` (`crates/hana/tests/startup_animation/cover_frames.rs`) has a last run of 32.0 s and a median of 20.7 s. Phase 77 cut these three alone to 5.601 s, 3.813 s and 5.245 s, so most of the rank time comes from load. `shader_variants` (`crates/hana_effects/tests/shader_variants.rs`) has a last run of 20.5 s and a median of 29.0 s. Its fixture compiles every pipeline on the GPU at once (`synchronous_pipeline_compilation: true`) and validates each pipeline descriptor apart; Phase 61 cut the same shape in `hana_origami` with asynchronous compilation and one validation for each exact shader and definition pair.
- **Change.** Measure each test by stage, with the update count of each wait and the render count of each capture. Then apply the methods of Phases 61 to 81 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every pixel read, boot mode, dismiss path, incomplete line, replay frame, window size, pause frame, shader source, descriptor, link check and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `startup_animation/mod.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`).

**Files:**
- `crates/hana/tests/startup_animation/bar_fade.rs`
- `crates/hana/tests/startup_animation/cover_frames.rs`
- `crates/hana/tests/startup_animation/mod.rs`
- `crates/hana_effects/tests/shader_variants.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed --filter unavailable_fades_both_lines_without_drawing_unfinished_work_full --filter every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_effects --local "the time comparison needs one machine" --no-cache --filter shader_variants`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter startup_animation` when a `hana` file changed, and `bash ~/.claude/scripts/direct/verify.sh test hana_effects` when a `hana_effects` file changed.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` and `bash ~/.claude/scripts/direct/verify.sh lint hana_effects` clean, for each package that changed.

### Phase 83: the stepped warmup parity test, the mimesis shader variants test, the startup palette log test and the two focused overview tests

**Depends on:** Phase 82, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the five tests by stage. Alone, the stepped warmup takes 7.7 s, the startup palette 23.9 s, the two focused overviews 12.5 s and 9.7 s, and the mimesis shader test 1.5 s. Three changes stay. The stepped warmup parity test sets `CONTROLLED_UNITS_PER_FRAME` to 128 in place of 64. The stepped creation still spans more than one update, the reference creation still uses one update, and the two fixture runs use 30 updates and extractions in place of 32. The startup palette test removes the render sub-app after `finish_palette_warmup`. All later checks read the main world, and the test keeps all 452 updates and all 79 palette creations; render extractions fall from 452 to 6. The worker's two Hana pairs had lower new-run loads. The director's first pair also had a lower new-run load (loads 35.25 and 16.17; warmup 6.377 s to 6.400 s, palette 18.512 s to 16.056 s). The director's valid pair (32 of 32 threads, loads 12.96 and 16.17) gives 8.043 s to 6.400 s for the warmup test and 20.429 s to 16.056 s for the palette test. The `hana_mimesis_tools` shader fixture uses asynchronous GPU compilation and validates the same 12 exact shader and definition pairs. Its valid pair (16 of 32 threads, loads 16.46 and 18.00) gives 1.023 s to 0.676 s. A trial with asynchronous compilation in the warmup test added updates, so it was withdrawn. The two focused overview tests stay unchanged: they use no renderer, and their 224 focus updates wait for five stable samples of each member, which is the claim. Remaining costs: the palette creation and retirement loop takes about 15.7 s for 395 updates, and the overview focus waits take 8.0 s to 10.2 s. Every assertion stays (403 in the four files). No test name changes. No production code changes; the 4 ms production allowance stays. 317 Hana tests and 577 `hana_mimesis_tools` tests passed, and both lints passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-10 at 23:45 EST gives these natedev last runs and medians. `stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness` (`crates/hana/tests/render_warmup/mod.rs`) has a last run of 33.2 s and a median of 17.0 s; Phase 73 cut its updates from 156 to 32. `shader_variants` (`crates/hana_mimesis_tools/tests/shader_variants.rs`) has a last run of 11.4 s and a median of 29.0 s; its fixture still compiles every pipeline at once (`synchronous_pipeline_compilation: true`), and Phase 82 cut the same shape in `hana_effects` from 2.059 s to 1.065 s with asynchronous compilation. `startup_palette_and_screen_overview_keep_log_in_plain_words` (`crates/hana/tests/unfold/mod.rs`) has a last run of 22.2 s and a median of 31.0 s; Phases 28, 60 and 68 worked on it. `mac_focused_members_frame_drawn_parts_and_readable_words_at_demo_viewport` and `mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport` (`crates/hana/tests/assembly_face/overview.rs`) have last runs of 8.9 s and 8.8 s and medians of 16.5 s and 16.8 s; in Phase 66 a larger step made them slower. Demo-unit owns `placement_disk/demo_kit.rs`, and the repair three rear jack tests had six passes, so this phase skips them.
- **Change.** Measure each test by stage, with the update count of each wait and the render count of each capture. Then apply the methods of Phases 61 to 82 where they fit. Change only test code.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every tool kind, pipeline check, readiness check, shader source, descriptor, link check, log word, panel measurement, viewport, focused member, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. `warmup_draws_a_box_with_a_selected_screen_before_reveal` keeps the production allowance. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `render_warmup/mod.rs`, `unfold/mod.rs` or `assembly_face/overview.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`).

**Files:**
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana_mimesis_tools/tests/shader_variants.rs`
- `crates/hana/tests/unfold/mod.rs`
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness --filter startup_palette_and_screen_overview_keep_log_in_plain_words --filter mac_focused_members_frame_drawn_parts_and_readable_words_at_demo_viewport --filter mac_focused_members_frame_drawn_parts_and_readable_words_at_compact_viewport`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_mimesis_tools --local "the time comparison needs one machine" --no-cache --filter shader_variants`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup --filter unfold --filter assembly_face` when a `hana` file changed, and `bash ~/.claude/scripts/direct/verify.sh test hana_mimesis_tools` when a `hana_mimesis_tools` file changed.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` and `bash ~/.claude/scripts/direct/verify.sh lint hana_mimesis_tools` clean, for each package that changed.

### Phase 84: the four cable tool size batches, the two tool kind pipeline tests, the cover lift test and the fresh scene startup test

**Depends on:** Phase 83, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the eight tests by stage and tried four cuts; the director timed the valid pair and kept two. `cover_lifts_only_once_the_first_revealed_frame_can_draw_its_words` sets the warmup frame allowance to `Duration::MAX` after its words spawn during the warmup. The real asynchronous compiles, the reveal fence and every readiness check stay; its updates fall from 146 to 20. `fresh_scene_startup_reaches_home_with_plain_log_words` removes the render sub-app after the reveal and uses `set_maximum_frame_step` for the Home wait. The Home wait keeps its completion signal and camera assertion; updates fall from 242 to 150 and extractions from 242 to 136. The valid pair (32 of 32 threads, loads 34.03 old and 34.83 new) gives 10.345 s to 9.434 s for the cover lift test and 17.308 s to 17.068 s for the fresh startup test. Two cuts did not stay. Eight independent kinds for each cable group (`INDEPENDENT_CABLE_KIND_COUNT`) cut the cable updates from 1,283 to 915, but in the valid pair batch two went from 6.485 s to 8.582 s and the four batches together from 19.60 s to 20.50 s. The editor camera off for four of the six frames of each creation made the two tool kind pipeline tests slower (12.517 s to 14.952 s and 12.577 s to 15.132 s). The worker's two pairs had lower new-run loads and do not count. Remaining costs: the fresh reveal wait still takes 136 render updates (13.7 s to 19.6 s under load), and the pipeline warmup stages take 5.2 s to 5.7 s. Every assertion stays. No test name changes. No production code changes; the 4 ms production allowance stays. 86 `render_warmup` and fresh startup tests passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-11 at 00:46 EST gives these natedev medians and last runs. The four `cable_keeps_tool_size_for_registered_kind_batch_*` tests (`crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`) have medians of 13.8 s, 13.5 s, 13.8 s and 13.8 s (batches one to four), about 55 s together; Phase 37 last worked on them. `creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline` and `creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline` (`crates/hana/tests/render_warmup/mod.rs`) have medians of 15.0 s and 14.9 s; Phase 68 last worked on them. `cover_lifts_only_once_the_first_revealed_frame_can_draw_its_words` (same file) has a median of 12.8 s and a last run of 14.1 s; Phase 41 last worked on it. `fresh_scene_startup_reaches_home_with_plain_log_words` (`crates/hana/tests/unfold/mod.rs`) has a median of 15.5 s; Phase 67 last worked on it. The repair three rear jack tests and the registered body tests had six or more passes, the startup, palette and shader tests had Phases 82 and 83, and demo-unit owns `placement_disk/demo_kit.rs`, so this phase skips them.
- **Change.** Measure each test by stage, with the update count of each wait and the render count of each capture. Then apply the methods of Phases 61 to 83 where they fit: main-world-only updates where no pixel is read, `remove_render_sub_app` after the last render need, cameras off during uncaptured updates, asynchronous pipeline compilation where the claim is not about compilation, and fewer simulated units where the claim stays. Change only test code.
- **Done when:** the eight tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these eight claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every tool kind, registered kind batch, cable, jack, size measurement, pipeline check, readiness check, cover check, log word, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. A test whose claim is about pipelines keeps the real pipeline queue. `warmup_draws_a_box_with_a_selected_screen_before_reveal` keeps the production allowance. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `render_warmup/mod.rs`, `unfold/mod.rs` or `jack_controls/cable_keeps_tool_size.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`).

**Files:**
- `crates/hana/tests/jack_controls/cable_keeps_tool_size.rs`
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/unfold/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter cable_keeps_tool_size_for_registered_kind_batch --filter creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline --filter creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline --filter cover_lifts_only_once_the_first_revealed_frame_can_draw_its_words --filter fresh_scene_startup_reaches_home_with_plain_log_words`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter jack_controls --filter render_warmup --filter unfold`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 85: the saved launch and saved warmup tests, the native installation deadline test and the two oblique placement disk tests

**Depends on:** Phase 84, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the five tests by stage and tried three cuts; the director timed the deciding pair and kept two. `a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection` uses `set_maximum_frame_step` after it sees active word playback (helper `step_saved_launch_frame`). Its wait falls from 142 to 42 updates and extractions (6.75 s to 4.57 s). `a_save_after_the_warmup_differs_only_in_the_tool_id_counter` uses asynchronous pipeline compilation in `shape_and_show_app` and removes the warmed renderer after the warmup, before the final save. Its updates rise from 14 to 16, but its warmup wait falls from 3.98 s to 2.51 s. Both helpers serve only these tests. The valid pair (32 of 32 threads, loads 37.67 old and 46.17 new) gives 11.129 s to 6.477 s for the saved launch test and 8.944 s to 4.114 s for the saved-file comparison. One cut did not stay. A faster virtual clock for the two mixed-view placement tests cut 32 updates each, but a final run at load 14.72 was slower than both old runs (loads 24.53 and 16.53): 7.804 s and 7.764 s against 7.307 s to 7.678 s. `landing_geometry.rs` keeps its old bytes. `deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render` stays unchanged: its 39 deadline cases need all 741 installation updates. The worker's two pairs and the director's first three pairs had a lower new-run load or a different thread grant and do not count. Every assertion stays (244 assertion expressions match). No test name changes. No production code changes; the 4 ms production allowance stays. The `render_warmup` and `landing_geometry` gate passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-11 at 03:31 EST gives these natedev medians and last runs. `a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection` (`crates/hana/tests/render_warmup/mod.rs`) has a median of 19.2 s and a last run of 18.0 s; Phase 66 last worked on it. `a_save_after_the_warmup_differs_only_in_the_tool_id_counter` (same file) has a median of 13.6 s and a last run of 11.5 s; Phase 68 last worked on it. `deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render` (`crates/hana/tests/render_warmup/native_creation.rs`) has a median of 13.4 s; Phase 73 last worked on it. `placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view` and `placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views` (`crates/hana/tests/placement_disk/landing_geometry.rs`) have medians of 21.5 s and 20.9 s and last runs of 9.0 s and 8.2 s; Phase 69 last worked on them. The bar fade, palette, fresh startup, cover frames and pipeline tests had Phases 82 to 84, the repair three rear jack tests and the registered body tests had six or more passes, the `hana_diegetic` shader test already compiles asynchronously, and demo-unit owns `placement_disk/demo_kit.rs`, so this phase skips them.
- **Change.** Measure each test by stage, with the update count of each wait and the render count of each capture. Then apply the methods of Phases 61 to 84 where they fit. Change only test code.
- **Done when:** the five tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these five claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every saved launch, saved file comparison, tool, text, selection, native installation, owned screen check, render wait, oblique add, view, body distance, placement check, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. `warmup_draws_a_box_with_a_selected_screen_before_reveal` keeps the production allowance. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `render_warmup/mod.rs`, `render_warmup/native_creation.rs` or `placement_disk/landing_geometry.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/render_warmup/native_creation.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection --filter a_save_after_the_warmup_differs_only_in_the_tool_id_counter --filter deadlines_between_each_native_installation_remove_the_whole_owned_screen_and_wait_for_render --filter placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view --filter placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup --filter landing_geometry`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 86: the two registered tool body tests, seventh pass, and the two repair three rear jack tests, seventh pass

**Depends on:** Phase 85, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the four tests by stage and cut render extractions; the director timed four more runs and kept the cuts under the counted-work ruling. `every_registered_tool_body_has_depth_and_edge_contrast` publishes selection and camera changes with main-world updates only (`body_pixels.rs`): 42 intermediate render extractions go, and the update count stays the same. Its body publication stage falls from 0.946 s to 0.524 s. The capture helper in `repair_three_pixels.rs` applies its capture layers with one main-world update in place of a full frame: 149 Add-row and 132 label-gap extractions go. The Add capture stage falls from 2.271 s to 1.572 s, and the label-gap capture stage falls from 1.279 s to 1.090 s. `every_registered_tool_creation_draws_its_body` stays unchanged: a trial that skipped creation and deletion rendering failed render validation, and its 194 creation-wait updates are production construction cost (11.07 s in the isolated baseline). No valid pair within a load difference of about 10 was possible. The director's runs were old 16/32 at load 29.12, old 32/32 at 20.88, old 32/32 at 12.56, new 32/32 at 40.54 and new 16/32 at 20.29. The pairs that meet the same-grant and higher-new-load rule (old 20.88 and old 12.56 against new 40.54) have load gaps of 20 and 28, and the unchanged creation test moved by up to 25% with load in them. In the closer of those two pairs, the changed tests were faster (label gap 18.953 s to 16.787 s, depth and edge 25.925 s to 24.340 s, Add rows 27.436 s to 25.728 s) and the unchanged creation test moved 26.969 s to 25.977 s. The two other users of the shared capture helper were slower in that pair (transform groups 2.861 s to 3.591 s, two columns 4.070 s to 5.827 s); their only change removes one extraction per capture. Both of the worker's pairs had a lower new-run load. Every assertion stays (135 assertion expressions match). No test name changes. No production code changes. The `registered_tool_body_tests`, `repair_three_pixels` and two-column gate passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-11 at 05:02 EST gives these natedev last runs and medians. `every_registered_tool_creation_draws_its_body` (`crates/hana/tests/rounded_box/registered_bodies.rs`) has a last run of 22.9 s and a median of 27.0 s. `every_registered_tool_body_has_depth_and_edge_contrast` (`crates/hana/tests/rounded_box/body_pixels.rs`) has a last run of 22.1 s and a median of 25.3 s. Phases 69 and 80 last worked on them. `repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size` and `repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap` (`crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`) have last runs of 20.4 s and 13.5 s and medians of 31.9 s and 25.8 s; Phase 79 last worked on them. These four are the slowest tests that this unit owns. The startup palette test had Phase 83, and demo-unit owns `placement_disk/demo_kit.rs`, so this phase skips them.
- **Change.** Measure each test by stage, with the update count of each wait and the render count of each capture. Then apply the methods of Phases 61 to 85 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every registered tool kind, body, depth check, edge contrast check, Add row, effect, visible fill check, body size check, jack, header, label gap check, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `rounded_box/mod.rs` or `rear_jack_pixels/repair_three_pixels.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana/tests/rounded_box/registered_bodies.rs`
- `crates/hana/tests/rounded_box/body_pixels.rs`
- `crates/hana/tests/rounded_box/mod.rs`
- `crates/hana/tests/rear_jack_pixels/repair_three_pixels.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter every_registered_tool_creation_draws_its_body --filter every_registered_tool_body_has_depth_and_edge_contrast --filter repair_three_every_effect_add_row_keeps_phase_seven_visible_fill_and_one_body_size --filter repair_three_on_off_and_lfo_body_jacks_draw_the_headers_label_gap`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter registered_tool_body_tests --filter repair_three_pixels --filter two_column_panels_draw_the_same_jack_to_label_gap_in_each_column`. The filters match the module path, so `rounded_box` does not select the registered body tests.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 87: the two bar fade tests and the shipped replay cover test, third pass, and the landed camera turn test, second pass

**Depends on:** Phase 86, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the four tests by stage and cut renders that no capture reads. `bar_fade.rs` advances time without render extractions where no capture follows: 22 extractions go from the full lines test (time advance stage 0.152 s to 0.042 s) and 8 from the unavailable lines test (0.075 s to 0.016 s). `camera_turn.rs` turns off both cameras during the 94 uncaptured front-on reference updates (0.431 s to 0.259 s). `cover_frames.rs` turns off the cameras during the 20 launch-cleanup updates before replay (0.221 s to 0.043 s). Update counts stay the same in these stages. The valid pair (32 of 32 threads, loads 24.67 old and 50.14 new) gives 9.282 s to 5.511 s for the full lines test, 5.880 s to 3.701 s for the unavailable lines test, 9.522 s to 5.638 s for the shipped replay test and 5.791 s to 3.274 s for the landed camera turn test. Two other users of the changed helper also got faster (3.293 s to 2.086 s and 3.468 s to 2.090 s). Every capture, independent app state and assertion stays (667 assertion expressions match). No test name changes. No production code changes; app construction stays a large cost (1.45 s to 4.34 s for each test alone). The 132-test `startup_animation` gate passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-11 at 05:54 EST gives these natedev last runs and medians. In `crates/hana/tests/startup_animation/bar_fade.rs`, `both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed` has a last run of 47.9 s and a median of 20.4 s, and `unavailable_fades_both_lines_without_drawing_unfinished_work_full` has a last run of 34.3 s and a median of 12.2 s. `every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes` (`crates/hana/tests/startup_animation/cover_frames.rs`) has a last run of 37.1 s and a median of 19.3 s. `the_landed_word_and_bar_match_a_front_on_only_landing` (`crates/hana/tests/startup_animation/camera_turn.rs`) has a last run of 33.6 s and a median of 12.4 s. These are the slowest tests after the four that Phase 86 just changed. Phases 77 and 82 worked on the first three, and Phase 76 on the fourth. Phase 82 found app construction to be the largest startup cost: 3.58 s for the four full lines apps, 3.76 s for the two unavailable lines apps and 1.56 s for the two replay apps. The landed camera turn test builds two cover render apps. The startup palette test had Phase 83, and demo-unit owns `placement_disk/demo_kit.rs`, so this phase skips them.
- **Change.** Measure each test by stage, with the update count of each wait, the render count of each capture and the time of each app build. Then cut the app builds and renders where a test can keep its claim with less, and apply the methods of Phases 61 to 86 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every pixel read, boot mode, dismiss path, incomplete line, replay frame, window size, pause frame, camera turn, front-on landing, word mask, bar bound and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. A test that compares two app states keeps two independent states; one app may serve both only when the second state starts from a reset that the test proves. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `startup_animation/mod.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana/tests/startup_animation/bar_fade.rs`
- `crates/hana/tests/startup_animation/cover_frames.rs`
- `crates/hana/tests/startup_animation/camera_turn.rs`
- `crates/hana/tests/startup_animation/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter both_full_lines_and_labels_draw_through_holding_elapsed_and_dismissed --filter unavailable_fades_both_lines_without_drawing_unfinished_work_full --filter every_shipped_replay_frame_stays_covered_and_pause_frames_keep_the_whole_word_at_both_sizes --filter the_landed_word_and_bar_match_a_front_on_only_landing`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter startup_animation`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 88: the three size slider mapping tests and the math glow test, second pass

**Depends on:** Phase 87, for the tree only.

**Status:** done 2026-11-11. A Codex worker measured the four tests by stage. `math_selection/mod.rs` publishes the first body-view camera update of `view_body` in the main world; the final publication update still renders. This removes 13 render extractions from the math glow test (13 control bodies) and keeps all 26 updates and 39 screenshots; the view stage fell from 1.786 s to 1.387 s. It stands under the counted-work ruling of 2026-11-10: neither timing pair was valid (pair 1: 16 and 10 of 32 threads; pair 2: 32 and 16 of 32 threads, loads 52.30 and 47.02). In pair 2 the glow test went from 7.623 s to 5.369 s, and the unchanged slider tests also got faster, so that gain is mostly load. The other helper user (the panel picking test) has no renderer and keeps zero extractions. A trial that rendered only 15 of the 30 slider fixture settle updates passed once, then failed with GPU `OutOfMemory` in six slider tests in a later run; it was withdrawn, and the three slider files keep their original bytes. A trial that used main-world updates for selection cleanup drew glow on an unselected body; the old assertion caught it, and cleanup renders again. App construction stays the largest slider cost (2.43 s for the two value field builds alone). Every assertion stays (31 expressions match). No production code changes. The 10-test gate passed, and lint passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-11 at 08:43 EST gives these natedev last runs and medians. In `crates/hana/tests/size_slider_mapping/mod.rs`, `size_value_field_commits_native_units_without_track_conversion` has a last run of 15.3 s and a median of 12.5 s, `default_and_saved_size_thumbs_start_at_their_log_positions` has 13.8 s and 13.2 s, and `size_thumb_double_click_restores_the_exact_authored_default` has 11.7 s and 12.3 s. `math_and_native_control_bodies_draw_glow_only_while_selected` (`crates/hana/tests/math_selection/mod.rs`) has 14.9 s and 14.9 s. Phase 81 last worked on the size value field test and the math glow test. It found that the two slider fixtures cost 16.7 s of app construction, and its two-thread trial for the size value field test did not stay. The faster tests of the rank had Phases 83 to 87 or belong to demo-unit, so this phase takes these four.
- **Change.** Measure each test by stage, with the time of each app build, the update count of each wait and the render count of each capture. Then cut app builds, renders and updates where a test can keep its claim with less, and apply the methods of Phases 61 to 87 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every slider, native unit, log position, saved value, default value, double click, value field commit, thumb position, math body, native control body, glow check, selection state, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `size_slider_mapping/fixture.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/size_slider_mapping/fixture.rs`
- `crates/hana/tests/size_slider_mapping/value_field.rs`
- `crates/hana/tests/math_selection/mod.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter size_value_field_commits_native_units_without_track_conversion --filter default_and_saved_size_thumbs_start_at_their_log_positions --filter size_thumb_double_click_restores_the_exact_authored_default --filter math_and_native_control_bodies_draw_glow_only_while_selected`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter size_slider_mapping --filter math_selection_tests`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 89: a nextest group for the render tests that use the most GPU memory

**Depends on:** Phase 88, for the tree only.

**Status:** done 2026-11-11. A Codex worker sampled the GPU memory of each test process during a full hana run (5105 tests, 1209.7 s, 32 threads, load 31.63; sample interval 0.19 s median). It added the `gpu` test group with `max-threads = 1` to `.config/nextest.toml`, with one default and one ci override that select the 16 tests over 1.5 GB by their exact names. No test and no production code changed. The gate `--filter rear_jack_pixels --filter size_slider_mapping` passed (118 tests, 206.2 s, on the Mac), and lint passed. Phase 90 finds which change made these tests large and cuts it.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The showrunner reported GPU `OutOfMemory` failures in merge-gate gates on 2026-11-11. At 05:34 EST (Phase 85 gate, load about 60), `size_thumb_double_click_restores_the_exact_authored_default`, `info_panel_rear_jacks_do_not_draw_on_the_home_floor` and `default_and_saved_size_thumbs_start_at_their_log_positions` (SIGSEGV) failed. At 09:17 EST (Phase 87 gate), `trigger_button_pixels::button_hover::p35_button_hover_is_visible_on_normal_and_dimmed_panels` and `trigger_button_pixels::clock_button_pixel_cases` failed with a Bevy `OutOfMemory` `RenderError`. A sample of the GPU memory of each test process during a full hana run on the current tree (2026-11-11, 32 threads, a merge-gate gate at the same time) gave a GPU peak of 15768 of 16303 MiB. The median test used 279 MiB, but 16 tests used 1.5 GB to 8 GB each: `clock_button_pixel_cases` 7971 MiB, `material_card_pixel_cases` 5153 MiB, `default_and_saved_size_thumbs_start_at_their_log_positions` 2629 MiB, and 13 more rear jack pixel tests from 1559 to 2585 MiB. Two of these at once nearly fill the GPU.
- **Change.** Add a `gpu` test group with `max-threads = 1` to `.config/nextest.toml` for these 16 tests, in both the default and the ci profile. The showrunner ordered this first part on 2026-11-11, before the cause is cut. Builds-unit gave the form: memory admission counts only system RAM (`memory_admit.py`), and the group caps GPU tests inside one nextest run only.
- **Done when:** the group holds the 16 tests to one at a time, the rear jack pixel and size slider tests pass with it, and lint passes.

#### Work Order

**Goal:** no two of the largest GPU tests run at the same time in one nextest run.

**Spec:** the seven rules of Phase 5x. Change no test and no production code. In `.config/nextest.toml`, add only the `gpu` test group and its two overrides, in the form of the `command-palette-reload` group.

**Files:**
- `.config/nextest.toml`

**Workers:** impl; no review for a test configuration change.

**Acceptance gate:**
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels --filter size_slider_mapping`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 90: GPU memory for each render test, the cause

**Depends on:** Phase 89, for the tree only.

**Status:** done. The rear jack capture helper now removes each capture camera and its image target fully after the inactive frame. Peak GPU memory fell from 7971 to 1059 MiB (clock buttons), from 5153 to 545 MiB (material card), and to about 535 MiB for most other capture tests. The gpu group now holds two tests: the saved slider thumbs test (3145 MiB, four apps at once, kept as is) and the geometry outputs test (1817 MiB). Full suite: board peak 14581 MiB (was 15768), no GPU memory failure, 1250.1 s at 32 threads, load 37.74. The timing pair is invalid (10 vs 32 threads); the change stands on the GPU memory goal and the counted-work ruling, because retired cameras no longer render. Six grid far_pixels tests fail on landed init/catalyst 0e33e74c0b (demo 37h); demo owns their fix. Incursion 01a1cc5a-965d-7450-bb42-f6ddbb13c5c3 on rear_jack_pixels/mod.rs was resolved.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The showrunner reported GPU `OutOfMemory` failures in merge-gate gates on 2026-11-11. At 05:34 EST (Phase 85 gate, load about 60), `size_thumb_double_click_restores_the_exact_authored_default`, `info_panel_rear_jacks_do_not_draw_on_the_home_floor` and `default_and_saved_size_thumbs_start_at_their_log_positions` (SIGSEGV) failed. At 09:17 EST (Phase 87 gate), `trigger_button_pixels::button_hover::p35_button_hover_is_visible_on_normal_and_dimmed_panels` and `trigger_button_pixels::clock_button_pixel_cases` failed with a Bevy `OutOfMemory` `RenderError`. The showrunner names the test changes of this plan as the likely cause: asynchronous pipeline compile (Phases 61, 82, 83 and 85), the warmup allowance at `Duration::MAX` (Phase 84) and more GPU work at once. The tests that failed can be victims of other tests that run at the same time. The GPU on natedev is an RTX 5070 Ti with 16303 MiB.
- **Change.** First measure: sample the GPU memory of each test process while nextest runs the render tests, and map each process to its test. The current tree is measured (Phase 89 cause); measure the Phase 80 tree (`ca801be38c`) once no gate uses the GPU. Then measure each method of this plan that the data points at, with the method on and off in the same test. Send the peak per test, before and after, to the director as soon as it exists; the showrunner and builds-unit need it for a cap on GPU tests at once. Then cut the GPU memory where a change of this plan raised it, in the tests that the data names. Then widen or narrow the `gpu` test group of Phase 89 from the new numbers. Change only test code and that group.
- **Done when:** a table gives the peak GPU memory of each render test on both trees; each rise that a change of this plan caused is gone or has its numbers and a reason; the `gpu` test group holds exactly the tests that still need it; the tests that the data names pass with every assertion kept; and no changed test gets slower in a valid timing pair.

#### Work Order

**Goal:** no test change of this plan makes a render test use more GPU memory than it needs.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code. In `.config/nextest.toml`, change only the `gpu` test group and its two overrides. Report any production cost with its numbers. A change to a shared helper in `test_support` needs a timed check of all its users. The director adds the test files that the data names to this phase before the worker edits them.

**Files:**
- `.config/nextest.toml`
- `crates/hana/tests/test_support/mod.rs`
- `crates/hana/tests/rear_jack_pixels/mod.rs`
- `crates/hana/tests/size_slider_mapping/mod.rs`
- `crates/hana/tests/test_support/render_sub_app.rs`

**Workers:** impl for the measurement and the tests; no review while only test code changes.

**Acceptance gate:**
- GPU memory table: the peak MiB of each render test process on the current tree and on `ca801be38c`, with the sample interval and the thread grant of each run.
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run, for each test that the data names:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter <each named test>`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter <each changed module>`.
- The full hana suite passes once with the `gpu` group: `bash ~/.claude/scripts/direct/verify.sh test hana`, with its wall time against the last full run.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 91: the three overview board feedback tests and the startup palette log test, fifth pass

**Depends on:** Phase 90, for the tree only.

**Status:** done. The four tests do less counted work: the startup palette test runs 277 updates (was 452), the cell assignment test 158 (was 202), the plate routes test 118 (was 356), and the outline boundaries test no longer renders (was 126 renders). Each stage timer fell. Both timing pairs are invalid because their thread grants differ (10 vs 16 and 32 vs 8 threads), so the changes stand on the counted-work ruling. In pair 2 (new run at higher load, 67.79 vs 51.49) all four are faster: 31.3 to 25.1 s, 13.3 to 11.1 s, 9.0 to 8.2 s, and 11.7 to 9.5 s. The assembly_face and unfold gate passed 233 tests; lint passed, and its one cargo fmt change wrapped one expression with no token change. All 183 assertion expressions match the earlier bytes.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-12 at 01:20 EST comes from the Phase 90 full suite at a load of about 38. It gives these natedev last runs and medians. `startup_palette_and_screen_overview_keep_log_in_plain_words` (`crates/hana/tests/unfold/mod.rs`) has a last run of 68.1 s and a median of 28.4 s; Phases 28, 60, 68 and 83 worked on it, and Phase 83 left the palette creation and retirement loop (about 15.7 s for 395 updates). In `crates/hana/tests/assembly_face/board_feedback.rs`, `mac_overview_cell_assignment_repeats_in_saved_identity_chain_order` has 23.4 s and 20.3 s, `mac_overview_routes_around_plates_and_restores_native_cube_boxes` has 20.7 s and 18.5 s, and `mac_overview_focus_and_close_restore_native_outline_boundaries` has 17.3 s and 14.7 s. Phases 32, 67 and 79 worked on the cell assignment test, and Phase 32 on the focus and close test; no phase has worked on the plates test. The two registered tool body tests and the two repair three rear jack tests had seven passes each, and Phase 86 found their remaining cost is production construction. The bar fade and replay cover tests had five passes. Demo-unit owns `placement_disk/demo_kit.rs`. Phase 58 cut `linked_order_is_identical_across_processes` to 0.35 s; its median holds older runs. So this phase takes these four.
- **Change.** Measure each test by stage, with the time of each app build, the update count of each wait and the render count of each capture. Then cut app builds, renders and updates where a test can keep its claim with less, and apply the methods of Phases 61 to 90 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every palette creation, palette retirement, log word, screen overview, overview board, cell assignment, saved identity chain, plate route, native cube box, focus, close, outline boundary, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared fixture in `assembly_face/mod.rs`, `assembly_face/board_feedback.rs` or `unfold/mod.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana/tests/assembly_face/board_feedback.rs`
- `crates/hana/tests/unfold/mod.rs`
- `crates/hana/tests/assembly_face/mod.rs`
- `crates/hana/tests/assembly_face/stage_readability.rs`
- `crates/hana/tests/assembly_face/overview.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter startup_palette_and_screen_overview_keep_log_in_plain_words --filter mac_overview_cell_assignment_repeats_in_saved_identity_chain_order --filter mac_overview_routes_around_plates_and_restores_native_cube_boxes --filter mac_overview_focus_and_close_restore_native_outline_boundaries`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face --filter unfold`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 92: the drawn small glyph cases, the stepped warmup parity test and the two slow landing geometry tests

**Depends on:** Phase 91, for the tree only.

**Status:** done. One change stays. `drawn_small_glyph_cases_share_a_renderer` turns its image cameras off during the 120 settle updates of the three reused-panel cases and turns them on for each capture. All 13 cases, 523 captures and every assertion stay. Those settle stages fell from 8.59 s to 2.75 s by stage timer. The timing pair is invalid (16 vs 10 of 32 threads), so the change stands on the counted-work ruling; the new tree took 19.5 s against 41.1 s at a higher load (48.65 vs 26.03). The stepped warmup trial broke the stepped claim, and the landing geometry trial removed no updates, so `render_warmup/mod.rs` and `landing_geometry.rs` keep their bytes. The director ran the gate and lint, because the user stopped Codex work on 2026-11-13.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The rank of 2026-11-13 at 02:40 EST gives these natedev last runs and medians. `drawn_small_glyph_cases_share_a_renderer` (`crates/hana_diegetic/tests/small_glyph_pixels.rs`) has a last run of 32.2 s and a median of 22.2 s; Phases 56 and 80 worked on it. `stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness` (`crates/hana/tests/render_warmup/mod.rs`) has 28.7 s and 15.7 s; Phases 31, 73 and 83 worked on it. In `crates/hana/tests/placement_disk/landing_geometry.rs`, `placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views` has 26.2 s and 17.6 s, and `placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view` has 17.9 s and 18.5 s; Phases 5n, 30, 69 and 85 worked on them, and they share the mixed run `mixed_rows_after_direct_orbit_change`. The three grid crossing tests and the coiled replay test at the top of the rank are no longer in the tree. Demo-unit owns `placement_disk/demo_kit.rs`. The bar fade and replay cover tests had five passes, and the registered body and repair three tests seven passes. Phase 91 worked on the startup palette and overview board tests, Phase 82 on `shader_variants`, and Phase 88 on the math glow test, which gained little in three passes. So this phase takes these four.
- **Change.** Measure each test by stage, with the time of each app build, the update count of each wait and the render count of each capture. Then cut app builds, renders and updates where a test can keep its claim with less, and apply the methods of Phases 61 to 91 where they fit. Change only test code.
- **Done when:** the four tests pass with every assertion kept, the stage counts show the cut, and a valid timing pair shows a lower wall time for each test that keeps a change. Under the showrunner ruling of 2026-11-10, a change that removes counted work (renders, app builds, updates) and shows a stage-timer cut may stand without a valid pair; a valid pair that shows a test slower overrides that ruling. A change to a shared fixture must not slow its other users.

#### Work Order

**Goal:** these four claims cost as little time as feasible, and they prove what they prove now.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep every glyph case, glyph size, settle sample, stepped warmup, one-update warmup, pipeline kind, readiness check, mixed Add, orbit change, rest distance, oblique view, screenshot, pixel read and assertion. A test that reads drawn pixels keeps its renderer and its pixel reads. Change no production code; report any production cost with its numbers. Wall time decides: a change that does not show a lower wall time does not stay, except under the counted-work ruling above. A change to a shared helper in `render_warmup/mod.rs`, `landing_geometry.rs` or `small_glyph_pixels.rs` needs a timed check of all its users. Use the `test_support` helpers (`maximum_virtual_frame_step`, `set_maximum_frame_step`, `step_interval_at_maximum_frame_step`, `no_gpu_render_plugin`, `remove_render_sub_app`, `set_warmup_frame_allowance`).

**Files:**
- `crates/hana_diegetic/tests/small_glyph_pixels.rs`
- `crates/hana/tests/render_warmup/mod.rs`
- `crates/hana/tests/placement_disk/landing_geometry.rs`

**Workers:** impl for the tests; no review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run:
  - `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness --filter placement_disk_shape_last_in_mixed_adds_rests_the_same_body_distance_at_both_views --filter placement_disk_five_oblique_adds_centre_the_tools_with_disk_in_view`
  - `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --local "the time comparison needs one machine" --no-cache --filter drawn_small_glyph_cases_share_a_renderer`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter render_warmup --filter placement_disk` and `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic --filter small_glyph`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` and `bash ~/.claude/scripts/direct/verify.sh lint hana_diegetic` clean.

### Phase 93: the size slider thumbs test builds its four apps in sequence

**Depends on:** Phase 92, for the tree only.

**Status:** done. `default_and_saved_size_thumbs_start_at_their_log_positions` builds the app for each of its four cases in sequence and drops it before the next, so only one GPU device exists at a time. It has no threads. Every case and assertion stays. Two one-app trials failed: jack panels lay out from the `EditorCamera` pose, so a later case drew no thumb. `fixture.rs` and `pointer.rs` keep their bytes. On the Mac all 8 `size_slider_mapping` tests passed, and the four-case test took 5.39 s. No timing pair ran; the old test took 18.9 to 28.8 s in four init CI runs, a different machine. The director did the work, because the user stopped Codex work on 2026-11-13.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The init CI run 43497532920 (commit 74fe31b484, 2026-11-13) timed out at 600 s on `tool::jack_controls::size_slider_mapping::default_and_saved_size_thumbs_start_at_their_log_positions`. The four init CI runs before it passed it in 18.9 s to 28.8 s. In the failed run, all four fixtures logged "capture pipelines ready after 2 frames" by 20:27:24.80 UTC. The apps then ran 3 more frames and no frame after 20:27:24.84 UTC. So the test hung in a GPU wait after its captures, not in a slow fixture. The test runs four render apps on `std::thread::scope` threads, and each app has its own GPU device. Phases 63 and 73 put the cases on threads. No other test runs more than one GPU device at the same time. `test_launch` threads one schedule of a bare render `SubApp`, with no `RenderPlugin`. The threads in `deletion_retirement`, `log_panel`, `hana_video` and `hana_rigging` own no render app. The showrunner approved the fix on 2026-11-13: one app, one GPU device, no threads, and no timeout change.
- **Change.** The test builds the app of each case in sequence, and drops it before it builds the next. So only one GPU device exists at a time. `assert_saved_start` builds one case and holds its checks. Two trials that reused one app for all four cases drew no thumb in a later case: jack panels lay out from the `EditorCamera` pose (`control_panel/fold.rs`), and a restore of the operator cameras did not fix it. Change only test code.
- **Done when:** the test passes with every case and assertion kept, it has no threads, and no two apps exist at the same time. Report its wall time against the old tree on one machine. A slower test stays, because the change removes a hang.

#### Work Order

**Goal:** the size slider thumbs claim has one GPU device at a time and cannot hang on concurrent devices.

**Spec:** the seven rules of Phase 5x. Rule 5: split, merge, remove or rename no test or case. Keep both inputs (`ShapeWidth`, `ShowScale`), both saved values (1.0 and 0.173), the first track fraction check, the drawn thumb pixel scan and the saved-units check. Do not change `.config/nextest.toml`; the test stays in the `gpu` group. The other size slider tests keep their own `SliderFixture::new` calls and their bytes.

**Files:**
- `crates/hana/tests/size_slider_mapping/mod.rs`

**Workers:** none; the director writes the change, because Codex workers have no capacity since 2026-11-13. No review while only test code changes.

**Acceptance gate:**
- On the old tree and on the new tree, with the wall time and the `nextest:` line of each run: `bash ~/.claude/scripts/direct/verify.sh test hana --local "the time comparison needs one machine" --no-cache --filter default_and_saved_size_thumbs_start_at_their_log_positions`
- Green with no assertion edits: `bash ~/.claude/scripts/direct/verify.sh test hana --filter size_slider_mapping`.
- `bash ~/.claude/scripts/direct/verify.sh lint hana` clean.

### Phase 94: link-time optimization off in the dev profile, measured

**Depends on:** Phase 93, for the tree only.

**Status:** done, 2026-11-14 — measured, no change. The showrunner kept the current profile (A). Measured on natedev with `verify.sh --local`; load is the mean 1-minute load over the build and run lines.

| Measure | A (current) | B (`lto = "off"`, 27 `incremental = false` removed) | C (`lto = "off"` only) |
| --- | --- | --- | --- |
| `hana_diegetic` edit rebuild | 67.0 s at load 11.4 | 53.9 s at load 11.2 | 2 min 4 s at load 62 (not comparable) |
| `render_warmup`, 86 tests | 24.4 s at 14.4, 28.0 s at 12.5, 41.7 s at 20.2 | 32.4 s at 17.8 | 31.1 s at 10.9, 31.4 s at 15.5 |
| incremental cache beyond the `hana` crate | none | about 5.4 GB per worktree | none |

- B's gain is the incremental build of the optimized workspace crates: the `hana_mimesis_tools` step took 35.5 s in A, 10.6 s in B and 37.0 s in C. `lto = "off"` alone gives no build gain.
- `lto = "off"` also applies to the optimized dependencies (Bevy, wgpu). It removes their local ThinLTO, so render tests run about 25–30% slower in both B and C (A 24.4 s against C 31.4 s at like load).
- The `hana` crate has no profile block, so it builds incrementally in every arm, at 6.4–6.7 GB for each profile's cache dir.
- Ruling: the slower test runs and about 80 GB for 15 worktrees outweigh 13 s for each edit rebuild.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** The 26 optimized workspace blocks build with `incremental = false` since commit 3837128a58. That avoids the Mac link defect from local ThinLTO `.llvm.<module hash>` names, and an edit in `hana_diegetic` rebuilds about 65 s slower (load-scaled). `lto = "off"` in `[profile.dev]` turns off local ThinLTO and can let those crates build incrementally again. The showrunner approved this measurement on 2026-11-13: measure first, report, and change nothing before the report.
- **Change.** None before the report. Measure on natedev, one machine, the two candidate trees: (A) the current tree, and (B) the current tree with `lto = "off"` in `[profile.dev]` and all 27 `incremental = false` lines removed (the 26 workspace blocks and `"*"`). For each tree: one prime build, one `hana_diegetic` edit rebuild (the `fluent.rs` toggle in `fix_link/edit.py`), and one run of `render_warmup` with the edit still in place, for test run time. Then send the numbers and a pick to the showrunner.
- **Done when:** the showrunner has the numbers and rules on a change.

#### Work Order

**Goal:** know the build and test-time cost of `lto = "off"` against `incremental = false`.

**Spec:** Change no committed file before the showrunner's ruling. Each measurement is its own granted cargo step. Record the load average at each step, and keep the pair rule (same thread grant, new-run load equal to or higher than old-run load).

**Files:**
- `Cargo.toml` (only after the ruling)

**Workers:** none; the director measures.

**Acceptance gate:** after a ruling to change: `bash ~/.claude/scripts/direct/verify.sh lint` clean, and a clean Mac build of `hana` links.

### Phase 96: render tests share the GPU through one group, and tests outside it get no GPU

**Depends on:** Phase 94, for the tree only.

**Status:** done. Measured on natedev, 2026-11-14:

| Run | Config | nextest wall | Result | Load at test end |
| --- | --- | --- | --- | --- |
| Before, `hana` | `software-renderer` max 4, old list | 711.9 s | 5152 passed | 19.3 |
| Discovery, workspace | wrapper, old list | 531.4 s | 240 failed, each "Unable to find a GPU" | 26.2 |
| After, `hana` | `gpu-render` max 8, full list, wrapper | 498.9 s | 5152 passed | 32.1 |
| Check, workspace | same as after | 540.2 s | 11614 passed | 40.1 |
| Check, workspace, every feature | same as after | 798.2 s | 11615 passed | 60.0 |

- The wrapper found 240 render tests outside the old list: 160 in `hana` and 80 in eight other crates. Those tests ran with no GPU limit, which explains the OutOfMemory failures.
- The full `hana` run takes 213 s less (30%) at a higher load. Every render test now has a limit, and the limit is 8 in place of 4.
- List rule: a module prefix when half or more of a module's tests render, else exact test names; integration binaries by name; `binary(shader_variants)` in every package.
- CI runs with `--all-features`. A workspace run with all 19 workspace features found no other render test outside the list.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Render tests ran natedev's 16 GiB GPU out of memory under load (5 OutOfMemory failures, 2026-11-14). The builds unit measured the GPU: 2656 MiB base use, and 533 MiB median, 791 MiB 90th percentile and 3141 MiB largest for each render test. The `software-renderer` group (max 4) covers a hand list of modules, and nothing shows a render test that the list misses. CI runs nextest 0.9.136 on Linux, against 0.9.143 on natedev.
- **Change.** In `.config/nextest.toml`:
  - Keep the group order `gpu` (max 1), then `gpu-render` (max 8). Nextest takes the first override that matches. `gpu-render` replaces `software-renderer` and keeps its list.
  - Add the `gpu-gate` run wrapper (`experimental = ["wrapper-scripts"]`) for every test on Unix. It sets `WGPU_BACKEND=none` when `NEXTEST_TEST_GROUP` is not `gpu` or `gpu-*`, so a render test outside the groups fails at once with "Unable to find a GPU".
  - Remove the `profile.ci` copy of the `gpu` override, because `profile.ci` inherits the default overrides.
  - No `large_assembly` group: no test in this branch, `init/catalyst` or `main` matches that name.
  Add each render test module that the wrapper finds to the `gpu-render` filter. In CI, `ci.yml` names `HANA_NEXTEST_VERSION` once. `scripts/ci/pin_nextest.sh` installs that version into the runner's `CARGO_HOME` when it is not there, puts `CARGO_HOME/bin` first on the later steps' PATH, and fails when `cargo nextest` still reports another version. The Linux test and rendering diagnostic jobs run it inside `nix develop .#ci`; the Mac job runs it after checkout.
- **Done when:** a full `hana` run passes with no "Unable to find a GPU" failure, and the showrunner has the full-run wall time from before and after the change.

#### Work Order

**Goal:** the GPU limit covers every render test in one nextest run, and a render test outside it fails with its own name.

**Spec:**
- `gpu-render` max-threads 8, from the builds GPU measurement: 8 tests at the 90th percentile use 6.3 GiB of the 13.6 GiB above the base use. Two largest tests and six at the 90th percentile use 10.9 GiB.
- `NEXTEST_TEST_GROUP` names the group; nextest sets it since 0.9.90. Tests with `no_gpu_render_plugin` set `backends: None`, so they do not read `WGPU_BACKEND`.
- Wrapper scripts are an experimental nextest feature (since 0.9.98). The CI pin keeps a new nextest release from changing them without a change of ours.
- GPU admission across runs and worktrees belongs to the build queue (builds accepted it, 2026-11-14), not to this file.
- Each full run is its own granted cargo step: before, discovery, after.

**Files:**
- `.config/nextest.toml`
- `.github/workflows/ci.yml`
- `scripts/ci/pin_nextest.sh` (new)
- this plan

**Workers:** none; the director writes and measures.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test hana` passes with the new config, and `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 97: the GPU group holds only tests that open a GPU

**Depends on:** Phase 96.

**Status:** done. Measured on natedev, 2026-11-15. Each run is a workspace `verify.sh test`; the grant is verify.sh's test-thread count.

| Run | List | Grant | nextest wall | Result | Load at test end |
| --- | --- | --- | --- | --- | --- |
| Probe | no GPU for any test (local edit, reverted) | 16 | 275.3 s | 882 failed, each "Unable to find a GPU" | 59.1 |
| After | Phase 97 | 16 | 404.6 s | 11614 passed | 26.0 |
| Before A | Phase 96 | 16 | 547.1 s | 11614 passed | 24.6 |
| Before B | Phase 96 | 16 | 499.7 s | 11614 passed | 20.6 |

- The probe found 977 tests in the group (902 s summed) that pass with no GPU, and no test outside the group that needs one. The new list has 207 terms; 68 tests with no GPU (84 s) stay in through module prefixes. The group holds 3419 s of summed time, 427 s at 8 at once (was 4222 s, 528 s).
- The after run against each before run has the same grant and a higher load: 26% less (142.5 s) against A, 19% less (95.1 s) against B.
- Two more Phase 97 runs got grants of 10 and 8 threads (647.0 s and 838.7 s). They pair with no run: at 8 threads the GPU group fills the whole grant.
- No run had an "Unable to find a GPU" or OutOfMemory line.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** In the Phase 96 workspace run (natedev, 540.2 s), the `gpu-render` group holds 1857 tests with 4222 s of summed test time. At 8 at once that is 528 s, so the group sets the wall time of the whole suite. The other 9757 tests sum to 1472 s, 46 s at 32 at once. The old list adds tests by module prefix, so the group also holds tests that never open a GPU: they wait for one of the 8 places for no reason.
- **Change.** Run the workspace once with the GPU taken from every test, in a local edit of `gpu-gate` that is not committed. A test in the group that passes there does not open a GPU. Remove those tests from the `gpu-render` filter: replace a module prefix with the exact names of the tests that need a GPU when fewer than half of the module's tests need one. Keep every test that needs a GPU in the group, and keep the wrapper.
- **Done when:** a workspace run passes with no "Unable to find a GPU" failure, and its wall time is less than the Phase 96 workspace run at an equal or higher load.

#### Work Order

**Goal:** the 8 GPU places go only to tests that open a GPU, so the suite's wall time falls.

**Spec:**
- The probe run edits only the `gpu-gate` command, and the edit is reverted before the commit.
- The rule for the list is the Phase 96 rule: a module prefix when half or more of a module's tests open a GPU, else exact test names.
- No test changes; no assertion changes.

**Files:**
- `.config/nextest.toml`
- this plan

**Workers:** none; the director writes and measures.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` (workspace) passes with the new list, and `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 98: module and naming patterns in the GPU group list

**Depends on:** Phase 97.

**Status:** done. Measured on natedev, 2026-11-15.

- The list has 151 terms (was 221) and 65 exact names (was 110). 13 mixed modules have a module pattern now, and each adds under 2 s of tests with no GPU. The naming rule covers 294 of the 882 GPU tests of the Phase 97 probe.
- From the Phase 97 probe and the merge run, no test that needs a GPU is outside the group. The group holds 193 tests with no GPU (97.0 s). Its summed time grows from 3338 s to 3351 s (+0.4%).
- Workspace `verify.sh test`, 31 threads: 406.9 s, 11875 passed. The 6 failures are the known gate reds of `aefd55715c`. No "Unable to find a GPU" or OutOfMemory line. The merge run before this change, with the same thread count: 414.3 s.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Every unit adds GPU tests, and the Phase 97 list names 103 tests (117 after the gate head merge) one by one. Each new name is an edit to the same lines of `.config/nextest.toml`, so the list is a merge conflict point for every unit (showrunner, 2026-11-15).
- **Change.**
  1. Use a module pattern in place of the exact names of a mixed module when the module's tests that need no GPU add under 2 s of summed time to the group.
  2. Add one naming rule: a test in a module named `pixels`, `drawn` or `<word>_pixels`, or in a test binary named `<word>_pixels`, joins the group with no list edit.
  3. Remove each term that the naming rule or a wider pattern already covers.
  4. Write the rule for a new GPU test into the comment above the filter: put it in a `drawn` or `<word>_pixels` module.
- **Done when:** the workspace passes with no "Unable to find a GPU" failure, every test that needs a GPU on the Phase 97 probe and the merge run is in the group, and the group's summed time grows by less than 2%.

#### Work Order

**Goal:** fewer exact names in the GPU group list, so new GPU tests need no list edit.

**Spec:**
- No test changes; no assertion changes. Tests in other units' files do not move.
- The exact names that stay are in modules where a pattern costs 2 s or more.

**Files:**
- `.config/nextest.toml`
- this plan

**Workers:** none; the director writes and measures.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` (workspace) passes apart from the known gate reds, and `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 99: a part that turns in place does not hold seating

**Depends on:** Phase 98.

**Status:** done. Measured on natedev, 2026-11-15.

- The new test `placement_disk_effect_add_with_a_turning_pane_seats_before_the_time_limit` fails before the change (waited 5 s) and passes after it in 1.4 s.
- `framing_run`: large_flat_fifth_add 45.4 s to 8.5 s, three_and_five_settled_adds 47.1 s to 7.5 s, five_adds_two_seconds_apart 49.3 s to 12.7 s, user_pan_after_three_adds 47.3 s to 7.9 s.
- demo_kit `effect_adds`: 105.6 s to 47.7 s (34 s before the merge, in a run with less load).
- `verify.sh test hana`, 31 threads: 440.7 s, 5314 passed.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Cause.** Phase 37i (`a23b7cb3e3`) adds a pane that turns in the centre of each effect tool (`EffectPicture`). Landing seating ends when two samples of the drawn bounds are equal (`placement_disk/appearance.rs`). The turning pane changes the bounds on each frame, so seating waits the full `APPEARANCE_OBSERVATION_LIMIT` (5 s) and logs "Landing seating observation limit used up". The seating bounds remove the turn only of `SpinningPreview` entities, and the pane is not one.
- **Cost.** After the `aefd55715c` merge, four `framing_run` tests that add a Posterize take 45–49 s (were 5–8 s), and demo_kit `effect_adds` takes 106 s (was 34 s). A probe with one Posterize Add: 496 updates and 18.0 s for that Add; each other Add takes 0.1–0.3 s. In the app, each effect tool Add waits 5 s to seat (normal 1.74 s) and logs the warning.
- **Change (showrunner ruling, 2026-11-15).** Give seating one rule, not a second special case:
  1. Add one marker, `TurnsInPlace`, for every part that turns in place. The geometry previews, the material cube squares and the `EffectPicture` pane carry it.
  2. `appearance.rs` removes the turn of every marked part from the seating bounds.
  3. `SpinningPreview` keeps only its job in `rotate_geometry_previews`, so the pane gets no second turn.
  4. The rule at `geometry.rs` names the new marker.
- **Done when:** a fail-first test shows that an effect tool Add seats before the observation limit and logs no "observation limit used up" warning, and the four `framing_run` tests and demo_kit `effect_adds` are near their old times again.

#### Work Order

**Goal:** an effect tool Add seats as quickly as other Adds.

**Spec:**
- The pane still turns at the same speed. No other tool changes.
- No assertion changes in other tests.

**Files:**
- `crates/hana/src/tool/geometry.rs`
- `crates/hana/src/tool/mod.rs`
- `crates/hana/src/tool/effect_picture.rs`
- `crates/hana/src/placement_disk/appearance.rs`
- `crates/hana/tests/placement_disk/landing_motion.rs`
- this plan

**Workers:** none; the director writes and measures (no-worker mode).

**Acceptance gate:** the new test fails before the change and passes after it; `bash ~/.claude/scripts/direct/verify.sh test hana` passes apart from known gate reds; `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 100: idle frames cost the same at any tool count

**Depends on:** Phase 99.

**Status:** done. Measured on natedev, 2026-11-16.
- The see-through test took 19.5 s in the full hana gate (was 54.2 s). The gate passed 5,327 of 5,327 tests.
- Idle frame at 1, 34, 67 and 100 tools: 4.2, 5.3, 9.6 and 13.8 ms (was 5.1, 9.0, 10.0 and 15.2 ms).
- At 100 tools, the three fixed systems cost about 1.1 ms (was 4.4 ms): `sync_rows` 0.44 ms, `sync_solved_rows` 0.35 ms, `sync_beam_case_obstacles` 0.26 ms. `route_image_batch_records` fell below the probe table.
- The "near the 1-tool frame" target is not met. The remaining growth is in other systems, for example `upload_extracted_material_table` (0.73 ms at 100 tools) and the Render schedule. A later round ranks them.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Test cost.** `every_see_through_jack_panel_title_and_section_transmit_like_its_body` (`rear_jack_pixels/see_through.rs`) is the slowest hana test: 54.2 s in the Phase 99 gate run. It creates one tool of each of the 100 registered kinds in one app and keeps every tool. Alone on natedev it took 48.3 s. The cost of one kind grows with the tools that the kinds before it left.
- **Product cause.** A probe timed each Bevy system in an idle frame (no input, no change) at 1, 34, 67 and 100 tools: 5.1, 9.0, 10.0 and 15.2 ms. Three product systems do a full pass in each idle frame, so their cost grows with the tool count. A user with 100 tools pays the same cost. At 100 tools:
  1. `row_backing::reconcile_rows` (systems `sync_rows` and `sync_solved_rows`): 2.7 ms. It reads every jack row and control row of every tool to find the changed rows. In an idle frame no row changed.
  2. `route_image_batch_records` (`hana_diegetic/src/render/image_batch.rs`): 1.0 ms. In each idle frame it visits every panel (1,849 at 100 tools), because `Changed<PanelPrecomposeCache>` is true on every panel. The writer is in `render/precompose.rs`: `cleanup_retired_precompose_images` and `activate_pending_precompose_cameras` take each cache through `&mut` in each frame, to drain lists that are almost always empty. The mutable access marks every cache changed. No system writes `Visibility` in an idle frame. In frames that change one `Visibility` (tool creation, captures), the route visits every panel too: a `Visibility` change or removal anywhere starts a full pass.
  3. `sync_beam_case_obstacles` (`tool/geometry.rs`): 0.75 ms. Its run condition `beam_case_bounds_changed` is true in each frame, because 9 geometry previews turn (`geometry.rs`, `rotate_geometry_previews`). The system then measures the drawn bounds of every tool root, with a walk of all descendants.
- **Change (showrunner ruling, 2026-11-15: product fixes first, then measure, then the test change).**
  1. `reconcile_rows` finds the changed owners from change-filtered queries, and reads no unchanged owner.
  2. The precompose systems take a cache through `&mut` only when it has work to drain. The route visits only the panels below a changed `Visibility`, not every panel.
  3. `sync_beam_case_obstacles` measures only the tool roots whose own pose or subtree changed.
  4. After the fixes are measured, the test deletes each tool after its checks, through the app's delete path (`CameraPanel::delete_with_presented_routes`). Each kind then runs in a world of the same size. The director owns this edit.
- **Done when:** a test for each fix proves that an idle frame does no full pass; the idle frame at 100 tools is near the idle frame at 1 tool; the see-through test passes with the same assertions and coverage counts and its time falls by a third or more.

#### Work Order

**Goal:** an idle frame does no work for rows, image records or tool bounds that did not change.

**Spec:**
- Fix 1, `crates/hana/src/tool/rear_patch_panel/row_backing.rs`:
  - `reconcile_rows` builds its set of changed owners from queries with change filters. It does not read each owner to ask if it changed.
  - The set has the same members as now: an owner whose `Transform` or `Children` changed; an owner that is a source (`source_changed`); and the parent of a changed source child that is not a `RearControlRowBacking`.
  - The owner filter stays the same (`RearPatchPanelJack`, `EnvironmentCableAmountRow`, or a `JackControlRow` whose parent is a `RearPatchPanel`).
  - The Prepare pass and the Solved pass keep their order and their work for each changed owner.
  - Test: a unit test in this file. After the rows settle, an idle frame visits zero owners; a change to one row visits that row only. Count visits with a `#[cfg(test)]` resource, as `ImageBatchRouteCounts` does.
- Fix 2, `crates/hana_diegetic/src/render/image_batch.rs`:
  - Source fix, `crates/hana_diegetic/src/render/precompose.rs` and `crates/hana_diegetic/src/panel/precompose.rs`: `cleanup_retired_precompose_images` and `activate_pending_precompose_cameras` read each cache first. They take mutable access only for a cache with retired images or pending camera activations. A cache with nothing to drain stays unchanged.
  - Route, `crates/hana_diegetic/src/render/image_batch.rs`: a changed or removed `Visibility` marks dirty only the panels in the subtree of that entity (the entity and its descendants), not every panel. A change on a root high in the tree still reaches every panel below it. A `VisualOverrideIndex` change keeps the full pass.
  - Test: rows in the existing test `image_batch_route_sleeps_and_visits_only_one_changed_panel`, with the two precompose systems in the test app:
    1. after the panels settle, an idle frame visits zero panels, also with a precomposed panel present;
    2. a `Visibility` change on the parent of one panel visits only the panels below that parent.
- Fix 3, `crates/hana/src/tool/geometry.rs`:
  - `sync_beam_case_obstacles` keeps its run condition. It recomputes only these roots:
    1. a root that is new, or whose `GlobalTransform`, `GeometryCubeSide` or `RouteObstacle` changed;
    2. the nearest `ToolVisualRoot` ancestor of an entity whose `Aabb`, `GlobalTransform` or `InheritedVisibility` changed.
  - A removed `Aabb` recomputes the nearest root ancestor of that entity. If the entity is gone, recompute every root (rare).
  - `measure_beam_case` and the published `ShowBeamObstacle` values do not change.
  - Test: a unit test in this file. After the tools settle, an idle frame with one turning preview measures only that preview's root; a frame with no change measures zero roots. Count measures with a `#[cfg(test)]` resource.
- All fixes:
  - The app looks and acts the same. No published value changes.
  - No existing assertion changes.
  - Name each tuning value once; write no duplicated helper.

**Files:**
- `crates/hana/src/tool/rear_patch_panel/row_backing.rs`
- `crates/hana/src/tool/geometry.rs`
- `crates/hana_diegetic/src/render/image_batch.rs`
- `crates/hana_diegetic/src/render/precompose.rs`
- `crates/hana_diegetic/src/panel/precompose.rs`
- `crates/hana/tests/rear_jack_pixels/see_through.rs`
- `docs/hana/tool-based-ui-build-speed-tests.md`

**Workers:** 2 writers.
- `impl`: fixes 1 and 3 with their tests: `crates/hana/src/tool/rear_patch_panel/row_backing.rs`, `crates/hana/src/tool/geometry.rs`.
- `test` (as a writer): fix 2 with its test: `crates/hana_diegetic/src/render/image_batch.rs`, `crates/hana_diegetic/src/render/precompose.rs`, `crates/hana_diegetic/src/panel/precompose.rs`.
- The director: `crates/hana/tests/rear_jack_pixels/see_through.rs` and the idle-frame measurement.

**Acceptance gate:** each new test fails before its fix and passes after it; `bash ~/.claude/scripts/direct/verify.sh test hana` and `bash ~/.claude/scripts/direct/verify.sh test hana_diegetic` pass apart from known gate reds; `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 101: the Power word on the Frame time jack panel is readable when its card is framed

**Depends on:** Phase 100.

**Status:** done. Measured on natedev, 2026-11-17.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** The assembly unit's design check (2026-11-16) measured the "Power" word next to the toggle on the Frame time jack panel at a cap height of 8.0 px. The floor for label text is 9 px (`MINIMUM_LABEL_CAP_HEIGHT`, `crates/hana/tests/control_panel/mod.rs`). The check used a neighbour-tool fit, not the shipped Home view.
- **Code.** `title_switch_word_slot` (`crates/hana/src/tool/rear_patch_panel/mod.rs`) sizes the word with the shared `card_label_text_size()`. The slot width is the larger of the label and "Off".
- **Showrunner ruling, 2026-11-16 (first).** Measure first, at the shipped Home view.
- **Measurement.** At the Home view the Power word is 7.42 px. A size for the switch word alone (×1.25) gives 9.275 px, but it breaks 5 rear-panel tests: `material_card_pixel_cases` asserts one label size for Power and Roughness, and four other tests read the shared size.
- **Showrunner ruling, 2026-11-16 (second; replaces the first).** Frame time is an Info card. The user's rule exempts Info card text under 9 px at Home: Home is an overview, and the user reads a card by framing it. So 7.42 px at Home is not a defect.
  1. Keep the shared `card_label_text_size` and every assertion as they are.
  2. Measure the Power word at the Frame time card's own framed view: the view the app gives when the user frames that card.
  3. 9 px or more there: the check passes with no size change. The phase report gives that number.
  4. Under 9 px there: send the number to the showrunner before any change.
- **Framed view.** The app has no frame action for an info card's rear card. `ZoomToTarget` on an info card takes the `InfoPanel` branch and frames the front face, where the rear labels are culled (`Sidedness::FrontOnly`). The rear-card branch (`rear_card_fit_target`) serves other tools only.
- **Showrunner ruling, 2026-11-17 (third).** Measure at the rear-card fit, through the app's own fit code, not a copy. The info-card gap is a product defect for trunk. When trunk fixes it, the test changes to `ZoomToTarget`.
- **Result.** At the rear-card fit, Power has a cap height of 37.209 px at 1440 × 900, facing the camera at 0.963. The size does not change.
- **Out of scope.** The cut "Rounds:" wake row goes to the startup unit (47a (c)). Do not edit `frame_time_panel/` or `tests/frame_time_info_panel/`.

#### Work Order

**Goal:** a test proves that the Power word on the Frame time jack panel has a cap height of 9 px or more at the card's own framed view.

**Spec:**
- Test, `crates/hana/tests/rear_jack_pixels/title_switch_word.rs` (new; register it in `rear_jack_pixels/mod.rs`):
  1. Build the shipped startup scene. Orbit behind the Frame time tool. Frame its rear card with `crate::camera::frame_visible_rear_card`, which calls the app's `rear_card_fit_target` and the same `rear_card_frame` move as `on_zoom_to_target`. Let the camera settle.
  2. Find the drawn text run of the "Power" word in the Frame time jack panel title row.
  3. Measure its projected cap height in screen pixels with the shared `projected_cap_height` helper (moved to `crates/hana/tests/test_support/text_readability.rs`). Use a 1440 × 900 viewport, as `READABILITY_VIEWPORT` in `tests/control_panel/mod.rs` does.
  4. Assert that the word faces the camera, and a cap height of `MINIMUM_LABEL_CAP_HEIGHT` (9 px, named once in `text_readability.rs`) or more. The failure message names the measured value.
- App behavior does not change. `camera/zoom_to_target.rs` moves the rear-card move into `rear_card_frame` and adds the test-only `frame_visible_rear_card`. Revert the earlier switch-word size in `rear_patch_panel/mod.rs`.
- No change to other assertions. No duplicated helper.

**Files:**
- `crates/hana/tests/rear_jack_pixels/title_switch_word.rs`
- `crates/hana/tests/rear_jack_pixels/mod.rs`
- `crates/hana/src/tool/rear_patch_panel/mod.rs`
- `crates/hana/tests/test_support/mod.rs`
- `crates/hana/tests/test_support/text_readability.rs`
- `crates/hana/tests/assembly_face/stage_readability.rs`
- `crates/hana/tests/assembly_face/overview.rs`
- `crates/hana/src/camera/zoom_to_target.rs`
- `crates/hana/src/camera/mod.rs`
- `crates/hana/tests/control_panel/mod.rs`
- `docs/hana/tool-based-ui-build-speed-tests.md`

**Workers:** 1 writer.
- `test` (as a writer): the test, the measurement, and the revert of the earlier size change.
- The director: the plan status.

**Acceptance gate:** the new test measures the Power word at the framed view and passes at 9 px or more with no change in app behavior; `bash ~/.claude/scripts/direct/verify.sh test hana --filter rear_jack_pixels` and `bash ~/.claude/scripts/direct/verify.sh test hana --filter assembly_face` pass; `bash ~/.claude/scripts/direct/verify.sh lint` is clean.

### Phase 103: a hung test leaves a record of where each thread waits

**Depends on:** Phase 101.

**Status:** done.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** The user (relayed by hana): hana tests hang until nextest kills them at 600 s. Steps: this watcher, then a pressure run, the fix, and a 7-day measure.
- **Facts.** Every unix test runs through the `gpu-gate` wrapper (`[scripts.wrapper.gpu-gate]` in `.config/nextest.toml`), which ends in `exec`. `kernel.yama.ptrace_scope = 1` on natedev, so only an ancestor can read `/proc/<pid>/task/*/syscall`. gdb and eu-stack are not installed. nextest has a slow period of 120 s and terminates after 5 periods.

#### Work Order

**Goal:** when a test runs past 300 s, the wrapper writes one record of where each test thread waits; pass, fail, kill and timing stay as they are.

**Spec:**
1. The wrapper starts the test as its child, not with `exec`. Nextest sends SIGTERM and SIGINT to the whole process group, so the child gets each signal once. The wrapper does not forward them; it keeps waiting. It exits with the child's exit status, or re-raises the child's signal, so nextest sees the same result as now.
2. At 300 s of wall time, if the child still runs, the wrapper writes `$HANA_HANG_DIR/<run id>-<pid>.txt` (default under the target directory). The record holds the test name, host and time; for each thread `comm`, `stat` state, `wchan` and `syscall`; the `/proc/<pid>/fd` targets; the load average and free memory.
3. The wrapper never kills the test and never changes a timeout. A normal test pays no added wall time: the wrapper blocks in a wait with a 300 s limit, with no sleep loop.
4. The wrapper is a small checked-in script, named in `[scripts.wrapper.gpu-gate]`. The WGPU_BACKEND rule and the GPU-group rule stay as they are.
5. Tests of the wrapper: a test that sleeps past a shortened record time gets a record (the record time is a setting with a 300 s default); a test that panics, one that exits non-zero, and one that receives SIGTERM report as before.

**Files:**
- `.config/nextest.toml`
- `scripts/nextest_hang_record.py`
- `scripts/nextest_hang_record_test.py`
- `scripts/_signal.pyi`
- `docs/hana/tool-based-ui-build-speed-tests.md`

**Workers:** 1 writer (`test`).

**Acceptance gate:** `scripts/nextest_hang_record_test.py` passes; basedpyright reports zero errors and warnings on both scripts; `verify.sh test hana --filter rear_jack_pixels` passes through the new wrapper with no change in pass or fail.

### Phase 104: a duplicated tool can be selected and moved

**Depends on:** none. Top priority (showrunner, 2026-11-17), ahead of Phases 102 and 103.

**Status:** done.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** The user (via the showrunner): "i created an on/of tool (haven't tried others) and when i duplicated it -it was hoverable but not seletable or movable - this needs to be addressed".
- **Lead.** Phase 100 (idle systems skip unchanged tools) is on init. A copy may not wake the systems that give a new tool its select and move state. Check that first; find the real cause wherever it is. Bevy 0.20 is also new on init.

#### Work Order

**Goal:** a copy made with Duplicate is selected by a click and moved by a drag, as its source is, for every stock tool.

**Spec:**
1. A fail-first headless test: create On/Off, duplicate it through `duplicate_selected` (`selection/operations.rs`), then click the copy (it becomes the only selected tool) and drag it (its transform changes).
2. The same test runs over every stock tool.
3. Fix at the cause. No raised frame count or timeout; the test waits on the real event.

**Files:** `crates/hana/src/selection/operations.rs`.

**Workers:** 1 writer (`test`).

**Acceptance gate:** the new test fails before the fix and passes after it; `verify.sh test hana --filter selection` passes; `verify.sh lint hana` is clean. Change-Review: create On/Off, duplicate it, click the copy and drag it.

### Phase 105: the hang record wrapper costs no more than the old sh wrapper

**Depends on:** Phase 103. Runs beside Phase 102 (no shared files); lands before Phase 102 ends (showrunner, 2026-11-18).

**Status:** done.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** The showrunner: the wrapper runs for `all()` tests, so about 7 ms more per test is about 84 s of CPU per full suite. Bring it back to the old sh cost (2.2 ms) or below, with the same hang record.
- **Facts.** Phase 103 measured on natedev, 60 runs: sh 2.204 ms, `python3 -I -S -c pass` 7.331 ms, the wrapper 9.429 ms. Python start alone is over the target, so the start path cannot be Python. `kernel.yama.ptrace_scope = 1`: `/proc/<pid>/task/*/syscall` is readable only from an ancestor of the test; `stat`, `wchan`, `comm` and `fd` are readable from any process of the same user. The wrapper runs on Linux, the Mac and CI.

#### Work Order

**Goal:** the per-test start cost of the gpu-gate wrapper is 2.2 ms or less on natedev, and a test past 300 s still gets the Phase 103 record.

**Spec:**
1. Measure each candidate before you choose one. Candidates: a small compiled wrapper that starts the test as its child and waits with a 300 s limit; a sh wrapper that starts the record step only when the test passes 300 s (show that the record keeps `syscall` from an ancestor). Report the times in a table, as Phase 103 did.
2. The chosen wrapper keeps every Phase 103 rule: the WGPU_BACKEND rule and the GPU-group rule; no signal forwarding (nextest signals the whole group); the same exit status or re-raised signal; never kills the test; no timeout change; no sleep loop.
3. The record holds the same fields as now. Python may write the record after 300 s; the start path must not run Python.
4. A compiled wrapper must exist before nextest starts a test, locally and on CI, on Linux and the Mac, with no manual step. Name how it is built and how a stale build is prevented.
5. `scripts/nextest_hang_record_test.py` (or its replacement) covers: a record on a slow test with a shortened record time, a panic, a non-zero exit, and SIGTERM to the group.

**Files:**
- `.config/nextest.toml`
- `scripts/nextest_hang_record.py`
- `scripts/nextest_hang_record_test.py`
- `scripts/_signal.pyi` (removed)
- `scripts/nextest_hang_wrapper.c`
- `scripts/build-nextest-hang-wrapper.sh`

**Workers:** 1 writer (`test`).

**Acceptance gate:** the wrapper start cost is 2.2 ms or less (natedev, 60 runs, load stated); the wrapper tests pass; basedpyright reports zero errors and warnings; `verify.sh test hana --filter rear_jack_pixels` passes through the new wrapper with no change in pass or fail.

### Phase 106: the disk worker debounce test decides its result by a test clock, not wall time

**Depends on:** nothing. Runs beside Phase 102 (no shared files). The showrunner ordered it on 2026-11-18.

**Status:** done.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** `hana_rubric` `disk::worker::runtime::tests::retry_before_debounce_does_not_confirm_absence` failed on the Mac on 2026-10-31 and on 2026-11-18 (0.41 s).
- **Cause (accepted by the showrunner).** The test injects a dirty edge (debounce 100 ms), then a watcher failure. Absence retries (30 ms) see the edge pending and do not confirm absence. When the debounce comes due (`process_due_work`), the next retry confirms absence (`observe_absence`) and publishes `Absent`. So the test must restore the file within about 130 ms of the edge, and a scheduler delay of that size on a loaded Mac fails it.
- **Showrunner ruling.** A longer debounce counts as a raised timeout. Do not lengthen any interval; give the worker a clock that the test controls.

#### Work Order

**Goal:** no disk worker test decides its result by wall time; production timing does not change.

**Spec:**
1. The disk worker reads time from a clock it owns: the system clock in production, a manual clock that the test advances in tests. Every `Instant::now()` in the worker's deadline logic goes through it.
2. In `retry_before_debounce_does_not_confirm_absence`, the debounce comes due only when the test advances the clock past it. Each retry is driven by a clock advance and the worker's own read-attempt signal, never by a sleep.
3. Keep the claim and its assertions: retries while the edge is pending do not confirm absence; the restored file is delivered; no `Absent` before the debounce is due.
4. Move each sibling test in `runtime.rs` and `watch.rs` that decides its result by wall time to the manual clock.
5. One small clock type, private to the disk worker; its test constructor is behind `cfg(test)`.

**Files:**
- `crates/hana_rubric/src/disk/worker/runtime.rs`
- `crates/hana_rubric/src/disk/worker/watch.rs`
- `crates/hana_rubric/src/disk/worker/mod.rs`
- `crates/hana_rubric/src/disk/worker/channels.rs`
- `docs/hana/tool-based-ui-build-speed-tests.md`

**Workers:** 1 writer (`test`).

**Acceptance gate:** `verify.sh test hana_rubric --target mac --filter disk::worker` passes; `verify.sh lint hana_rubric` is clean; no interval or timeout grows.

### Phase 107: every info card has even margins, and each title sits at the centre of its band

**Depends on:** Phase 102 (shared header placement in `crates/hana/src/info_grid/mod.rs`). The showrunner ordered and approved it on 2026-11-19.

**Status:** todo.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report (showrunner, trunk shots).** The Faults info card has uneven margins on the front and the back. Body: about 20 px from the rule to the text top, 44 px at the left, 50 px at the bottom. Header: 54 px above the title and 38 px below it, so the title sits low. Video stats is even: 27-28 px body margins, 29/29 px around the title. Shots: `/tmp/claude/delegate/7b115092-80c3-42c2-9652-2ff222d2c722/phases/198/live2/faults_front/fit-Faults.png` and `faults_back/fit-Faults.png`.
- **Report (showrunner, widget design check).** (a) The Frame time info card, seen in the background, cuts its last row (`Bounds:`) in half: `/session/widget/claude-1000/-home-natepiano-rust-widget-enhancements/29a762ed-87d9-4b88-aa53-ee86f7fdf499/scratchpad/p38r5/save-rest.png`. (b) Info card value digits at 8.75 px in `p39live/prefs-1280x720.png` (same scratchpad) are not a defect: that shot is the Home view, where info card text may fall under 9 px (user, 2026-10-05).
- **Scope.** The cause can be in the shared header placement that every info card uses. Check every info card title against its band, not only Faults.

#### Work Order

**Goal:** on every info card, front and back, the body text has the same margin on each side, the title sits at the vertical centre of the header band, and no row is cut.

**Spec:**
1. Find the cause of the Faults body margins (top, left, bottom) and fix it where it lives.
2. Find the cause of the low title in the shared header placement and fix it there, for every info card. Keep the band height the same.
3. Measure each info card (Faults, Video stats, Cameras, Frame time, and each other card that uses the shared header), front and back. Report the title space above and below, and the body margins.
4. Add one test that checks, for every info card, the title centre against the band centre, and the body margins against each other, from the solved layout. Use no GPU in the test if the solved layout has the numbers.
5. A centred title failed the glyph-top inset check by 1.7 px in Phase 102 (F006). Fix that in the shared placement too: the title glyph metrics or the header padding. Do not lower the check.
6. No info card cuts a row: the last visible row of every card shows whole, or the card hides it whole. Start from the Frame time card `Bounds:` row.
7. Change no shared look beyond the even margins and the centred title.

**Files:** to be named at dispatch from the cause (expected: `crates/hana/src/info_grid/mod.rs`, `crates/hana/src/tool/info_panel_face.rs`, the Faults card source, `crates/hana/tests/info_grid/`), plus `docs/hana/tool-based-ui-build-speed-tests.md`.

**Workers:** 1 writer (`impl`).

**Acceptance gate:** the info card test folders pass on the Mac; `verify.sh lint hana` is clean; dark desktop before/after shots of Faults and Video stats, front and back, show even margins and a centred title.

### Phase 108: the hang wrapper lets a test's nested cargo run to the end

**Depends on:** Phase 105. The showrunner ordered it on 2026-11-19 as top priority: it blocks every gate push.

**Status:** stopped (2026-11-19). The test passed in the g36 suite in slot copies-source-3 and timed out only in two other slots, so the wrapper is a weak suspect. The showrunner gave the findings to builds.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** `hana_rigging` `production_prelude_compiles_without_test_support` timed out at 600 s at 9fb84353b1 (after Phase 103 and Phase 105). It passed in 89 s at 64baa5ef66, in the same tree at a similar load. The test runs `cargo check --offline` on a fixture with its own target directory and reads the output.
- **Evidence.** The hang record shows the test thread in poll on the nested cargo's stdout and stderr pipes. After the 600 s run, the fixture's target directory held 12 KiB: the nested cargo probably did no work.

#### Work Order

**Goal:** a test that starts a nested cargo runs the same under the C wrapper as under the old sh wrapper.

**Spec:**
1. Prove the cause: run the test alone at 9fb84353b1 with the C wrapper and with the old sh wrapper, and record the nested cargo's state (process tree, wait channel, signal masks, fds, jobserver environment).
2. Fix the cause in `scripts/nextest_hang_wrapper.c` or the setup script. Keep the 300 s record, the GPU rule, the exit status and signal result, and the no-forwarding rule.
3. Add a wrapper test that fails before the fix and passes after it.

**Files:** `scripts/nextest_hang_wrapper.c`, `scripts/build-nextest-hang-wrapper.sh`, `scripts/nextest_hang_record_test.py`, `scripts/nextest_hang_record.py`, `.config/nextest.toml`, `docs/hana/tool-based-ui-build-speed-tests.md`.

**Workers:** 1 writer (`test`).

**Acceptance gate:** the wrapper test passes under gcc and clang with -Werror; the `hana_rigging` test passes alone under the fixed wrapper on natedev; no timeout changes.

### Phase 109: a test build and an app build use one Bevy and wgpu feature set

**Depends on:** nothing. Runs before Phase 102 (no shared files). The showrunner ordered it on 2026-11-20, from the Phase 2 study of full rebuilds (`/session/fastest/testplan/phase2_rebuilds.md`).

**Status:** done.

Work Order: worktree `/home/natepiano/worktrees/hana_catalyst-build-speed-tests`, branch `tool-based-ui-build-speed-tests`.

- **Report.** After a test run, an app build at the same commit in the same build folder compiles 170 crates again (Bevy and its dependencies). Records: 3 of 3 pairs, 2026-11-15 to 11-20; 24 such first dev builds, 5.2 build hours in 6 days.
- **Cause.** Test-only dependencies add Bevy features that the app build does not have, so Cargo builds the Bevy stack twice. The build fingerprints of one folder show `bevy` with the extra features `2d`, `ui`, `2d_api`, `2d_bevy_render`, `ui_api`, `ui_bevy_render`, `bevy_sprite`, `bevy_sprite_render` in the test build. `wgpu` differs too (`default`, `gles`, `webgpu`, `parking_lot`, `std`); its source is not yet found.
- **Showrunner rules.** The shared Bevy and wgpu feature set is in `workspace.dependencies`; members take it from there, with no member-pinned feature that changes the set. If a test needs `2d` or `ui`, do not add it to the app build: name the test and the cost, and the showrunner decides.

#### Work Order

**Goal:** a test build and an app build of the workspace resolve the same feature set for `bevy`, `wgpu` and each crate they depend on, so that one build folder holds one build of the Bevy stack.

**Spec:**
1. Find each `[dev-dependencies]` entry in a workspace manifest that turns on a feature of a third-party crate which the app build (`cargo build --workspace --bin hana --features hana/dynamic_linking`) does not turn on. The fingerprint files in `/build/cargo/hana_catalyst-build-speed-tests/debug/.fingerprint/` name the feature sets of each built crate; use them as evidence.
2. Remove each such feature where no test or example needs it.
3. Where a test or example needs the feature, do not add it to the app build. Stop and report the test, the feature and what it adds to the app build.
4. Find the source of the second `wgpu` feature set and remove it by the same rule.
5. A feature that every member needs goes in the `[workspace.dependencies]` entry of the root `Cargo.toml`. No member manifest pins a feature that changes the shared set.
6. Keep each manifest comment that explains a feature choice true; correct it where the change makes it wrong.
7. Features that differ only because a command passes a different flag (`hana/dynamic_linking`, `hotpatching`, all features in Clippy) are out of scope.
8. `zbus` stays as it is. The Linux portal test `exported_portal_holds_registration_and_consent_then_completes_real_authorization` needs `zbus/p2p` and `zbus/bus-impl` (`crates/hana_video/Cargo.toml:16`, `:63`); the app does not. `zbus` is not below Bevy or wgpu, so a second build of it costs one crate and the workspace crates above it.
9. Base crates below Bevy (showrunner ruling, 2026-11-21, after the first proof compiled 155 crates). The test-only dependencies `jsonschema` (`crates/hana/Cargo.toml`, `crates/hana_rubric/Cargo.toml`) and Criterion (`crates/hana_diegetic/Cargo.toml`) add features to `ahash`, `crossbeam-utils`, `hashbrown`, `num-bigint`, `num-rational`, `regex-automata`, `regex-syntax` and `serde_json`. Give the app build the same set: seven entries in `[workspace.dependencies]` that `hana` inherits in one commented group, and `float_roundtrip` on the workspace `serde_json`. This is the one exception to item 3; no Bevy `2d` or `ui` feature goes to the app.

**Files:**
- `Cargo.toml`
- `Cargo.lock`
- `crates/hana/Cargo.toml`
- `crates/hana_clerestory/Cargo.toml`
- `crates/hana_conduit/Cargo.toml`
- `crates/hana_diegetic/Cargo.toml`
- `crates/hana_kana/Cargo.toml`
- `crates/hana_lading/Cargo.toml`
- `crates/hana_lagrange/Cargo.toml`
- `crates/hana_liminal/Cargo.toml`
- `crates/hana_mimesis_tools/Cargo.toml`
- `crates/hana_prosody/Cargo.toml`
- `crates/hana_rigging/Cargo.toml`
- `crates/hana_valence/Cargo.toml`
- `docs/hana/tool-based-ui-build-speed-tests.md`

**Workers:** 1 writer (`impl`).

**State:** none.

**Acceptance gate:** every workspace test target compiles and the tests of each edited package pass; then, in the same build folder at the same commit, `verify.sh build hana --target natedev` after a test run compiles only workspace crates, `zbus` and the crates that depend on `zbus` (`xcap`, `opener`) (no `bevy*`, no `wgpu*`, no crate below them); `verify.sh lint` is clean for the edited manifests.

### Phase 110: the two registered tool body tests create and settle each tool kind once

**Status:** done (2026-11-23).

#### As-built

`every_registered_tool_creation_draws_a_readable_body` invokes 84 production commands in one rendering app.
It creates and settles each registered kind once.
`check_created_body` runs for every tool with the original camera view and pauses virtual time to preserve the landing capture.
`check_pixels` checks depth, edge contrast and the landing view for sole-body control enclosures.
The production Delete command removes each root after its checks. Case failures name the case and command.

**Files**

- `crates/hana/tests/rounded_box/body_pixels.rs` holds the combined test and pixel checks.
- `crates/hana/tests/rounded_box/registered_bodies.rs` provides the creation, settle and body check helpers.
- `docs/hana/tool-based-ui.md` names the combined test in the enclosure border acceptance gate.

**Measured (natedev, `--no-cache`, one test thread):**

| Run | Code | Load | Old creation test | Old pixels test | Old sum | Old wall | New test |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 20261121T145642 | Phase 110 tree before the change | 22.11 | 43.4 s | 38.9 s | 82.4 s | 43.7 s | |
| 2026-11-22, Phase 111 tree | ad1b2231dd (old tests) | 39.93 | 55.5 s | 50.7 s | 106.1 s | 56.0 s | |
| 2026-11-22, Phase 110 tree | this phase | 24.71 | | | | | 27.9 s |

At similar load, the combined test takes 27.9 s. The old tests take 82.4 s in sum and 43.7 s wall time.
The combined test saves 54.5 s (66%) of test time and 15.8 s of wall time.
All 84 commands report `BODY SWEEP …: Ok(())`.
The stage times are 1.3 s for setup, 15.4 s for settling, 4.0 s for creation checks, 2.2 s for pixel checks and 2.4 s for deletion.
The higher-load row measures the old tests on a different code base.

### Phase 111: the slow render warm-up tests use the real allowance only where they test pacing

**Status:** done (2026-11-24).

#### As-built

The two saved-graph tests for unresolved windows use `WarmupTestPacing::Completion`. This gives them a `Duration::MAX` allowance and keeps the render waits.
The Show test keeps `FrameBudget` to exercise paced creation. The selected Screen test keeps it because the 8 ms creation hold needs the 4 ms allowance.
The parity test keeps its controlled unit costs. The pipeline tests use separate apps so each creation order starts with a fresh pipeline cache.
The saved-launch fixture uses a 512 × 512 target. The smaller target has no demonstrated speed gain.

**Files**

- `crates/hana/tests/render_warmup/unresolved_windows.rs` holds both tests that now use `Completion`.

#### Measured

Six unchanged tests took 9.896–46.382 s longer in the final run than in the baseline. The separate runs drifted too much for a timing comparison.
The trial used a 384 × 384 saved-launch target and `Completion` on three tests.
The matched run passed 12 tests in 164.403 s with two trials per allowance for each changed test.
`Completion` saves 40.5% for the window format test and 37.8% for the real cover test in the matched run.

- Baseline: `nextest: 1 of 1 test threads; load 67.58 on 32 CPUs (natedev)`
- Trial: `nextest: 1 of 1 test threads; load 60.63 on 32 CPUs (natedev)`
- Final: `nextest: 1 of 1 test threads; load 33.44 on 32 CPUs (natedev)`
- Matched A/B: `nextest: 1 of 1 test threads; load 29.31 on 32 CPUs (natedev)`

| Test | Baseline | Trial | A/B means (`FrameBudget` → `Completion`) |
| --- | ---: | ---: | ---: |
| `render_warmup_saved_graph_reveals_with_window_format_withheld` | 42.776 s | 28.773 s | 25.5990 s → 15.2195 s |
| `render_warmup_saved_graph_reveals_with_its_real_cover_on_an_unresolved_window` | 31.973 s | 19.355 s | 17.1095 s → 10.6470 s |
| `warmup_draws_a_box_with_a_selected_screen_before_reveal` | 18.783 s | 14.357 s | — |
| `the_startup_warmup_creates_show_with_no_refusal` | 18.887 s | 33.201 s | — |
| `stepped_and_one_update_warmups_end_with_the_same_kinds_pipelines_and_readiness` | 20.839 s | 39.235 s | — |
| `creating_every_tool_kind_after_the_warmup_queues_no_new_non_text_pipeline` | 24.299 s | 28.250 s | — |
| `creating_every_tool_kind_in_the_live_order_after_the_warmup_queues_no_new_non_text_pipeline` | 23.798 s | 29.991 s | — |
| `a_saved_launch_restores_before_warmup_and_keeps_its_tools_text_and_selection` | 14.094 s | 20.308 s | — |

### Phase 112: the Coiled handover test builds its render app once

**Status:** done.

- **Report.** `startup_animation::coiled::replay::square_to_font_handover_has_no_dotted_seams_inside_the_word` took 49.1 s alone (natedev, load 72). App builds and first covers took 22.4 s of it: each of the ten fractions built a new 1280 × 720 render app.
- **Change.** The test builds one app and finishes the first cover once. Each sample requests a new production replay (`request_replay_splash`), then ends it with the skipped word and the fade and reveal. `rendered_coiled_replay` splits into `prepare_coiled_replays` and `start_coiled_replay`; the other tests keep their behavior. Failure messages name the fraction.
- **Proof.** A matched run alternated a fresh app and the reused app for each fraction. All ten samples were equal in `drawn_at`, drawn subdivision, font alpha and ink strength. Paired time: fresh 77.7 s, reused 57.2 s (−26%).
- **After.** 41.3 s alone against 49.1 s (natedev). After the init merge, the seven `coiled::replay` tests pass on the Mac; the handover test takes 32.4 s there.
- **Coordination.** Branch from origin/startup-g47fix f0fc0be5e3 (showrunner, 2026-11-24). Startup's band fix 3c85aa7ae9 and 47f de6380efdf landed first; this branch merges init f2af1e88fd, which carries both.

### Standing: the continuous improvement loop

The user's order (2026-11-21): improve three numbers without end, so that the SDLC moves faster. The numbers are build time (seconds from a one-test edit in `hana` to the first test), link size and memory (peak memory of that build; size of the `hana` test binary), and test time (per-test times of the newest full run). The wait for memory is bob's work.

At the end of each phase:
1. Measure, only from runs the work needs already. Add a row to the record `/session/fastest/testplan/numbers.md`.
2. Compare with the row before. Name each number that changed and the phase or commits that changed it.
3. Rank the largest open cost for each number.
4. Find what grew most in the week. Name the commit range and the owner. Growth in another unit's files goes to that unit through the showrunner.
5. Send the showrunner the ranked list with a recommended next phase. The showrunner gives the order.

Each Monday, send the showrunner one trend summary: each number this week against last week, and the three largest open costs. The full loop text is section 5 of `/session/fastest/testplan/plan.md`.

### Standing: the slowest tests next

The user's standing order (Source, 2026-10-29): rank the tests slowest first, make the slowest as fast as feasible until they are no longer the slowest, then rank again and repeat until told to stop. Redundant, superfluous or trivial tests may be removed, each with an Assertion-Change ruling. A slow test may need a new test design, or a change to the system's design; design changes go to the showrunner first. Each round is its own phase here, ranked by the wall time it saves.

Ownership: demo-unit takes slow tests only in files it owns and names each path before it starts (showrunner's rule). Done by demo-unit: `crates/hana/tests/placement_disk/demo_kit.rs` (d176e4276), effect sweep 129 s to 21 s on the Mac. Skip a file demo-unit has named.

Known slow tests for the next rank:
- Full Mac run of 2026-11-06 at 17:02 EST (Bevy 0.20.1, 12 threads, 2115 s): 22140 test-seconds in sum, and 19 tests over 100 s hold 12 percent of them. Rank after `g_framing`: `render_warmup::tests` (41 tests, 828 s), `frame_time_assembly` (22 tests, 786 s), `selection::patch_edit::stage::tests` (46 tests, 719 s), `native_lfo_and_screen_power_jack_entries_have_no_peak_or_kink` (134.8 s), `loaded_device_reports_distinguish_unselected_unobserved_absent_and_later_present_for_both_load_ori...` (112.3 s). Times in this run hold contention: `repair_three_every_effect_add_row` took 187.5 s here and 25.6 s alone on the Mac, so one Mac run at group limit 4 can show if 8 suits the Mac too.
- `selection::patch_edit::session::assembly_face_tests::frame_time_assembly::opened_frame_time_stage_and_jack_panels_fit_whole_in_both_windows` (`frame_time_assembly/mod.rs`): 270–277 s alone on the Mac (startup-unit), but 9.3 s in the 5b `--filter opened` Mac run. Since 2026-10-29 the build log's fastest pass is 7 s on natedev and 9 s on the Mac (means 44 s and 26 s), so it is no longer near the top. startup-unit's phase 60 moves its fixture to no GPU; measure it again after that lands, and do not edit it before.

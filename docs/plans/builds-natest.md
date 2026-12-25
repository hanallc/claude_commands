# natest

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A standing plan with no end: lower the AWS CPU that `~/.claude` test gates use each day.

## Source

2026-11-03 09:30 EST

From the user (via natedev): Mission: find the longest-running ~/.claude tests and make them faster. Keep a descending sort of test times; when it makes the longest one shorter, it takes the next one. Build tools that instantly show the history of ~/.claude test suite times and of individual test times. Use parallelism, removal of trivial tests, shared code and good engineering practice. It must also send architectural change proposals back. It organizes its work in phases so /unit:direct works, and keeps its own phase backlog: the user wants the standard process engaged.

2026-11-06 12:15 EST

From the user (via the showrunner): the verify is a good improvement. i think that it needs to recalibrate its approach to test improvement based on this feedback

From the user (via the showrunner, 12:19 EST): natest should be the one doing the test work, of course

The feedback: verify's Phase 41 cut `test_verify_mac_arguments.py` from 56.0 to 30.2 CPU s. It tests logic by direct calls and keeps a few real runs.

2026-11-20

From the user: "i approve all - and i want you to work this into a plan for natest - a plan that is recurring and unending"
From the user: "keep your eyes on the prize - reducing the cost of our aws runs by reducing the cpu utilization of our ~/.claude repo tests"

## Standing work

This plan has no end. An agent with no memory runs one cycle from this section alone.
`show.py` is `~/.claude/scripts/lib/py ~/.claude/scripts/test_times/show.py`. The "next file" is `docs/plans/builds-natest-next.md`.

### The prize

- The prize is one number: the AWS CPU that `~/.claude` test gates use each day. It is the mean CPU of a green full gate, times the gates each day. (user, 2026-11-20)
- In money the prize is small: all AWS merge gate runs cost about 87 USD each month, and box start and setup is 1.1 min of each 7.3 min run (account cost and launch log, 11-13 to 11-19). The CPU work buys gate time and capacity.
- Test count is a cause to treat. It is never a score, a report or a gate. (user, 2026-11-20)
- Keep these three header numbers. Update them by hand at each refill, with host and date.
  1. AWS full gate, green, mean CPU: 4,192 s on 11-16 (low), 5,602 s on 11-19 (last AWS day). The first target is to return to the 11-16 value.
  2. Full gates each day: about 150 on all hosts (computed: 1,933 gates from 11-08 to 11-20). AWS ran 1,674 of them and used 82% of the gate CPU.
  3. Top 10 modules, AWS median CPU s, 11-19: `copies/test_slot_order.py` 156.9; `statusline/test_statusline.py` 154.2; `review_links/test_list_page.py` 114.1; `direct/test_verify_doc_checkout.py` 59.6; `direct/test_verify_wait_holder.py` 55.3; `production/test_fast_track.py` 50.3; `style/test_crate_run.py` 49.3; `agents/test_models_conf_publish.py` 47.4; `direct/test_verify_mac_only.py` 46.9; `direct/test_verify_ssh_targets_routing.py` 42.7. They are 13.8% of the module sum (5,632 s in 867 modules).

### Measure rule (plan-set, 2026-11-20)

Measure on AWS when AWS has a full gate in the last 2 days. If not, measure on natedev (`show.py top`, default host) and label each number 'natedev'. Never compare an AWS number with a natedev number, and never compare two numbers from different days as before and after of one change without a record on each day.

- The last AWS gate record is from 2026-11-19 09:08 UTC (AWS hold). `show.py top --host aws` reads 7 days (`TOP_MAX_AGE_DAYS=7`). Label each predicted saving `computed` or `measured`, and name the host.

### Order of work (plan-set, 2026-11-20)

Order of work: (1) orders from builds; (2) the phase with the largest AWS CPU saved per worker hour. Pass `phase N` to /unit:direct to run it. Document order has no meaning.

### One cycle

A cycle runs at each phase end. Do steps 3 and 4 at most one time each day.

1. Read the gate slowdown warnings (`slower_than_recorded`, `merge_gate.py:648` and `:1651`). natest owns them. Put each warned module in the next file.
2. Read `show.py trend --days 8` and `show.py top --limit 50` for the host that the measure rule names.
3. Do the riser check.
4. Ask builds one time for the state of each open proposal. Write each answer in the proposal table. Write the three header numbers.
5. For each phase merged to main since the last cycle, read its changed modules in `show.py top`. Write the measured saving, the host and the two dates in the next file.
6. Do the refill.
7. Choose the next phase by the order of work. Run `/unit:direct phase <N>`.

### Riser check (plan-set, 2026-11-20)

Riser check, once per cycle. Compare the module medians of the newest day with records against the lowest day in the last 7 days, same host. For each module that rose 10 CPU s or more: find the commit with `git log` on the module and its source; when the cause is in a test file, add a Lane A phase; when the cause is in source of another unit, send the commit and the two numbers to builds. When the sum over modules present on both days rose more than 5% and no module explains it, add one measure phase for the shared cost (import time, conftest, box load). Source of the 10 s and 5% values: plan-set, 2026-11-20; change them freely.

### Refill (plan-set, 2026-11-20)

Refill: at each phase end, run the riser check and `show.py top`. Never start the last todo phase before you add the next one. When the top list has no target above the floor, add a measure phase, not a stop.

- Write each new phase after the last phase, with the next integer and the Work Order fields of `~/.claude/docs/direct_plan_format.md`. Write `**Depends on:** none` or phase ids only; put each other condition in Constraints. Put the predicted saving in Goal. Nothing follows the last phase in this file.

### Lanes

**Lane A: slow tests from the top list.**
- Target: the first module in `show.py top` that has no open phase and no Floors row newer than its last owner change.
- Put modules that share one cause or one support fixture in one phase.
- Limits: every assertion stays. A cut is a cheaper start, a shared fixture, or a direct call of the real function. Never copy a production decision into a fixture. Keep a full-entry test where the decision exists only in the dispatch branch.
- A target stops at half its baseline, or at a floor result with its cause and its measure conditions in the next file. (plan-set)
- The cost report did not read each test for the "why" column of its top 40. Each phase confirms its cause first.

**Lane B: verify.sh tests.**
- Size on AWS: 1,452 CPU s in 147 modules, 25.8% of the module sum. The mac theme is 323 s in 37 modules.
- Limits: read the Floors and Declined sections of the next file first. Do not propose startup reuse or a fork server (builds, 2026-11-12 and 2026-11-16). The verify unit owns the test files; get its go through builds for each edit. A change to `verify.sh` is a proposal to its owner.
- The lane closes when Phase 401 finds no caller pair above 10 CPU s per gate. (builds, 2026-11-12)
- Join small modules only after Phase 398 closes and only with the verify unit's go.

**Lane C: fold and dead code.**
- The mission allows "removal of trivial tests" (user, 2026-11-03). The 2026-11-11 words "No test removal is approved" covered only the verify speed item and the coverage collection of that day (user, 2026-11-20).
- Lane C may do these with no question: fold sibling tests into one parametrized test with every assertion kept; delete a test only together with the dead code it tests, after the owner's answer.
- Fold only groups that share one costly start. A fold of other groups lowers the count and saves no CPU.
- Delete a test of live code when it is a duplicate, a mock-only check, a wording pin, or a row whose behavior a kept test proves. Each delete names the kept test or the reason in the summary, and gets the blind review. The value report estimates 1,350 to 1,950 such tests, from a sample of 300.

**Lane D: proposals to cut source.**
- Tests follow source. natest sends numbers to the owner through builds; natest sends no code for another owner's file. A rewrite of a file that every unit uses is the owner's decision.
- The proposal list (D1 to D4e) moves from `plan_draft.md` to the next file at instantiation. D1 waits for P7.

**Lane E: process rules.**
- The user approved P1 to P5, P6 and P7 on 2026-11-20. P8 is a proposal; it is not approved.
- builds assigns the owners. natest changes no process doc and no `assign.sh`. natest changes the gate route only in Phase 406, which builds assigned. (builds, 2026-11-20)
- Live check for one proposal: `git grep` for the rule text on origin/main. For P4, grep `assign.sh` and the fix prompt template for the rule text.
- Each natest prompt (implement, fix, test) carries the lines below now. P1 is not live; the lines bind natest workers by the work order only.

### When you write no test

1. Write a test only for a behavior that the Work Order names. A fix round may add one test for a finding that names a wrong result.
2. Write no test for a refusal, unless the refused action damages saved state.
3. Write no test for a message text, a doc, a prompt or a config wording.
4. Write no test for a helper, a fixture or test support code.
5. Write no test for a case that an existing test of the same function reaches.
6. A rare case gets a test only when the defect causes damage that no later run or command restores.
7. A test that needs a subprocess, a sleep or a real Git repository needs a reason in the summary.
8. A new test above 1 CPU s needs its cost in the phase report.
9. When your change makes a test a duplicate, name the test in the summary. Delete it in the same change.
10. "No test: <reason>" is a complete answer. A reviewer does not reopen it for coverage alone.

### Rules for every phase

1. Delete a test only by the Lane C rules: every behavior that hurts the user when it breaks stays checked. (user mission, 2026-11-03)
2. Start no test run without natemerge's go. (user through builds, 2026-11-19)
3. Keep one build-queue item for the unit at a time. (user, 2026-11-18)
4. Every phase that changes code gets a blind review. (plan-set, 2026-11-20)
5. Tests read no tunable config value; a test writes a fixture config (user, 2026-11-16). Put no hard-coded tunable in code (user, 2026-10-31).
6. Add no lazy import (plan-set; each phase since 382 carries it). Make no copy of code (user, 2026-10-30).
7. Tests run on the Mac too. (user, 2026-11-16)
8. Measure like the gate: `module_cost.py`, fresh TMPDIR on /tmp, bytecode on, no load on purpose (plan-set, 2026-11-14). Run a heavy probe on natedev under `systemd-run --user --scope -p MemoryMax=2G` (user, 2026-11-12).
9. Fix a defect where it is. A file of another owner needs that owner's go through builds. (user, decision criteria)
10. For a merge that deletes code, ask builds for a full gate. (builds, 2026-11-12)
11. Each code phase sends a main hash to builds after its review. (plan-set, 2026-11-17)

### Proposals

Full wording of P1 to P5 and P7: `report_process.md` (sections 6 and 7) and `plan_draft.md` (Lane E tracker), in the evidence folder of instantiation step 5.

| id | what | owner | sent | answer |
| --- | --- | --- | --- | --- |
| P1 | Work Order `Tests:` field; the test worker writes only the tests that it names | builds assigns | | approved (user, 2026-11-20) |
| P2 | A worker may delete a test that its change makes a duplicate; reviewers ask which added test is not needed | builds assigns | | approved (user, 2026-11-20) |
| P3 | A finding gets a test only for damage that nothing restores; a closure Minor or nit opens no round | builds assigns | | approved (user, 2026-11-20) |
| P4 | `assign.sh` adds the test rules to each implement, fix and test prompt | builds assigns | | approved (user, 2026-11-20) |
| P5 | "When you write no test" section in the worker prompt contract | builds assigns | | approved (user, 2026-11-20) |
| P6 | Affected-module merge gate on AWS, full gate each night (text below) | natest, Phase 406 (builds, 2026-11-20); aws reviews the box side | 2026-11-20 | approved (user, 2026-11-20); owner natest |
| P7 | Python review rule in `config/review/code.md`, after the last `Option<T>` bullet: a class whose only purpose is to name absence is a finding | builds assigns | | approved (user, 2026-11-20) |
| P8 | `aws_target/test_real_aws_cli.py` runs in the nightly gate only (384 natedev CPU s in 2 tests; 0.7 s on AWS) | aws, through builds | | not approved; proposal |

P6. Affected-module merge gate on AWS, full gate each night. Owner: natest, Phase 406 (builds, 2026-11-20). Today the AWS box always runs the full suite: `scripts/production/merge_gate.py:1474` sets `FullSuite("whole machine")` for a not-shared machine, and `scripts/aws_target/gate_box.py:819` records 'cloud gate'. The box has no certified base (`affected_modules.py:967`). Saving from the AWS launch log, 11-13 to 11-19 (measured on old runs, not on the new code): a merge gate run is 6.2 min of gate time and 7.3 min of box time; an affected run is 4.9 to 5.3 min of gate time; box start and setup is 1.1 min in each. So the saving is 0.9 to 1.3 wall minutes for each AWS gate, 12 to 18% of box time, and about 10 USD each month. All AWS merge gates cost about 87 USD each month (account cost, 1,075 runs in 7 days). Run time does not follow the module count: a few slow modules that almost every change selects hold the time, so Lane A work on those modules is the larger lever.

P6 risk, approved by the user on 2026-11-20: a defect outside the selected modules reaches main, and the nightly gate finds it.

### Instantiation steps

1. Before the first phase starts, send P6 to builds. Date sent: 2026-11-20. Answer: natest owns it (Phase 406).
2. Then send P1 to P5 and P7 in one message. Date sent: 2026-11-20
3. Send P8 to builds as a proposal that is not approved. Date sent: ____
4. The user answered the Lane C deletion question on 2026-11-20: the 2026-11-11 words were for one situation and are no general rule.
5. The evidence folder is `/session/natest/testcount` (adopted with `scratch.py adopt`, kept until 2026-12-20). At each refill, run `~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py renew /session/natest/testcount`.
6. Build the plan file in this order: title, Status, Source, Standing work, Delegation Context, `## Phases`, Phases 381 to 398, Phases 399 and up.
7. Mark Phases 382, 384 and 385 with one line each: "parked 2026-11-20: at most N AWS s; reopen from the top list". N is 19, 14 and 14. Do not park Phases 387, 394 and 395; their code is finished and waits for a gate.
8. Correct each `**Depends on:**` line of Phases 391, 392 and 393 to phase ids only. Move the other words to Constraints.
9. Move the Lane D list from `plan_draft.md` to the next file. Done 2026-11-20.
10. Send one line to builds for the owner of `docs/plans/sdlc-phases-design.md:85`: the refill tag is in `docs/direct/style_unit.md`.

### Known limits

- No rule covers source growth (+7,768 source lines each day; 4 to 12 tests for each 100 source lines). No rule covers `fix` and `feat` commits outside phases; they hold 48% of the net test growth of the last 14 days.
- New tests add about 82 CPU s to each gate each day (computed: 316 tests at 0.259 s). Only the riser check and P1 to P5 act against this.
- Not yet planned:
  - `aws_target/test_ledger.py`: 1.8 to 28.4 s on natedev on 11-20, with one test of 67.6 s. `lib/test_session_move.py`: 33 to 44 s on natedev against 4 to 5 s on AWS.
  - `review.sh` and assign_claude tests (about 200 s); unit_status tests (24 tests, 80 s). Largest single tests: copy_guard_sources 34 s; offload_cleanup 18.6 s.
  - 176 uncalled functions (1,889 lines); style_ledger migrations that already ran, and their tests.
  - Showrunner tree simplification (314 tests, 78 s); style mechanical-diff reader (628 tests, 65 s). The module split from 259 to 871 modules has no size rule.

## Delegation Context

- **Project:** `~/.claude` — the scripts, commands and config that run the user's productions. This plan records test times and lowers the CPU that the test gates use.
- **Project started:** 2026-11-03T14:50:07.684+00:00
- **Stack:** Python 3.13, standard library only (`unittest`, `sqlite3`, `json`); Markdown commands; `.conf` files read through `scripts/lib/conf.py`.
- **Layout:**
  - `scripts/test_times/` — natest owns it: `module_run.py`, `gate_record.py`, `show.py`, `module_cost.py`, `task_cpu.py`
  - `scripts/<folder>/test_*.py` — the test modules that phases change; each folder has an owner unit
  - `scripts/production/merge_gate.py`, `affected_modules.py`, `targeted_test.py` — the gate (owner: builds and natemerge); natest reads them
  - `docs/plans/builds-natest-next.md` — Floors, Declined options, the order list, measured savings, dead-code answers
- **Key files:** each line number in this plan is history from origin/main on 2026-11-20. Find the current line with `git grep`.
  - `scripts/test_times/show.py` — `top`, `trend`, `suites`, `suite`, `module`, `test`; `--host aws` selects AWS records
  - `scripts/test_times/module_cost.py` — `--tree <path> [--tests N] [--commands N] <folder>/<file> ...`: CPU, process starts, execs, wall time
  - `scripts/buildlog/index.py` — `read_only()` opens the SQLite index under `~/.local/state/buildlog/`; tables `gate_runs`, `gate_suites`, `gate_modules`, `gate_tests` (owner: report-unit)
  - `scripts/direct/verify.sh`, `scripts/direct/test_verify*.py` (owner: verify unit); `scripts/lib/shell_test_support.py` — `shell_functions` calls a real shell function from a test
- **Test lanes:** none as `tests/` folders. Each module's tests sit beside it as `scripts/<folder>/test_<name>.py`.
- **Build:** none (Python).
- **Test:** for each named test file, `python3 -m unittest discover -s scripts/<folder> -p '<file>'` from the worktree root, only after natemerge's go. A worker's verification lists every test module that calls a changed function, unchanged callers and subprocess fixtures included.
- **Lint:** `basedpyright <changed Python files>` passes when its output has the `0 errors, 0 warnings, 0 notes` line; the exit status says nothing.
- **Invariants:**
  - The rules of Standing work bind every phase.
  - Tests use fixtures. Keep test reads and writes out of live state under `~/.claude`, `~/.local/state/buildlog`, `~/.local/state/gate`, and `/tmp/claude`.
  - Python is typed throughout, with no `Any` and no file-level type ignores (user, `~/.claude/CLAUDE.md`). All text uses Simplified Technical English (user, 2026-10-18).
  - One place for each thing (user, 2026-10-30): reuse the build log store and index, `conf.py`, `user_zone.py`, `terminal_cells.py` and the gate's `discover_test_modules`; never copy a reader, a parser or a module list. A tunable lives in config and is read at use (user, 2026-10-31).
  - Speed work keeps coverage (user mission, 2026-11-03). Every behavior a module checked before stays checked. Lane C states what a phase may delete.
  - A speed gain that needs a change outside a phase's Files goes to builds as a proposal with the measured gain; the phase does not make the change (user mission, 2026-11-03). A change to another unit's file names that owner in the checkpoint notice (production doc, Production rules).
  - A worker starts at most one detached run at a time, with at most 4 named test files (sdlc, 2026-11-03). No test run starts while a natedev build hold is in force (builds showrunner, 2026-11-03).
  - Commit every new file in the disposable gate clone before the gate starts. The aws_target box replica copies only `git ls-files`.
  - Each dispatch names one worker that runs the changed modules and their callers after the last edit.

## Phases

### Phase 1 — The module runner writes each test's time  · status: done
**Depends on:** none

#### As-built

- `scripts/test_times/module_run.py <start_dir> <pattern>` runs one module through `unittest.main` with `TimedRunner`, so its output and exit status match `python -m unittest discover` (1 on a failure, 5 when no test ran, else 0). It uses the standard library only and puts `os.getcwd()` in `sys.path[0]`, so main's copy works by its absolute path on another tree. A wrong argument count prints `usage: module_run.py <start_dir> <pattern>` and exits 2.
- `TimedResult` records each outcome itself: `startTest` and `stopTest` open and close the parent test, `addSubTest` maps a subtest outcome to its parent, and `addDuration` keeps the time. Each parent id has one entry, by precedence `error` > `fail` > `unexpected_success` > `expected_failure` > `skip` > `pass`. A skip has `s` 0.0. A class or module fixture failure has its own `error` entry with its description as `test`.
- `main()` pops `TEST_TIMES_OUT` from the environment before discovery and keeps it in `TimedRunner.destination` (`TimesOutput | NoTimesOutput`). After the run, `write_times` writes `{wall_s, cpu_s, tests_s, tests_run, failures, errors, skipped, tests}` to that path with `os.replace`. `cpu_s` is the process plus its reaped children. A failed write prints `test times not written: <error>` to stderr and keeps the exit status.
- `scripts/test_times/gate_record.py` holds `TestStatus` (a `Literal` of the six statuses), the TypedDicts `TestTime`, `ModuleTimes`, `ModuleRun`, `SuiteRun`, `GateRun` and `GateRunRecord`, and the frozen dataclass `NoModuleTimes(reason)`.
  - `read_module_times(path: Path) -> ModuleTimes | NoModuleTimes` validates the whole file. A missing or invalid file gives `NoModuleTimes("<path>: <error>")`.
  - `kept_tests(times, slow_test_s) -> list[TestTime]` keeps every `fail`, `error` and `unexpected_success` test and every other test with `s >= slow_test_s`, slowest first.
  - `slow_test_s() -> float` reads `SLOW_TEST_S` at each call.
  - `write_gate_run(run: GateRun) -> None` appends `{"kind": "gate_run", "v", "id", "host", **run}` through `scripts/buildlog/store.py` and `scripts/buildlog/record.py`. It catches every error and prints `gate run not written: <error>`.
- `config/test_times.conf` holds `SLOW_TEST_S=0.5` and `TOP_RUNS=5`. `config/README.md` has its entry.

**Files:**
- `scripts/test_times/module_run.py` — the timing module runner
- `scripts/test_times/gate_record.py` — the record types, the times reader, `kept_tests`, `slow_test_s` and `write_gate_run`
- `config/test_times.conf` — `SLOW_TEST_S`, `TOP_RUNS`
- `scripts/test_times/test_module_run.py` — subprocess tests on fixture modules, compared with `python -m unittest discover`
- `scripts/test_times/test_gate_record.py` — reader, threshold and writer tests with `BUILDLOG_DIR` and `CONF_DIR` fixtures

**Binds later work:** The merge gate passes `TEST_TIMES_OUT` in each module job's environment, and the runner reads it once in `main()`. `write_gate_run` catches every error, so its caller adds no catch around it. `NoModuleTimes.reason` is the text the gate records as `times_missing`. `ModuleRun.restart` is empty or `hold`, and `ModuleRun.attempt` counts from 1.

**Gotchas:** Discovery imports the test modules before any test runs, so `TEST_TIMES_OUT` leaves the environment before `unittest.main`, not in `TimedRunner.run`.

**Ruled out:** a `Protocol` `isinstance` check on a subtest's `test_case` attribute — `addSubTest` already receives the parent test.

### Phase 2 — The merge gate records every run  · status: done
**Depends on:** Phase 1

#### As-built

- Each merge gate module job runs `RUNNER` (`scripts/test_times/module_run.py`, the gate checkout's copy) in place of `unittest discover`. `test_module_environment` sets `TEST_TIMES_OUT` to the module root's `test-times.json`, and `finish_gate_job` reads it with `gate_record.read_module_times`. The type-check job reads no file: its times are `TimingNotApplicable`.
- `run_suites` keeps one `gate_record.Execution` per finished job, a hold restart included. `record_gate_run` builds the `GateRun` with `gate_record.module_runs` and calls `write_gate_run` once per gate run.
- An exception after the first job starts writes the record with `aborted: true` (`record_on_abort`, a context manager first in the `run_suites` `with`) and raises again. An aborted record holds only the finished jobs.
- A failed record build prints `gate run not written: <error>` (`report_not_written`). The gate's output, exception and verdict never change.

**Files:**
- `scripts/production/merge_gate.py` — the runner argv, the times read, `executions`, `record_gate_run`, `record_on_abort`
- `scripts/test_times/gate_record.py` — `Execution`, `module_runs`, `report_not_written`
- `scripts/production/test_merge_gate_test_times.py` — the record tests

**Binds later work:** module rows: `attempt` counts from 1 per module, `restart` is `hold` or empty, `times_missing` is the `NoModuleTimes` reason and is empty for `ModuleTimes` and the type job. The first live `gate_run` record appears when this code reaches the `~/.claude` main checkout that runs the gates.

**Gotchas:** the record clock uses `datetime.now(UTC)`, because `test_merge_gate_holds.py` replaces `merge_gate.time` with a monotonic-only stub. Any edit to `merge_gate.py` runs every `test_merge_gate*.py` file, `test_merge_gate_holds.py` included.

### Phase 3 — The build log indexes gate runs  · status: done
**Depends on:** Phase 1

#### As-built

- `index.update()` indexes each `gate_run` log line into four tables: `gate_runs` (one row for each run), `gate_suites`, `gate_modules` and `gate_tests`. `add_gate_run` is in `ADDERS`; `forget` removes a source's rows from all four tables.
- Indexes: `gate_modules (suite, module, started_at)` and `gate_tests (suite, module, test, started_at)`. A suite, module or test history query uses them (0.1-0.6 ms over 500 runs). A nested entry that is not a dict is skipped.
- `SCHEMA_VERSION` is 29. The first `update()` after the version change rebuilds the index from the source logs (22.6 s on a copy of the live log).
- `gate_record.TYPE_CHECK_JOB = ("types", "basedpyright")` names the type-check job's (suite, module) pair; the index leaves that row out of `modules_run` and `tests_run`.
- `test_index.py` has a module-level `rows(sql, *parameters)` helper; `test_index_rerun.py` imports it.

**Files:**
- `scripts/buildlog/index.py` — the gate tables, their indexes, `add_gate_run`, `SCHEMA_VERSION = 29`
- `scripts/test_times/gate_record.py` — `TYPE_CHECK_JOB`
- `scripts/buildlog/test_gate_index.py` — gate table rows, rerun without new rows, `forget`, query plans over 500 fixture runs
- `scripts/buildlog/test_index.py` — the schema check follows `index.SCHEMA_VERSION`; the shared `rows` helper
- `scripts/buildlog/test_index_rerun.py` (owner report-unit) — imports the shared `rows` helper

**Binds later work:** the merge gate's type-check job uses `gate_record.TYPE_CHECK_JOB`. `/test_times` reads the four gate tables; a test-name substring match scans `gate_tests` (19 ms over 250,000 rows).

**Gotchas:** `write_gate_run` imports `record` and `store` inside its body: a module-level import makes the cycle index -> gate_record -> record -> memory_admit -> index.

**Ruled out:** a `gate_tests (test)` index — no B-tree serves a substring match; `executemany` for `gate_tests` inserts — saves 2 ms per rebuild and adds a second insert path.

### Phase 4 — `/test_times` shows suite, module and test history  · status: done
**Depends on:** Phase 2, Phase 3

#### As-built

- `scripts/test_times/show.py` has the subcommands `top` (the default), `suites`, `suite <folder>`, `module <folder>/<file>` and `test <text>`. Each subcommand runs `index.update()`, then queries `index.read_only()` for rows of the current host only.
- `top` ranks each live module by the median `wall_s` of its ranking rows from its last `TOP_RUNS` gate runs (`config/test_times.conf`). A ranking row is the lowest `attempt` with an empty `restart`. A module is live when `merge_gate.discover_test_modules(repo)` lists it; `types/basedpyright` is always live and shows empty test cells.
- A row with `times_missing` shows `times missing`, never zero. A test with no kept row in a later run shows `not kept`. A row of an aborted run carries the mark `aborted`; its completed module rows still count in `top`.
- Times show in the user zone as `11-03 09:30`. An empty result prints `no modules recorded yet` (`top`) or `no gate runs recorded yet` and exits 0. `top` answers in 0.73 s with a warm index.
- `store.locked_rows(path, start=0) -> Iterator[dict[str, object]]` opens a build log file, takes a shared flock and yields `whole_rows(handle, start)`; an absent file yields no rows. `record.read_attempt_results` reads through it.
- `terminal_cells.pad_left(text, cells)` and `pad_right(text, cells)` pad by terminal cell width.

**Files:**
- `scripts/test_times/show.py` — the history tool
- `scripts/test_times/test_show.py` — its tests, with one test that loads each gate-discovered module in `scripts/test_times`
- `scripts/test_times/gate_record_test_support.py` — the `gate_run()` and `module_times()` fixtures, shared by `test_gate_record.py`, `scripts/buildlog/test_gate_index.py` and `test_show.py`
- `commands/test_times.md` — `/test_times`: runs `show.py $ARGUMENTS` and shows its lines unchanged
- `scripts/buildlog/store.py` (owner report-unit) — `locked_rows`
- `scripts/buildlog/record.py` (owner report-unit) — `read_attempt_results` calls `locked_rows`
- `scripts/lib/terminal_cells.py` (owner queue-unit) — `pad_left`, `pad_right`

**Binds later work:** a speed phase reads before and after medians with `show.py module <folder>/<file>`. Gate records exist only after the record writer in `merge_gate.py` reaches the main checkout that runs the gates; until then, a speed phase measures its baseline with `module_run.py`. `show.py` imports `discover_test_modules` and `test_module_name` from `merge_gate.py`; "The test history tool starts without the merge gate module" moves them to a light module. `memory_admit.py` and `sweep.py` still keep their own copy of the locked row loop.

**Gotchas:**
- A file named `test_*.py` in a gate suite folder is a test module to the gate; a tool in that folder must not use that name.
- `test_show.py` imports `scripts.lib.test_hang_guard` absolutely, above its `TYPE_CHECKING` block: `scripts/lib/test_one_hang_guard.py` reads that import.
- A tree that changes `scripts/lib/terminal_cells.py` makes the gate run the full suite (36 min at load 50).

**Ruled out:** a `scripts/production/test_modules.py` light module — the name matches the gate's test pattern.

### Phase 5 — The two slowest direct modules run in half their time  · status: done

#### As-built

- The SSH target tests are five `test_verify_ssh_targets*.py` files that share `verify_ssh_targets_test_support.py`. Each file runs in its own `module_run.py` process, all at the same time (the runner itself is serial). Group wall time is 62-71 s (median), from 327.1 s; CPU is 181-188 s, from 205.5 s.
- The assign launcher tests are four `test_assign_launcher*.py` files (`test_assign_launcher.py`, `_identity`, `_reuse`, `_review`) that share `assign_launcher_test_support.py`. Most tests call the launcher in-process; `test_unreadable_staff_starts_no_worker` runs it as a separate process, because the progress recorder writes its refusal to the process stderr.
- The merge gate test-times fixture writes `build_admission.conf` and `build_folders.conf` into its private config folder.
- The build log index is at `SCHEMA_VERSION = 31`. A database at an older schema rebuilds, and the rebuild reads gate history from the start of each log, also before the saved offset.

**Files:**
- `scripts/direct/test_verify_ssh_targets*.py`, `scripts/direct/verify_ssh_targets_test_support.py` — the SSH target group
- `scripts/direct/test_assign_launcher*.py`, `scripts/direct/assign_launcher_test_support.py` — the assign launcher group
- `scripts/buildlog/index.py`, `scripts/buildlog/test_index.py` — schema 31 and the legacy-schema recovery test

**Gotchas:**
- A test fixture that sets its own `CONF_DIR` breaks each time a unit moves a setting into a new config file.
- CPU comparisons are valid only when the before and after runs go one after the other on an idle host.
- A split of a file that other units edit makes later upstream merges need hand ports: merge origin/builds before each split and keep the split window short.
- The index schema number must stay above the builds branch's number; a clash makes one side skip its rebuild.

### Phase 6 — The simplify-lens and assign-launcher modules run faster  · status: done
**Depends on:** Phase 5

#### As-built

- `test_simplify_lens.py` seeds one git repository per class and copies it for each test. `setUp()` still records `start-run` and `start-phase simplify` for each test, except the ad hoc test, where the assignment makes the phase. Same-load pairs: 204 s to 118 s wall, CPU 117 s to 94 s.
- `assign_launcher_test_support.py` defines `AssignmentExecution = InProcessAssignment | LauncherScript`; `AssignLauncherFixture.launch()` and `successful()` take `execution`. The process tests stay.
- The assign launcher group records its session for each test, as before.

**Files:**
- `scripts/direct/test_simplify_lens.py` — per-class git seed
- `scripts/direct/assign_launcher_test_support.py` — named execution choices
- `scripts/direct/test_assign_launcher.py`, `_identity`, `_reuse`, `_review` — use the execution choices
- `scripts/agents/test_heartbeat.py` — checks the wait helper

**Gotchas:**
- The simplify-lens floor is one real review-launcher run per test (3-6 s); `test_report_validation` takes 25 s for 8 launches.
- On natedev, before and after batches at different times compare host load, not code; measure with same-load pairs.

**Ruled out:**
- A per-class recorder seed for the assign launcher tests (F025): it gained about 4%, so simple wins (showrunner ruling).

### Phase 7 — The fast-track module and the next live slow module run in half their time  · status: done
**Depends on:** none

#### As-built

- `test_fast_track.py` calls the CLI in-process where a test does not check the process boundary, and starts Git directly where no interruption fixture is needed. Same-load pairs (load 40-73): 304 s to 193 s wall, 202 s to 110 s CPU. Half was not reached; the floor is 55 tests at about 3.5 s each of real Git work. The architecture proposal (one injected Git runner in `fast_track.py`) went to the showrunner.
- The Git hang guard (`GIT_HANG_GUARD`) runs Git under `timeout -s KILL`, which moves Git to its own process group and kills that group at the deadline. Since Phase 33 only `test_git_wrappers_stop_a_blocked_hook` installs it; the other wrappers start Git directly in the module's process group.
- `cli_fixture.py` adds the `@process_boundary` mark and `process_boundary_for_case()`. The fixtures that kept one named test as a process now read the mark from the test method.

**Files:**
- `scripts/production/test_fast_track.py` — speed edits and the hang guard
- `scripts/production/cli_fixture.py` — the process-boundary mark
- `scripts/production/merge_checkpoint_test_support.py`, `rename_test_support.py`, `scripts/direct/findings_test_support.py`, `scripts/bevy_upgrade/cli_test_support.py`, `scripts/style/style_plan_test_support.py` — read the mark; one importer test of each marks its process case

**Gotchas:**
- `lib/test_process_group.py` also scans script text held in strings: a group signal there goes through `send_process_group`, from a process outside the target group.

**Ruled out:**
- A per-class seed for `test_crate_run.py`: no gain under the same load (128 s to 126 s).

### Phase 8 — The test history tool starts without the merge gate module  · status: done

#### As-built

- `scripts/production/gate_modules.py` holds `test_module_name`, `discover_test_modules` and the gate refusal error `GateRefused`. Discovery uses `os.walk`, skips `__pycache__`, and sorts on the path parts, so `merge_gate` keeps its module order. `merge_gate.py`, `show.py` and every `test_merge_gate*.py` module import these names from `gate_modules`.
- `show.py` does not import `merge_gate`, so each `/test_times` command starts about 0.4 s faster.
- `index.GATE_TABLES` is the tuple of gate tables, taken from the `TABLES` keys. `show.py` probes them after `index.update()` and `read_only()`. A missing gate table gives one line that ends "run `buildlog reindex`", exit 1. After the probe, a report query error keeps its traceback.
- `index.update()` makes no `meta` root write when the stored root is the same.

**Files:**
- `scripts/production/gate_modules.py`, `scripts/production/merge_gate.py` — discovery and `GateRefused`
- `scripts/test_times/show.py`, `scripts/test_times/test_show.py` — the light import and the missing-table line
- `scripts/buildlog/index.py`, `scripts/buildlog/test_gate_index.py` — `GATE_TABLES` and the no-write update
- `scripts/production/test_merge_gate*.py` — imports from `gate_modules`

**Gotchas:**
- basedpyright reports a name reached through another module's import as private (`reportPrivateLocalImportUsage`). A moved name moves in every importer in the same phase.

### Phase 9 — Memory admission and the disk sweeper read the build log through the locked reader  · status: done

#### As-built

- `memory_admit.anonymous_history_rows(path)` returns `store.locked_rows(path)`. `sweep.build_log_rows`, `sweep.trim_row_recorded` and `sweep.read_sweep_removals` read through `store.locked_rows`. A month file that the rebuild enumerated and then cannot open still fails the rebuild report.
- `memory_admit.py` imports the buildlog modules under `TYPE_CHECKING`, like `sweep.py`; the hand-copied store protocols are gone. `admission_service.py`, `admission_client.py` and their tests import `store` the same way.
- `memory_admit.current_worktree_steps` keeps its own locked read: it needs the handle under the same lock for `os.fstat` and the file marks, and it raises on a partial tail.
- `queue_lines.py` and `queue_view.py` pad through `scripts/lib/terminal_cells.py`; the padding cases are in `test_terminal_cells.py`.

**Files:**
- `scripts/lint/memory_admit.py`, `scripts/lint/sweep.py` and their tests — the locked reads
- `scripts/build_queue/admission_service.py`, `admission_client.py`, `admission_test_support.py`, `queue_lines.py`, `queue_view.py` and their tests
- `scripts/lib/test_terminal_cells.py` — the padding cases

**Gotchas:**
- Reading `cgroup.procs` of a cgroup the kernel is removing gives ENODEV, not `FileNotFoundError`. `reservation_lifetime` catches only `FileNotFoundError`; resources-unit owns the fix.

### Phase 10 — Each schema keeps its own build log index file  · status: done

#### As-built

- The index file is `index-<sha256>.sqlite` in the store root. The hash covers `SCHEMA_VERSION` and every schema statement (tables, columns, indexes), so a tree with another schema opens its own file and rebuilds nothing of a peer's.
- `index.index_path()` names the file in `store.root()`; `index.index_path_in(root)` names it in a given root; `index.read_only_uri(root)` gives the quoted read-only URI. Every reader calls one of these. `store.INDEX_NAME` is gone.
- `index.update()` rebuilds when any `TABLES` name is missing. After each update with a complete current file, `cleanup_unused_indexes` deletes every other index file, its sidecars and its build files (List 2758).
- Only the installed `index.py` that this process loaded writes the index of the live record (`index.may_write`). A checkout copy, or an installed process that started before a new install, builds and updates nothing there. Its gate readers use `index.gate_history_reader`: the current file, else the newest complete file with the same gate tables, else an empty schema.
- `store.locked_rows` reads the bytes under the shared lock, releases it, then decodes and yields the rows.
- A dropped gate table is rebuilt by `update()`. `show.py` keeps the one-line missing-table diagnostic for a table still missing after `update()`.

**Files:**
- `scripts/buildlog/index.py`, `scripts/buildlog/store.py`, `config/buildlog.conf` — file name, rebuild, cleanup, lock span
- `scripts/lint/memory_admit.py`, `scripts/buildlog/width_trial.py`, `scripts/hierarchies/measure.py`, `scripts/test_times/show.py` — readers
- `scripts/buildlog/test_index.py`, `test_gate_index.py`, `test_store.py`, `scripts/test_times/test_show.py` and the tests that build the index path

**Binds later work:**
- No code names `index.sqlite`; a new reader calls `index.index_path()` or `index.index_path_in(root)`.

**Gotchas:**
- `hashlib` and the schema statements add about 2 ms to each CLI start that imports `index`.

**Ruled out:**
- Cost indexes outside the hash: a changed cost index is a schema change and gets its own file.

### Phase 11 — Shared test fixtures skip repeated setup  · status: done
**Depends on:** Phase 6

#### As-built

- No change shipped. Same-load pairs (3 rounds) showed no gain: `test_simplify_lens` 93.2 to 92.7 s wall, `test_nix_env` 3.0 to 2.8 s, `test_nix_env_launches` 4.7 to 4.7 s, `test_review_launcher` 32.2 to 32.5 s.

**Gotchas:**
- The `lib/py` interpreter probe is not a measurable share of these modules. Their cost is git work and subprocess starts.

**Ruled out:**
- Fixture micro-cuts (an interpreter cache seed, a per-class config copy): the gain is noise, and a trimmed config copy needs a hand-kept file list that breaks a future caller.

### Phase 12 — A tool lists the tests that only repeat other tests  · status: done
**Depends on:** none

**Result:** `coverage_overlap.py` on `test_fast_track.py`: 25 of 55 tests known, 9 candidates, 191 s with the collector on (189 s module time). The 30 unknown tests name their cause (a git wrapper script on the test PATH, or Python children with no set). Thread attribution, setup-child liveness and a failed exec moved to Phase 15; Phase 13 waits for it.

#### As-built

- `python3 scripts/test_times/coverage_overlap.py scripts/<folder> <file> [<file> ...]` runs the modules through `unittest` with `sys.monitoring` `LINE` events under its own tool id, one `(path, line)` set for each test. `COVERAGE_OUT=<path>` writes the JSON (tree sha, interpreter, and for each test: id, status, seconds, line count, `child`, covering ids). The table prints through `terminal_cells.print_table` and `seconds`.
- Candidates are decided slowest first against the kept set; two tests that cover each other give one candidate. Unknown tests are never candidates and cover nothing.
- `line_collector.py` holds the `LINE` collector, the path filter and the launch record (audit hook), used by the parent and by each child. `start_child()` owns the child setup. `ActiveTest.finish_processes()` drops a `Popen` with no pid, records exited and pending launches, and releases the `Popen` objects; `stop_test` and `write_child_report` both call it. A thread-local argument identity skips the duplicate `posix_spawn` event.
- `coverage_child/sitecustomize.py` loads `line_collector.start_child()` when `NATEST_COVERAGE_TEST` is set, then always loads the next `sitecustomize` (the Nix `NIX_PYTHONPATH` one).
- The child rule is a count: `unknown: <n> python children, <m> reported` when a Python child wrote no set (this covers `-I`, `-S`, `-E`), `unknown: unverified launch <program>` for a shell, `env` or a non-Python `#!` script. `COVERAGE_LEAF_PROGRAMS` (`git`) launches are verified. A launch that fails to start is no launch.
- The path filter drops test code (`scripts.lib.code_kind.is_test_code`), the runner classes (the files of `CoverageResult.__mro__`) and the collector.
- `module_run.timed_outcomes(result)` is the one outcome rule for `test_times` and the collector. `print_table` and `seconds` moved from `show.py` to `scripts/lib/terminal_cells.py`.
- On `test_fast_track.py`: 25 of 55 known, 9 candidates, 191 s with the collector on (189 s module time). 28 of the unknown tests cite `unverified launch git`: the module puts a non-Python `#!` git wrapper on PATH.

**Files:**
- `scripts/test_times/coverage_overlap.py`, `line_collector.py`, `coverage_child/sitecustomize.py` — the tool
- `scripts/test_times/module_run.py`, `show.py`, `scripts/lib/terminal_cells.py` — the shared outcome rule and table
- `scripts/test_times/test_coverage_overlap.py` — 22 tests, 4 s

**Gotchas:**
- A commit during a simplify review changes git status, and the review fails. Commit nothing while a reviewer runs.
- Each review round found new attribution edges. Thread attribution, setup-child liveness and a failed exec moved to Phase 15 at repair round 3 (hard landing, after an Astra review).

**Ruled out:**
- coverage.py: the Nix Python does not have it (showrunner ruling 2026-11-04).
- Parsing `-I`/`-S`/`-E` flags: the count rule covers them with no parser.

### Phase 13 — The slowest modules lose the tests that only repeat other tests  · status: done
**Depends on:** Phase 12, Phase 7, Phase 14, Phase 15

#### As-built

- No test was removed. Two workers read each candidate's assertions against those of its covering tests. None checked the same result.
- `scripts/direct/test_verify_ssh_targets_routing.py`, `_results.py`, `_retry.py`: 25 tests, 24 unknown (unverified launches of bash, git, rustc, ssh, rsync, ps; forks; one shared thread), 0 candidates.
- `scripts/aws_target/test_deploy.py`: 97 tests, 39 candidates kept, 4 unknown (bash, env launches).
- `scripts/hana_shot/test_hana_shot.py`: 113 tests, 42 candidates kept, 22 unknown (magick launches, shared threads, a thread that outlived its test, an unreported Python child).
- The five modules held back by the showrunner (other units' unlanded branches) were not read.

**Files:**
- none changed; `scripts/test_times/coverage_overlap.py` was run on the five modules above

**Binds later work:**
- Line overlap does not prove a repeat in a process-heavy module. Speed work on the slowest modules targets process starts and fixed waits.
- Speed proposals sent to the showrunner: the hana_shot fixture server stop (0.5 s `serve_forever` poll, upper bound 47.5 s of 74 s); the hana_shot busy-capture deadline (2.7 s); fake AWS process starts in `test_deploy.py` (three tests near 13 s).

**Gotchas:**
- `test_held_local_target_does_not_block_linux_check` fails under the collector: its fixture mocks `subprocess.Popen`, and `line_collector.py` checks `isinstance` against it. Phase 19 owns the fix.

### Phase 14 — `test_times top` ranks only valid runs  · status: done
**Depends on:** none

#### As-built

- `show.py top` counts a module row only when its status is 0, its run is not aborted, its run's checkout is `TOP_CHECKOUT`, and it started within `TOP_MAX_AGE_DAYS`. It keeps the host and `restart = ''` filters. One line under the table names each live module (`discover_test_modules`) that has no counted row. `top` prints in 0.2 s on the live index.
- Each gate run record stores `slow_test_s` and `tests_run`. `gate_record.module_runs(executions, slow_test_s)` takes the threshold; `merge_gate.record_gate_run` reads `gate_record.slow_test_s()` once, inside its `try`, and passes it in. The build log index has both columns in `gate_runs`; an old record reads them as null.
- `show.py suites` prints `tests run`. A test row that is not kept reads `not kept (faster than <slow_test_s> s or did not run)`: a record does not list the tests that ran.

**Files:**
- `scripts/test_times/show.py`, `config/test_times.conf` — ranking filters, the unmeasured line, `TOP_CHECKOUT`, `TOP_MAX_AGE_DAYS`, and `COVERAGE_LEAF_PROGRAMS` for Phase 12
- `scripts/test_times/gate_record.py`, `scripts/buildlog/index.py`, `scripts/production/merge_gate.py` (owner: sdlc devtools-unit) — the two run fields
- `scripts/test_times/test_show.py`, `test_gate_record.py`, `gate_record_test_support.py`, `scripts/buildlog/test_gate_index.py`, `test_index.py` — tests

**Gotchas:**
- A file in the `files` list of two open phases blocks the edit hook. Give each file to one phase when the plan is written.

### Phase 15 — The coverage tool checks which children and threads are alive at each test boundary  · status: done
**Depends on:** Phase 12

#### As-built

- `line_collector.py` keeps each launch's `Popen`, launch kind, owner test and launching thread, and records constructor success explicitly. At each test start and stop it polls the children it holds.
- `coverage_overlap.py` marks a test unknown and names the cause:
  - `child outlived its test`: a test's child is alive at its stop; each later test that starts while it lives is also unknown.
  - `shared child`: a setup Python child is alive at a test's start.
  - `shared thread`: a thread alive at a test's start runs a measured line, or a child is launched from a thread other than the runner thread.
  - `thread outlived its test`: a thread the test started is alive at its stop.
  - `unverified launch git`: a launch with no `Popen` and no set.
- LINE events stay on while thread attribution is needed. A shared thread's line never goes into a test's set.
- An exec writes the set apart from the collector stop. A successful exec keeps the pre-exec set as its own report; a failed exec keeps collection on.
- Acceptance on `test_fast_track.py`: 25 of 55 tests known, 9 candidates. Collector run 229.3 s against 215.2 s plain (ratio 1.07).

**Files:**
- `scripts/test_times/line_collector.py`, `scripts/test_times/coverage_overlap.py` — liveness, threads, exec report
- `scripts/test_times/test_coverage_overlap.py` — tests

**Binds later work:**
- An unknown test is never a removal candidate.

**Gotchas:**
- 28 of 55 `test_fast_track.py` tests stay unknown through `unverified launch git`.
- The checkpoint also carries the Phase 17 fixture repair: `test_target_report.py` and `test_show.py` write a private `buildlog.conf`, which `update()` reads.

### Phase 16 — `/test_times top` ranks the slow tests of the calling session's repository  · status: done
**Depends on:** none

#### As-built

- `show.py top` with no `--repo` takes the root from `treekey.worktree`, then the identity from `repository.repository_key`. The ~/.claude repository keeps the gate module view. Any other repository ranks its nextest tests for one host (`--host`, default `store.host_name()`).
- Rank: one row per `binary` and `test`, keyed `(not passed, -median, binary, test)`. A test with no recorded duration shows `DurationNotRecorded`. The heading names the repository, the host and the threshold.
- `parse.py` reads `NEXTEST_SLOW_TEST_S` (1.0) from `config/test_times.conf` through `nextest_slow_test_s()`.
- `index.py`: the step owns the identity. `tests.repo_identity`, `tests_step` and `tests_repository_history` are gone. `steps.identity_derived` marks a derived identity. `resolve_mac_repositories(connection, touched_calls)` runs one `UPDATE ... INDEXED BY steps_call` for the calls that the update read: it takes the identity of a recorded step of the same call and `repo_path`, else of the call's `ssh_attempts` row. `open_for_update` recreates missing indexes; `update_in(root)` and `update_lock_in(root)` serve a scratch root.
- `width_trial.report` builds a missing index through `update_in`.
- Measured: a 1,939-test hana log keeps 606 rows; `test_results` 11.0 ms plus 7.2 ms insert per step. One Mac step update 33 ms, resolver 0.30 ms. Warm hana top 0.25 s on 1.8 M rows (was 1.6 s). Importing `record` costs 49.7 ms cold in `show.py`.

**Files:**
- `scripts/test_times/show.py`, `scripts/test_times/test_show.py` — scope, host and ranking
- `scripts/buildlog/index.py`, `scripts/buildlog/test_index.py` — derived identity, query indexes
- `scripts/buildlog/parse.py`, `scripts/buildlog/test_parse.py` — the threshold read
- `scripts/buildlog/width_trial.py`, `scripts/buildlog/test_width_trial.py` — missing index build
- `config/test_times.conf`, `config/README.md`, `commands/test_times.md` — key and docs

**Binds later work:**
- Keep the derived-identity rule for old rows. A step with a recorded identity has `identity_derived = 0`, and the resolver never changes it.
- A query that looks up steps by call uses `INDEXED BY steps_call`.

**Gotchas:**
- A correlated identity lookup per call planned through `steps_host_started` and held the live `index.lock` for 5 s and more. The resolver now reads only touched calls.

### Phase 17 — The build log keeps only the index files that a checkout used in the last day  · status: done

#### As-built

- `cleanup_unused_indexes(root, current, settings)` runs at the end of each `update()`, under `update_lock()`. It deletes the legacy `index.sqlite` (`LEGACY_INDEX_NAME`) at any age, and each other `index-<hash>.sqlite` whose `max(st_atime, st_mtime)` is older than `INDEX_UNUSED_DAYS` (2). The current file always stays.
- `update()` reads `config/buildlog.conf` once and sets the current file's mtime when it is older than `INDEX_TOUCH_MINUTES` (60).
- `remove_index(path)` deletes the `INDEX_SIDECAR_SUFFIXES` files (`-journal`, `-wal`, `-shm`) first and the main file last. Cleanup, `reindex()` and `open_for_update()` use it. Cleanup also deletes orphan sidecars, so the next `update()` finishes an interrupted removal.
- A removed file costs its next reader one rebuild. Report commands rebuild through `update()`; memory admission uses its fallback while the index is absent.

**Files:**
- `scripts/buildlog/index.py` — `remove_index`, `INDEX_SIDECAR_SUFFIXES`, `LEGACY_INDEX_NAME`, cleanup, the hourly stamp
- `config/buildlog.conf` — `INDEX_UNUSED_DAYS=2`, `INDEX_TOUCH_MINUTES=60`
- `scripts/buildlog/test_index.py` — cleanup, sidecar, legacy, age and stamp tests

**Binds later work:**
- A change to `index.py` keeps `remove_index()`, `LEGACY_INDEX_NAME`, the `settings` argument of `cleanup_unused_indexes`, and the hourly stamp in `update()`.

**Gotchas:**
- Read-only paths (`index.read_only()`, the four `read_only_uri()` connects in `scripts/lint/memory_admit.py`) never stamp mtime, and relatime moves atime at most once a day. Keep `INDEX_UNUSED_DAYS` at 2 or more and `INDEX_TOUCH_MINUTES` well below it.
- One full rebuild costs 61 s wall, 43 s CPU, 1.0 GB peak memory and a 1.5 GB file (natedev, 2026-11-04).
- A live `show.py top` can hold `index.lock` for a long time; a test or acceptance run uses a scratch `BUILDLOG_DIR` and a timeout.

**Ruled out:**
- A 1-day window: a checkout that only reads its index could lose a file it uses each hour.

### Phase 18 — Mac and Linux mirror steps record the repository identity that natedev sends  · status: done
**Depends on:** Phase 16

#### As-built

- natedev sends `KnownRepository.key` (from `repository_identity`) to each mirror step as `BUILDLOG_REPO_IDENTITY`. An empty key is not sent. Phase 22 stores the value in the step row; until then nothing reads it.
- Mac: `remote_test_command` builds a `repo_identity` local in the shape of `sent_tree`, and puts it before `BUILDLOG_CALL_ID`, so `BUILDLOG_SENT_TREE_KEY` stays right after the call id.
- Linux: `linux_runner.command_script` takes a required `repo_identity` and adds `--repo-identity` only when it is not empty. `run` and `execute_slot` take it with a `''` default and add it to the step `environment` beside `BUILDLOG_SENT_TREE_KEY`.
- The record side (items 2-7 of the first Work Order) moved to Phase 22.

**Files:**
- `scripts/mac_test/offload.py`, `scripts/mac_test/linux_runner.py` — send the key (verify-unit's files)
- `scripts/mac_test/test_offload.py`, `scripts/mac_test/test_linux_runner.py` — the Mac command and Linux command and environment tests, with and without a key

**Gotchas:**
- `test_offload_lifecycle.py` checks that `BUILDLOG_SENT_TREE_KEY` is the word right after `BUILDLOG_CALL_ID`. Put a new Mac assignment before the call id.
- verify-unit's unlanded `verify-remake-1-24` also changes `remote_test_command`. This unit does the one-line merge resolve when it lands.

### Phase 19 — The coverage tool runs under a mocked `subprocess.Popen` and its git child test passes at high load  · status: done
**Depends on:** none

#### As-built

- `line_collector.py` keeps `POPEN_CLASS = subprocess.Popen` at import, beside `POPEN_INIT`. `stack_popen` and the audit hook check `isinstance` against it, so a fixture that replaces `subprocess.Popen` with a mock collects with no error. `test_verify_ssh_targets_routing.py` runs all 13 tests under the collector.
- The flaky git test was not a collector defect. Both tests stay known; candidate selection takes the slower of two tests with equal coverage, so the candidate reverses when git is slower. `test_git_child_keeps_coverage_known` asserts the slower row as the candidate, covered by the faster one. A deterministic `select_candidates` test checks both duration orders. The git test passed 25 of 25 repeats at load about 66.
- `coverage_overlap.py`: `load_suite` reads the new `TestLoader.errors` after each selected module's discovery and raises `ModuleImportsFailed`. `main` prints `coverage overlap: <file> does not import: <last error line>` for each failed module to stderr, prints no table and no summary, runs no test, and returns 2.

**Files:**
- `scripts/test_times/line_collector.py` — the Popen class kept at import
- `scripts/test_times/coverage_overlap.py` — the import-failure line and exit 2
- `scripts/test_times/test_coverage_overlap.py` — the mocked Popen, both-order and import-failure tests

**Binds later work:**
- Read a process class at import, never at call time: a fixture can replace it.

### Phase 20 — The hana_shot test module stops its fixture servers at once  · status: done
**Depends on:** none

#### As-built

- `FixtureServer` (a `ThreadingHTTPServer`) serves until a `stopping` event is set. `shutdown` sets the event, opens one wake connection, and waits for the loop to finish, with `TEST_HANG_GUARD_SECS` as the limit. `HanaShotTest.setUp` and `restart_fake_listener` use `FixtureServer.serve` in place of `serve_forever`, so no stop waits for the 0.5 s poll interval.
- `test_screenshot_busy_past_the_resend_limit_fails` gets `resend_seconds=0.05` through the `BuildLogIsolatedTest` fixture config. `hana_shot.py` is unchanged.
- All 113 tests and their assertions stay. Same-load pair medians (3 rounds, load 28-37): wall 62.3 s to 20.9 s, CPU 17.3 s to 19.3 s. In single runs the event stop (30.5 s) beat a short poll interval (32.8 s).

**Files:**
- `scripts/hana_shot/test_hana_shot.py` — the fixture stop and the private resend deadline (the hana_shot owner's file; fixtures only)

**Gotchas:**
- `serve_forever` pays its poll interval on each `shutdown()`. A fixture that starts a server for each test pays it for each test.

### Phase 21 — The merge gate fails a test module that starts the real `send.py`  · status: done
**Depends on:** none

#### As-built

- Phase 26 replaced the audit hook with a guard at the `send.py` entry. The hook bullets below are history.
- `scripts/message/session_send_test_support.py` holds the audit hook `_forbid_sender`, `RealSenderForbidden(AssertionError)`, the state `sender_violation: NoSenderViolation | RealSenderRefused(test_id)` and `requesting_test()`. `forbid_real_sender()` installs the hook once.
- The hook reads the process-start audit events `subprocess.Popen`, `os.posix_spawn`, `os.exec`, `os.spawn` and `os.system`. It checks each value whole and after `shlex.split`, resolves a relative path against the child `cwd`, and compares it with the real `send.py`. It records the first refusal, with the test that asked, before it raises. A test that catches the exception does not clear the state.
- The only installs are the per-module `setUpModule` installs, which the scan test in `test_session_send.py` enforces.
- `scripts/test_times/module_run.py` `main()` installs no hook. After `unittest.main`, when `scripts.message.session_send_test_support` is loaded and its state is `RealSenderRefused`, it prints `<pattern>: started the real scripts/message/send.py` to stderr and exits 1.
- `test_sweep.py` same-load pair medians: 29.5 s before, 29.8 s after (noise at load 48).

**Files:**
- `scripts/message/session_send_test_support.py` — the guard, its exception and its state
- `scripts/test_times/module_run.py` — reads the guard state after a module
- `scripts/message/test_session_send.py` — child probes for each process-start form and the scan test
- `scripts/test_times/test_module_run.py` — uncaught, caught, expected-failure and fake-sender fixture modules

**Binds later work:**
- Test-only code lives in a `*_test_support.py` or `test_*.py` file. The line collector counts every other `scripts/` file as production code.

**Gotchas:**
- On Linux, `subprocess.Popen` emits a nested `os.posix_spawn` event. A probe's own safety hook must allow the fake sender on both events.

**Ruled out:**
- A check inside `session_send_argv`: about 20 modules build their own `send.py` path.
- A production-named guard module: it adds guard lines to coverage records.

### Phase 22 — Mirror step rows store the sent repository identity, and `show.py` loads a light repository module  · status: done
**Depends on:** Phase 18, Phase 23

#### As-built

- `record.step()` records the `BUILDLOG_REPO_IDENTITY` value for a `verify-mac` or `verify-linux` step whose local key is `store.UNKNOWN_IDENTITY`. `sent_repository_identity()` reads it stripped and returns `SentRepositoryIdentity(value) | NoSentRepositoryIdentity`. A known local key wins, and an ordinary caller ignores a sent value. A recorded identity has `identity_derived = 0`; old `unknown` rows keep the Phase 16 index rule.
- `scripts/buildlog/repository.py` imports only the standard library and `store`. It holds `GIT_TIMEOUT_S`, `output(args, cwd, timeout)`, `remote_identity(remote, directory)` and `repository_key(directory)`. `record.py` imports these names, so `record.remote_identity` still works for `memory_admit.py`. `recorded_repository_key` is deleted; `step()` checks for an empty argv and calls `repository_key`.
- `scripts/test_times/show.py` imports `repository` in place of `record`. The cold start of `show.py top` fell from 184.8 ms to 126.9 ms (median of 5 same-load pairs, a prepared index). The index build is 15.5 ms.
- `parse.py` and `record.sync_config` import `scripts.lib.conf`, so one step process loads `conf.py` once.
- `scripts/build_queue/admission_code.py` lists `buildlog/repository.py` after `buildlog/record.py` (showrunner, 2026-11-05).
- The Mac records the sent identity only after the normal main promotion.

**Files:**
- `scripts/buildlog/repository.py` — the light repository key module
- `scripts/buildlog/record.py` — the sent identity reader and the mirror rule (report-unit's file)
- `scripts/buildlog/parse.py` — one `conf` import name (report-unit's file)
- `scripts/test_times/show.py` — imports the light module
- `scripts/build_queue/admission_code.py` — lists the light module (queue-unit's file)
- `scripts/buildlog/test_record.py`, `scripts/buildlog/test_parse.py`, `scripts/buildlog/test_step_row.py`, `scripts/test_times/test_show.py` — the tests

**Binds later work:**
- A caller of the repository key uses `repository.repository_key(directory)`. report Phase 24's `offload.py` and `memory_admit.git_identity` callers switch to it when they land.
- A test that stops the git call patches `repository.output`; patching `record.output` no longer reaches the key lookup.

**Gotchas:**
- A gate clone must commit a new file before the gate: the aws_target box replica copies only `git ls-files`.

### Phase 23 — `test_show.py` passes in a checkout with no origin  · status: done
**Depends on:** none

#### As-built

- `test_show.py` read the real checkout's origin at import (`TOOL_IDENTITY`), so a clone with no origin gave 10 failures: `show.py` `main()` picks the module view when `--repo` has the identity of `show.TOOL_REPOSITORY`.
- `setUp` patches `show.TOOL_REPOSITORY` to the fixture repository `self.repo`, and computes `self.tool_identity` from it. `TOOL_IDENTITY` and the `remote set-url` call are gone. No production file changed; every test and assertion stays.
- 24 tests green in a checkout with an origin and in a `copies.py` clone with its origin removed.

**Files:**
- `scripts/test_times/test_show.py` — the fixture tool repository

**Binds later work:**
- A test reads no identity from the real checkout. Patch `show.TOOL_REPOSITORY` to a fixture repository.

### Phase 24 — `test_verify_ssh_targets_routing.py` runs in half its time  · status: done

#### As-built

- `build_targets.py platform` answers from `target_config` before any coordination import (`targets`, `build_hold`, the admission service, `roster`, `memory_admit`, `offload`). One start takes 0.094 s in place of 1.05 s, and `verify.sh` `target_platform` pays the lower cost on each call. The other commands import the coordination modules as before, and every module-level name that tests import from `build_targets` stays.
- `target_config.require_target_name(target)` holds the SSH target name check. `ssh_target_state_directory` and `configured_ssh_target` call it, and `eligibility.configured_ssh_target` delegates to `target_config`. The "unknown SSH target" message and its precedence are unchanged.
- Same-load pairs: the module drops from 117.6 s to 81.6 s (-31%). The floor is the Python start-up of `eligible` (24 runs) and `reserve` (11 runs). Both import `build_hold`, which imports `admission_service` and `memory_admit` at once (`build_hold.py:40-46`); `build_targets.py` and `targets.py:21` import `build_hold` directly.

**Files:**
- `scripts/build_targets/build_targets.py` — the light `platform` route before the coordination imports
- `scripts/build_targets/target_config.py` — `require_target_name`, `configured_ssh_target`
- `scripts/mac_test/eligibility.py` — `configured_ssh_target` delegates to `target_config`

**Gotchas:**
- A cut at `sweep.py` alone does not remove `memory_admit` from `eligible`, `reserve`, `register-local`, `wait-local` or `check-local`; the cut is the module-level `admission_service` import in `build_hold.py` (owner resources; queue-unit takes it after the `build_hold.py` freeze, measured 9.6 s here).

**Ruled out:**
- Import tests for `platform`, `eligible` and `reserve` (user rule 2026-11-05: a new check goes to the user first, with a reason).
- A warm command server in the fixture: it tests a different process boundary than production uses.
- A git identity cache in the fixture and changes to the shared cleanup scans: each costs less than 6 s.

### Phase 25 — The merge gate runs the `module_run.py` of the tree it tests  · status: done
**Depends on:** none

#### As-built

- `scripts/production/merge_gate.py` `module_runner(repo)` returns `<checkout>/scripts/test_times/module_run.py`. `run_suites` calls it once after discovery, and every test job starts that runner. The unit gate, `--tests-only` and `--nightly` (its prepared clone) all pass the tested checkout.
- A checkout with no runner refuses the gate with `REFUSED: test runner not found: <path>`, before any ledger row, admission or temporary folder. There is no fallback to the installed copy.
- `module_run.py` puts the cwd first on `sys.path`, and the gate starts each job in the checkout, so a job imports only the tested tree. This ended the nightly red at main 72539dc10, where the installed runner read guard state that the older tree lacked.
- Checks: the older tree's `test_session_send.py` and `test_disk.py` pass through the new job form; the branch's own gate on this phase plus builds 56ca7bc7a was green (1131 s, full suite).

**Files:**
- `scripts/production/merge_gate.py` — `module_runner` and the refusal
- `scripts/production/merge_gate_test_support.py` — `MergeGateFixture.build_fixture` commits the real runner into each fixture checkout
- `scripts/production/test_merge_gate_suites.py` — the checkout-runner test and the refusal test

**Binds later work:**
- A change to `module_run.py` takes effect for the tree that carries it; the installed copy no longer runs another tree's tests.

### Phase 26 — The sender guard also stops `send.py` started from its own folder or as a module  · status: done
**Depends on:** Phase 25

#### As-built

- `scripts/message/send.py` `main()` starts with the guard: when `TEST_SENDER_GUARD` is set, it writes the marker file that the variable names, prints `REFUSED: real scripts/message/send.py is forbidden in tests` and returns 1. This covers every start path: a direct path, `cd scripts/message && python send.py`, `python -m scripts.message.send`, a shell, `os.system`, `os.posix_spawn` and grandchildren.
- `scripts/message/session_send_test_support.py` `forbid_real_sender()` sets the variable in `os.environ` when it is not set (children inherit it), with a temporary marker path that `atexit` removes. It keeps the path once in `refusal_marker: SenderGuardNotInstalled | SenderRefusalMarker(path)`, so a test that clears `os.environ` does not lose it. The Phase 21 audit hook, `RealSenderForbidden` and `sender_violation` are deleted.
- `scripts/test_times/module_run.py` reads `refusal_marker` after `unittest.main`. When the marker file exists, it prints `<pattern>: started the real scripts/message/send.py` to stderr and exits 1.
- Known limit (showrunner, 2026-11-05): a wrapper that strips the variable on purpose (`env -i`, `env -u`, an explicit `env=`) is not guarded. The guard stops test accidents only.
- Checks: the probes for each start path and the cleared-environment test are green; the gate on this phase plus builds was green (1395 s, full suite).

**Files:**
- `scripts/message/send.py` — the guard at the top of `main()`
- `scripts/message/session_send_test_support.py` — sets the variable and keeps the marker path
- `scripts/message/test_session_send.py` — probes for each start path, the caught-refusal test and the install scan test
- `scripts/test_times/module_run.py` — reads the marker after a module
- `scripts/test_times/test_module_run.py` — fixture modules, the cleared-environment test

**Binds later work:**
- Only the modules that call `forbid_real_sender()` are guarded. The next-items backlog holds the proposal that the runner guards every module.
- A change to `send.py` keeps the guard as the first statement of `main()`.

### Phase 27 — `test_merge_gate_ledger.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- Closed with no code on 2026-11-06. Queue's Phase 13 start-spacing fix removed the module's 110 s of admission waits. The gate median fell from 121.3 s to 23.2 s, at 16.9 CPU s, rank 130 by wall time. The CPU rank does not call it.

**Binds later work:** `merge_gate.py` could wake on child exit in place of 0.05 s polls: at most 3.7 s here; owner sdlc devtools-unit. Nothing starts it.

### Phase 28 — The build log isolation test checks every module in parallel  · status: done
**Depends on:** none

#### As-built

- `scripts/buildlog/test_index.py` `LogIsolationTests.test_each_module_uses_a_temporary_log` submits one future for each `scripts/buildlog/test_*.py` module to a `ThreadPoolExecutor` with `ISOLATION_IMPORT_WORKERS = 8`. It reads each result inside that module's `subTest`, so a start error fails only that module, with its name.
- Each module keeps its own Python process, the same command, the environment without `BUILDLOG_DIR`, the same cwd and both checks. One process for all modules is not correct: the first module's `BUILDLOG_DIR` and `store` state stay set.
- Same-load pairs (median of 3): `test_index.py` 26.0 s -> 5.8 s wall, 24.3 -> 26.8 CPU s. The gate on this phase plus builds was green.

**Files:**
- `scripts/buildlog/test_index.py` — the parallel starts in `LogIsolationTests` (report-unit's file)

**Binds later work:**
- A test loop that runs work in parallel reads each result inside its own `subTest`.

### Phase 29 — `test_mac_run.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- `scripts/production/test_mac_run.py` command stubs are zsh scripts in place of a new Python interpreter for each command. They write NUL-separated fields (arguments, labels, stdin), and `events()` reads them as bytes with no newline conversion, into the same `CommandEvent` rows. The held build keeps a Python process with `signal.pause()`.
- The private production config holds two examples (one with an optional feature, one without) in place of nine; both argument forms stay covered.
- The readiness wait uses the shared `wait_for_file` on the published `build-started` file in place of a 0.01 s poll.
- All 17 tests and their bodies are the same. Same-load pairs at load 40 (median of 3): 55.5 s -> 40.5 s wall, 49.8 -> 37.2 CPU s. The gate on this phase plus builds was green.
- Floor: `mac_run.sh` `config_value()` starts `python3 conf.py get` once for each key (339 starts, 23.5 s of a 49.5 s traced run); claim and release in `mac_test.py` take 19.3 s in 35 starts. The proposal is in the next-items file.

**Files:**
- `scripts/production/test_mac_run.py` — zsh stubs, two config examples, the readiness wait

**Binds later work:**
- A fixture log that holds raw arguments is read as bytes.

### Phase 30 — `mac_run.sh` reads its settings with no process for each key  · status: done
**Depends on:** Phase 29

#### As-built

- `scripts/production/mac_run.sh` sources `scripts/lib/conf.sh` once and reads its 18 keys (17 `production`, one `mac_test`) with `conf_value` in place of a `python3 conf.py get` start for each key. Keys, read order and `|| exit 2` paths are the same.
- `scripts/lib/conf.sh` runs under bash 3.2 and zsh. Under zsh it finds its folder with `${(%):-%x}`. It reads the kernel host name once when sourced (`/proc/sys/kernel/hostname`, else one `uname -n`) and ignores inherited `HOSTNAME` and `HOST`. It removes one final CR from a line and gives any line with another CR to `conf.py`, which splits lines with `str.splitlines()`. A key with a `# range:` limit (`mac_test.connect_timeout_s`) still goes to Python.
- `scripts/lib/test_conf_sh.py` runs every reader check under bash and under zsh (`ZshShellConfTests`), plus tests for an inherited host name, CR-only lines and CRLF lines.
- Per real mac_run: config reads 0.712 s -> 0.077 s (median), Python starts 18 -> 1. Same-load pairs of `test_mac_run.py` at load 20-26 (median of 3): 34.6 s -> 20.5 s wall, 33.6 -> 19.9 CPU s. The gate on this phase plus builds was green.
- The `mac_test.py` claim and release import profile went to the next-items file; the code change there is split between natest (after Phase 24) and resources.

**Files:**
- `scripts/production/mac_run.sh` — one `conf.sh` source; `conf_value` for each read
- `scripts/lib/conf.sh` — zsh support, host name at source time, CR delegation
- `scripts/lib/test_conf_sh.py` — bash and zsh runs of the reader checks

**Binds later work:**
- A shell reader of config gives the same value and exit as `conf.py get`, or gives the read to `conf.py`.
- `review.sh`, `implement.sh` and `mac_run.sh` source `conf.sh`; a change to it runs their tests.

### Phase 31 — `test_verify_lint_judgment.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- `test_compile_errors_and_unknown_101_repair_and_return_final_judgment` runs each of its 5 compile diagnostics once, with the final status alternating 0, 101, 0, 101, 0, so each diagnostic and each status stays checked. Test names and assertions are the same.
- `test_verify_build_key.py` uses the fixture's one admission service lookup; the second lookup and its import are gone.
- Same-load pairs (median of 3): 237.4 s -> 198.6 s wall, 180.9 -> 148.5 CPU s; `test_verify_build_key.py` 4.0 -> 3.9 s. The gate on this phase plus builds was green.
- Floor: the production route takes 3.1 s per `verify.sh lint` run with no repair and 5.2 s with repair: Python starts for step-record writes (`verify.sh`) and admission clients (`scripts/lint/memory_gate.sh`), plus about 2.0 s of admission start spacing for each later run in one test. Half time (107.5 s) is under that floor. The repair decision has no callable home (`verify.sh:3711-3714`), so the status tables stay end-to-end runs.

**Files:**
- `scripts/direct/test_verify_lint_judgment.py` — the compile-error diagonal
- `scripts/direct/test_verify_build_key.py` — one admission lookup

**Binds later work:**
- A verify or merge-gate fixture does not advance the admission clock by hand; queue-unit fixes the start spacing in `scripts/build_queue/admission_test_support.py`.

**Ruled out:**
- A manual `allow_next_start()` advance in the verify fixtures: a workaround for the spacing (showrunner ruling).

### Phase 32 — `smoke_launch.sh` reads its settings with no process for each key  · status: done
**Depends on:** none

#### As-built

- `scripts/production/smoke_launch.sh` sources `scripts/lib/conf.sh` and reads its 9 settings with no Python start for each key. Each read keeps its key, order, variable name and exit. `user_zone.py` and `process_group.py` still start as before.
- `conf.sh` gives a read it cannot answer to `conf.py` through the `py` launcher in the same folder, held in one global `_CONF_LIB` (`.` for a bare file name). `py` honors `CLAUDE_PYTHON` and finds Python 3.12 or newer.
- `py_floor_test_support.seed_interpreter_cache(cache_home, interpreter=sys.executable)` writes the interpreter cache that `py` reads. `test_conf_sh.py` and 8 `scripts/direct` fixtures use it.
- Settings read of one real smoke launch (median of 3): 0.770 s -> 0.076 s. `test_smoke_launch.py` same-load pairs: 1.1 s -> 1.1 s. The full gate on this phase plus builds was green.

**Files:**
- `scripts/production/smoke_launch.sh` — one `conf.sh` source for its 9 settings
- `scripts/lib/conf.sh` — shell settings reader; fallback through `py`
- `scripts/lib/py_floor_test_support.py` — `seed_interpreter_cache`
- `scripts/lib/test_conf_sh.py` — fixture with a `bash` link and a seeded cache

**Gotchas:**
- A fixture whose PATH holds only a stub folder needs a `bash` link, because `py` starts with `#!/usr/bin/env bash`. Without a seeded cache, `py` runs the stub once more to check its version.

**Ruled out:**
- Starting `scripts/build_hold/cargo`, the BRP launch hook and `scripts/lint/lint` through `py` in this phase: outside its scope; a next item after the PYTHONPATH item.

### Phase 33 — `test_fast_track.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- `scripts/production/test_fast_track.py` starts no Python watchdog for each Git call. Only `test_git_wrappers_stop_a_blocked_hook` installs `GIT_HANG_GUARD`, which runs Git under `timeout -s KILL`; the other wrappers start Git directly.
- Same-load pairs (3 runs): 168.5 s -> 97.9 s wall, 106.9 s -> 52.9 s CPU. Half time (84.25 s) is not reached. The full gate on this phase plus builds was green.
- Floor at that load (about 101 s): production Git 42.9 s, fast-track CLI children 44.0 s, blocked-hook deadlines 10.0 s, promotion retries 4.0 s. Test Git takes 2.7 s.
- Architecture proposals sent to the showrunner: one injected Git runner in `fast_track.py` (2,937 Git calls, 27.6 s); the repeated `rev-parse` (898), `update-ref` (777) and `cat-file` (283) calls around `fast_track.reconcile`; 403 fetches through the `copies.py` remote refresh.

**Files:**
- `scripts/production/test_fast_track.py` — Git wrappers and the blocked-hook guard

**Gotchas:**
- A bash job-control guard (`set -m`) fails three ways: a hook child that keeps stdout open survives Git, Git cannot read terminal input (SIGTTIN), and a signal exit becomes an ordinary exit code. `timeout -s KILL` has none of these faults.

**Ruled out:**
- Deleting `GIT_HANG_GUARD` and the blocked-hook test (simplify F009): the Work Order keeps every test name, and the test proves the guard stops a blocked hook.

### Phase 34 — Every test module imports from the repo root with no PYTHONPATH  · status: done
**Depends on:** none

#### As-built

- `docs/as-built/herdr-adoption.md:343` runs Mac suites from the clone root as `~/.claude/scripts/lib/py -m unittest discover -s scripts/<suite> -p 'test_*.py'`, with no PYTHONPATH. Proof: the herdr suite in that form with PYTHONPATH unset, 408 tests OK in 89.5 s in a `copies.py` clone.
- Survey (708 modules on 58dbae565): the path form `python3 -m unittest scripts/<folder>/<module>.py` fails on import for 143 modules in 17 folders, because they import siblings by bare name. The gate's form (`discover -s <folder>`) passes for every module. No code runs the path form: `module_run.py`, `fast_track.py` and `coverage_overlap.py` use discover.
- The report unit owns the `PYTHONPATH=scripts/buildlog` Test line at `docs/plans/builds-report.md:76`.
- Next item filed: three `scripts/lib` helpers named `test_*.py` hold no tests (rename proposal, held).

**Files:**
- `docs/as-built/herdr-adoption.md` — the Mac suite command at line 343

**Ruled out:**
- An `__init__.py` in each of the 17 folders that appends its folder to `sys.path` (sdlc, 2026-11-05): the folders then share one bare-name space, and `inventory` (`feature_log`, `shutdown`) and `report` (`buildlog`, `model_study`) clash.
- Qualified imports in every folder: a runtime change in 17 folders of many units.

### Phase 35 — A checkpoint merge writes its unit as the Producer of each change-review row  · status: done
**Depends on:** none

#### As-built

- `merge_checkpoint.Unit` carries a required `staff_id` from `unit_from_row`. `record_changes` and the pre-push read pass it to `change_review.publication_changes(known_producer=...)`, and every row of the merge gets it. Producer no longer depends on the checkpoint subject slug.
- `merge_gate.py` passes `change_review.unit_producer(args.unit)`. It calls `unit_lookup.unit_row`, which reads the whole staff record, for a bare or a `-unit` name. With no row, more than one row or an unreadable staff record, it returns `UNKNOWN_PRODUCER`, and the branch lookup runs, so the gate gains no refusal.
- `publication_changes` reads `_publication_branches`: the merging production's units first, then every other unit on this machine, with live rows before retired rows. A checkpoint on any unit's branch writes that unit's id and its own Production, also when the production document path differs from the staff path. `unit_branches` and its other readers stay scoped.
- The `change_review.py add` command line takes Producer from `--repo`. natedev's rows came out empty because its merge script ran `add` from `/etc/nixos` with no `--repo`; natedev fixed its script. Rows already on the list stay as they are.
- New test `test_unit_merge_with_an_unmatched_slug_writes_the_units_staff_id` fails on the base and passes on the phase. `test_a_successful_publication_notes_an_unregistered_unit_once` became `test_a_merge_keeps_its_units_producer_after_the_staff_row_goes`, because it expected the defect.
- Six more tests pin the wider lookup: an unrelated unit, a different production path, bare and canonical names, duplicate and absent names, a scoped alias, and a live unit over a retired unit on one branch.
- The rows with Production builds and an empty Producer went to the showrunner; the list is unchanged.

**Files:**
- `scripts/production/merge_checkpoint.py`, `scripts/production/change_review.py`, `scripts/production/merge_gate.py` — the fix
- `scripts/production/test_change_review.py`, `scripts/production/test_merge_checkpoint_rerun.py`, `scripts/production/test_waiting.py` — the tests and one fixture

**Gotchas:**
- `merge_gate.py` has no test of its own for an unmatched slug; the showrunner asked for one test, on the merge path.

**Ruled out:**
- A staff snapshot passed from the gate lookup through `publication_changes` in this phase. The merge of builds at 3145e7df3 brought that `record` keyword. `publication_changes` now takes both `record` and `known_producer`, and `merge_checkpoint.py` passes both.

### Phase 36 — A unit's run is a full test, and only a merge is a merge gate  · status: done
**Depends on:** none

#### As-built

- `scripts/production/full_test.py --checkout <tree> [--full]` runs `merge_gate.run_tests_only(args, SuiteMode.FULL_TEST)` and selects affected modules. `merge_gate.py --tests-only` runs all modules under `SuiteMode.MERGE_GATE`; an unswitched caller gets that correct run.
- `run_suites(..., mode=)` carries the mode into the build-queue step, the build-folder prefix, `BUILDLOG_CALLER` and the gate record.
- `config/build_steps.conf` holds the shown names. `scripts/lib/build_steps.py` has `read_step_names` and `StepNames.shown`, `.prose`, `.memory_cap_text`. The step id `full-test` shows as `full test`; `merge-gate` and `build` stay as ids.
- `config/build_folders.conf` has `prefixes.full-test` and `prefixes.suite-module`. `config/build_admission.conf` has `peak_hold_seconds.full-test=180`.
- `gate_record` has required `step`, and `dirty_paths`, `dirty_path_count` for a dirty checkout. `buildlog/index.py` is schema 34 with `step`.
- The queue files, the build-hold enforcer and hook, as-built docs, `docs/direct/write_prompt_contract.md` and the unit plans use the new names.
- Live check: the queue page showed `7▸builds  natest  full test  2 pid 1674416 ██████ 6.0`.
- Phase 48 owns the raw step id in the running and release sentences, the three copies of the suite-runner names, and `build_hold.py:493`.

### Phase 37 — A unit's full test runs under 40% of the test modules  · status: done
**Depends on:** none

#### As-built

- `select_affected` in `scripts/production/affected_modules.py` selects a test module by four rules: the test module changed; the test directly imports a changed Python file; the test names a changed path as a complete token; the test shares a folder with a changed non-test Python source.
- A full run comes only from `--full`, no certified base or a graph error. The nightly-red marker widens only a merge gate. A dirty tree, a rename or a deletion does not mean a full run.
- A unit run prints `affected: N of M modules (base <commit>, <user-zone time>), K changed files` once.
- Measured CPU per unit run: before, 124 runs, mean 6512.54 s, median 6710.86 s; after, 5 runs, mean 2238.07 s, median 2155.40 s. Replay of 104 records at the final code: median 120 modules, 58 runs at or under 40%, mean 2660 to 2716 CPU s, 102 module misses, 15 estimated red merges.
- `CACHE_FORMAT_VERSION` is 2 and `EXTRACTOR_VERSION` is 4. The public names are `extract_facts`, `SourceFacts(imports, tokens)`, `module_dependencies`, `graph_for_files`, `dependency_graph`, `select_affected`, `dirty_paths`, `blob_texts`, `revision_files`, `CertifiedBase`, `NoCertifiedBase`, `AffectedSelection`, `FullSuite` and `GraphError`.

**Files:**
- `scripts/production/affected_modules.py` — selection
- `scripts/production/merge_gate.py`, `scripts/production/gate_modules.py`, `scripts/production/merge_gate_test_support.py` — the unit run and the merge run
- `scripts/production/test_affected_modules.py`, `scripts/production/test_full_test.py`, `scripts/production/test_merge_gate_ledger.py` — tests
- `docs/as-built/merge-gate-and-test-speed.md` — selection rules

**Binds later work:** After one day on builds, count the red merges that a unit full test missed. Report that count against the 104-run estimate of 15 (8 for the wider selection), with both target orders: time, and CPU saved each day. A missed module turns red at the merge, because the merge gate runs all modules.

**Gotchas:** A `git merge` selection on a wide change stays wide: one measured run selected 490 of 716 modules.

**Ruled out:** A pass cache on import closures: upper limit 23.7% CPU, median 69 CPU s per run. The wider selection with filename mentions and a transitive search costs 3572 to 3628 CPU s per run and saves 7 red merges per 104 runs.

### Phase 38 — Three scripts start Python through `scripts/lib/py`  · status: done
**Depends on:** none

#### As-built

- `scripts/build_hold/cargo`, `scripts/hooks/pre-tool-use-brp-launch-gate.sh` and `scripts/lint/lint` start Python through `scripts/lib/py`, with the same arguments, stdin and exit status. Filename-only and symlink starts of these scripts resolve the launcher.
- `scripts/mac_test/test_offload.py` runs the two lint routes with a cargo stub. `test_cargo_wrapper.py` and `test_brp_launch_gate.py` seed the interpreter cache with `seed_interpreter_cache`.
- `pyrightconfig.json` has `"."` in the `scripts/mac_test` extraPaths.

| Route | Machine | Before | After |
| --- | --- | --- | --- |
| BRP launch hook, labelled launch | Mac | `rc=0`, Python Traceback | `rc=0`, one `memory_gate.sh:160` warning |
| BRP launch hook, filename start | Mac | not run | `rc=0`, deny JSON that names `HANA_TEST_PURPOSE` |
| lint_scope | Mac | `rc=0`, `--workspace` | `rc=0`, `--workspace` |
| cargo hold | Linux clone | `rc=1`, the hold message | `rc=1`, the hold message |

### Phase 39 — `test_verify_mac_only.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- No repository change. The phase ended at a measured floor, with every test name and assertion kept.
- Three clean rounds at base f43735e60: median 156.5 s wall, 144.4 CPU s, 17 tests. Load changed during the rounds, so they find the cost and do not measure a gain.
- The 84 `verify.sh` calls take 131.7 s of a 134.7 s traced run (97.8%). The parent spends 3.0 s outside those calls. The module has no large fixed wait: the four wait tests use a stub or a signal.
- Floor: process starts. `build_targets.py` has 366 starts and 51.5 CPU s. `mac_idle.py` has 82 starts and 25.9 CPU s. Both import the coordination stack at start (`build_targets.py:137-153`, `mac_idle.py:25-53`).
- Proposal, sent to the showrunner 2026-11-05: lighter imports for each command in those two files, and fewer starts where read-only queries can share one. Estimate: 54-62 CPU s in this module at a 70-80% cut. The same cause limits Phases 24 and 31.

**Ruled out:**
- Another seed in `verify_mac_offload_test_support.py`: the fixture already builds one seed per class and copies it for each test, and the cost is not there.

### Phase 40 — `style/test_crate_run.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- No repository change. The phase ended at a measured floor, with every test name and assertion kept.
- Three clean rounds at base 58b84efc2: median 257.2 s wall, 67.9 CPU s, 97 tests, at load 45-75. Load changed during the rounds, so they find the cost and do not measure a gain.
- The module has no fixed wait, and repeated setup is at most 31.8 s (9.8%). One diagnostic run records 24,316 process starts and 211 s in `subprocess.run`.
- Floor: production Git work. `copies.refresh_remotes` has 803 calls and 99.7 s (1,606 fetches, 3,212 config writes, 1,606 update-refs). `style/bulk_run.py` and `style/git_process.py` have 10,444 Git calls and 60.9 s. Durable publications have 5,777 fsync calls and 44.4 s.
- Proposal, sent to the showrunner 2026-11-05. It assigned the `copies.py` part as Phase 44. The other parts are estimates and have no owner phase.

**Ruled out:**
- A per-class seed: an earlier phase gained nothing (128 s to 126 s).

### Phase 41 — `build_targets.py` loads only what its command needs  · status: done
**Depends on:** none

#### As-built

- No repository change. The phase ended at a measured floor, and the trial did not land.
- The trial moved about 60 imports inside functions in `build_targets.py`. Its 430 caller tests passed and `basedpyright` was clean.
- Same-load pairs of `test_verify_mac_only.py`, 17 tests, load 60-75: median 212.0 to 207.7 s wall (2%) and 182.9 to 181.1 CPU s (1%). The Phase 39 estimate of 54-62 CPU s was not met. The pair ended the trial, so the real `verify.sh` measure did not run.
- Floor: `platform` already had its early path (246 of 366 starts). `eligible` and `reserve` still load `targets` and `build_hold`, at 345-384 ms per start. `build_hold.py` is frozen, and queue-unit owns its lazy import.

**Ruled out:**
- Function-local imports in `build_targets.py` alone: 1% CPU does not pay for about 60 imports inside functions.
- One start for adjacent `eligible` and `platform` queries in `verify.sh`: about 1.6 CPU s.

### Phase 42 — `mac_idle.py` loads only what its command needs  · status: done
**Depends on:** Phase 41

#### As-built

- `register`, `remove`, `exclude` and `cleared` import only what they use. The heavy coordination chain loads inside the watch functions, and `watch` still needs it. `unit_labels_for` is a module-level function that loads `unit_labels` and keeps the test patch name.
- CPU s per start, 15 paired starts of each command: `register` 0.54 to 0.09, `remove` 0.56 to 0.08, `exclude` 0.56 to 0.08, `cleared` 0.56 to 0.08, `watch` 0.56 to 0.54.
- Same-load pairs of `test_verify_mac_only.py`, 17 tests each: 218.79 s to 185.78 s wall, 183.67 to 150.76 CPU s, 17.9% less.
- One real `verify.sh test` from each tree, cargo-liner `census-test-support`, routed to the Mac: two `mac_idle.py` starts, 1.004 to 0.152 CPU s; all helpers 4.200 to 3.399 CPU s.

**Files:**
- `scripts/buildlog/mac_idle.py` — imports for each command

**Binds later work:** `build_targets.py` starts and the `build_hold` chain in `eligible` and `reserve` now set the `test_verify_mac_only.py` floor (Floors in `builds-natest-next.md`).

**Gotchas:** A run that the Mac cannot take starts no `mac_idle.py` command. A real measure needs a repository that `linux_only.<name>` in `config/mac_test.conf` knows; a clone of one needs `direnv allow`.

**Ruled out:** Plain local imports in place of the `TYPE_CHECKING` branches: they have no measured gain.

### Phase 43 — `direct/test_verify_token_renew.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- `scripts/direct/test_verify_token_renew.py` runs in half its time, with every test name and assertion kept. Same-load pair medians: 145.84 s to 73.76 s wall, 57.93 to 53.42 CPU s.
- The module waits for the first expired second, not for fixed seconds after it. A short `TOKEN_GUARD_ATTEMPTS` and `TOKEN_GUARD_DELAY_MS` config makes `test_busy_board_guard_does_not_stop_memory_wait_renewal` reach status 2 in milliseconds.
- The remaining CPU is 11 real `invoke_verify` calls. Step-record starts are 225 and 19.96 process s; admission and release commands are 44 and 25.17 process s. The showrunner routed these starts to the verify unit and the queue unit.
- Phase 50 owns the write watch and the one inotify binding (Phase 43 F005, F006).

### Phase 44 — `copies.py` does less Git work  · status: done
**Depends on:** none

#### As-built

Each `copies.py` use does less Git work, with the same trees, remote refs and exit status. Three same-time pairs: warm `copies.py run` CPU 0.503 to 0.361 s (28.3%), processes 60 to 30, execs 67 to 33, wall 0.515 to 0.359 s. `style/test_crate_run.py` CPU 71.98 to 63.80 s (11.4%), processes 34,460 to 29,883, execs 36,289 to 31,010, wall 170.56 to 148.40 s. The Git work is a small part of that module now, so it misses the half target; no floor is established.

- `initialize` checks ref tips with `git show-ref --head` in place of `rev-list --objects --all --quiet`: 0.0012 CPU s against 0.307 s. A missing ref tip still exits 128 and sets `replace_git` through `CopyError`.
- `refresh_remotes` reads `git config --local --null --list` and `for-each-ref`, in the source and the tree. It writes config only if the settings differ, and runs `update-ref -d HEAD` and `fetch --prune` only if the refs differ.
- Recovery from missing borrowed objects stays (`test_deleted_borrowed_objects_are_recovered_from_replacement_source`).

**Files:**
- `scripts/copies/copies.py` — the cuts
- `scripts/copies/test_copies.py` — `test_warm_copies_refresh_moved_and_deleted_refs_without_a_new_head`, `test_warm_copies_remove_tracking_refs_after_source_objects_are_pruned`

**Gotchas:** damage below a valid ref tip is no longer scanned at `initialize`. A later Git step reports it through `CopyError`. The showrunner accepted this limit.

**Ruled out:** a half-CPU claim for `style/test_crate_run.py` from this cut alone.

### Phase 45 — `direct/test_verify_lint_cache_versions.py` runs in half its time  · status: done
**Depends on:** none

#### As-built

- No repository change. The phase ended at a measured floor, with every test name and assertion kept.
- Three clean rounds at base 5d459b8bb with the helper trace on: median 135.9 s wall, 94.0 CPU s, 7 tests, load 41-75. Load changed during the rounds, so they find the cost and do not measure a gain.
- The module has no fixed wait, and the fixture already builds one seed per class. Five tests make 29 full `verify.sh lint` calls at 22-34 s per test; two tests call the code in-process and take under 0.2 s.
- Floor: production process starts. `step_record.py` has 486 starts and 23.1 CPU s (about 17 starts per `verify.sh` call), `tree_watch.py` has 155 starts and 7.8 CPU s, and `build_folders.py` has 50 starts and 3.2 CPU s. The trace attributes 40.0 of 94.0 CPU s.
- Proposal, sent to the showrunner 2026-11-05: this module measures verify-unit's step-record reuse item at up to 21.7 CPU s (estimate, 457 of 486 starts).

**Ruled out:**
- Another seed or a removed test: the four named-tool tests each check a different tool, and the fixture has no repeated setup.

### Phase 46 — style test runs do less Git work outside `copies.py`  · status: done
**Depends on:** none

#### As-built

- No repository change. One traced run at 54e560258, load 80-93: 97 tests, 319.0 s wall, 79.5 CPU s; `bulk_run.py` and `git_process.py` make 10,582 Git calls in 69.7 s.
- Most of those calls read mutable state or write. Those stay: `status`, `diff`, `ls-files`, `symbolic-ref`, branch `rev-parse`, and all writes.
- Reads that a cache could cut, as upper bounds: `rev-parse` on object ids 9.4 s, `hash-object` 5.0 s, `ls-tree` 4.6 s, `cat-file --batch` 2.8 s, `check-ref-format` 2.0 s, `require_base` 1.3 s. The sum is 25.2 s (7.9%), and each distinct input still needs its first read, so the real gain is under the 5% bar. A cache for that gain is more code than the gods accept.
- The largest removable lead is outside this phase: `bulk_run.py:1043`, `test_tree`, delegates 1,652 Git calls (24.1 s) to `copies.standing`. Phase 44 owns it.
- Root and common-directory reads (5.6 s upper bound) come from `style_ledger.py`, outside this phase.

### Phase 47 — test runs spend less time forcing writes to disk  · status: done
**Depends on:** none

#### As-built

- No repository change. The merge gate and the full test already run every module with `TMPDIR` under `/dev/shm` (`merge_gate.py:958`, `merge_gate.py:1048`, `roots.gate` in `config/build_folders.conf`), so these runs have no gain left.
- Two rounds of `style/test_crate_run.py` through `module_run.py` at f031f0464, with load 77-89: normal 196.2 and 176.0 s wall, 68.0 and 67.5 CPU s; `TMPDIR` on tmpfs 136.8 and 132.6 s wall, 62.6 and 63.0 CPU s. The tmpfs gain is real (about 29% wall), and the gate has it now.
- Peak tmpfs use of that module: 1508 MiB. The other two planned modules did not run, because the gate fact decides the phase.
- Method correction: `module_run.py` runs on the normal disk, so a paired number includes `fsync` cost that the gate does not pay. The 44.4 s `fsync` cost from Phase 40 does not apply to the gate.

**Ruled out:**
- Moving `module_run.py` to tmpfs as a saving: it times one module for a director, and it is not part of a suite run.

### Phase 48 — The queue's sentences say `full test`, and one file lists the suite runners  · status: done
**Depends on:** Phase 36

#### As-built

- The running, release, bump and Cargo token sentences on `/build:queue` print `names.prose(step)`. `queue_evidence.running_text`, `queue_evidence.release_text` and the `head_facts` line builders take a required `names: StepNames` keyword, so every caller shows at type check.
- `scripts/lib/suite_runners.py` holds `SUITE_RUNNERS`, `SUITE_MODULES` and `starts_suite_runner(target)`, standard library only. `hold_enforcer.py`, `scope_activity.py` and `pre-tool-use-build-hold-guard.py` use it. `scope_activity.py` keeps its own scan of every argument. `admission_code.ADMISSION_CODE_PATHS` lists the file.

**Files:**
- `scripts/build_queue/queue_evidence.py`, `scripts/build_queue/head_facts.py`, `scripts/build_queue/queue_card.py`, `scripts/build_queue/queue_fixture.py` — sentences take names
- `scripts/lib/suite_runners.py` — the one list of suite runners
- `scripts/build_hold/hold_enforcer.py`, `scripts/build_queue/scope_activity.py`, `scripts/hooks/pre-tool-use-build-hold-guard.py`, `scripts/build_queue/admission_code.py` — use the list
- `scripts/build_queue/test_queue_evidence.py`, `test_queue_card.py`, `test_head_facts.py`, `test_build_queue.py`, `test_admission_protocol.py`, `scripts/lint/test_memory_admit.py` (owner resources) — tests

**Binds later work:** `build_hold.py:493` uses `SUITE_RUNNERS` in a small follow-up when natedev messaging's hold ends. On the tip after queue lands, `memory_cap_text` has no article and no step set, and `config/build_steps.conf` has no `names.full-test`.

**Gotchas:** The hook starts on every Bash call, so `suite_runners.py` imports only the standard library.

**Ruled out:** Moving the hook's import saves 0.25 ms next to 20 ms of start. The admission client wait notice keeps the raw step, because no user reads it.

### Phase 49 — Every shell script starts Python through `scripts/lib/py`  · status: done
**Depends on:** Phase 36

#### As-built

- Every shell script and shell test starts Python through the adjacent `scripts/lib/py`, so a Mac with Apple's Python 3.9 first on PATH starts the right interpreter. Arguments, stdin and exit status of each start stay the same.
- `board.sh` resolves its folder with `readlink -f`, so a filename-only start and a symlink start find the launcher. `memory_gate.sh` holds the launcher path in `BUILDLOG_MEM_PY`, so a relative source survives a directory change, and it has no bare-Python fallback.
- `direct/verify.sh` and `rust_style/load-rust-style.sh` keep `export CLAUDE_PYTHON="${CLAUDE_PYTHON:-python3}"`. That line names a default value and starts nothing.
- The launcher adds about 4 ms to each start (200 random-order pairs of `statusline.sh`, load 54-59: median pair difference 4.09 ms). The two `readlink` and `dirname` starts in `board.sh` add about 4.7 ms to each call.

**Files:**
- `scripts/berth_fix/capture.sh`, `scripts/berth_fix/launch.sh`, `scripts/bevy_migration_plan/bevy_migration_count_pattern.sh`, `scripts/direct/board.sh`, `scripts/lint/memory_gate.sh`, `scripts/production/mac_run.sh`, `scripts/statusline/statusline.sh` — start Python through the launcher
- `scripts/agents/test_agent_exec.sh`, `scripts/agents/test_launcher_tasks.sh`, `scripts/lib/test_models_registry.sh` — shell tests start Python through the launcher
- `scripts/production/test_mac_run.py`, `scripts/statusline/test_statusline.py`, `scripts/lint/test_memory_gate_wait.py`, `scripts/build_hold/test_hold_shortcut.py`, `scripts/direct/verify_lint_scope_test_support.py` — fixtures carry the launcher, a seeded interpreter cache or the tools it needs

**Binds later work:** A fixture that copies a script also needs `scripts/lib/py` and `seed_interpreter_cache`. A narrow-PATH fixture that starts `board.sh` needs `readlink`.

**Gotchas:** Without `readlink`, `BOARD_DIR` becomes `.`, and the board request fails and retries for 60 s.

**Ruled out:** Starting the `CLAUDE_PYTHON` default through the launcher: the launcher must never receive its own path as `CLAUDE_PYTHON`. A ban check, by the showrunner's word and the user's rule against unasked checks.

### Phase 50 — One shared wait watches writes, and one file binds inotify  · status: done
**Depends on:** Phase 43

#### As-built

- `scripts/lib/inotify.py` is the one inotify binding. It holds `IN_MODIFY` and `read_events(descriptor)`, which does one read; `events` loops on it.
- `LocalReleaseEvents` and `local_release_waiter` in `scripts/lib/release_waiter.py` take `mask`. The default `RELEASE_CHANGES` equals `0xFC8`, written with named constants. `LocalReleaseEvents.wait` uses `read_events` and returns when something changed or the deadline passes.
- `wait_until(..., watch_writes=False)` is the one wait that can watch writes. `VerifyTokenWaitFixture.wait_for_output` is one `wait_until(..., watch_writes=True)` call, then the `assertIn`. The raw-mask patches are gone.
- `verify_hold_wait_test_support.py` catches only `FileNotFoundError` around `add_watch`.
- Tests: `test_fixture_releases_a_call_when_a_scanned_directory_disappears`, `ReleaseDeadlineTests.test_wait_returns_by_its_deadline_when_irrelevant_events_never_stop`, and the live-writer test.
- Same-load pairs show no speed change, as expected.

**Files:**
- `scripts/lib/inotify.py`, `scripts/lib/release_waiter.py`, `scripts/direct/local_release_wait.py` (owner verify), `scripts/direct/wait_for_test_state.py` — the binding and the wait
- `scripts/direct/verify_token_wait_test_support.py`, `verify_hold_wait_test_support.py`, `verify_mac_offload_test_support.py` — fixtures
- `scripts/direct/test_verify_hold_events.py` (owner verify), `scripts/direct/test_review_launcher.py` — tests

**Binds later work:** `test_verify_mac_signal_boundaries.py` `test_signal_before_runner_start_removes_result_without_local_work` cleared on one rerun and 32 stress runs. It belongs to verify if it returns.

**Gotchas:** `add_watch` raises `FileNotFoundError` for a directory that goes away. The deadline test allows `deadline + 5` s, so load gives no false red.

**Ruled out:** A write watch on by default wakes on each write in a busy directory, and predicates can read half-written files.

### Phase 51 — `direct/test_simplify_lens.py` runs in less time  · status: done

#### As-built

- Other work met the goal, and this phase changed no file. devtools 7u and the daily simplify work (`240d8fa4d`) replaced the lens in each phase review, and the module went from 30 tests to 15.
- Six runs of the new module on 2026-11-06 at load 10-70 took 16.1-38.7 s wall and 15.6-20.3 CPU s, under the Phase 6 floor of 118 s.

**Ruled out:**
- Same-load pairs: no edit exists to compare.

### Phase 52 — One shared reader for Git blobs, trees and status  · status: done
**Depends on:** Phase 37

#### As-built

- `scripts/style/git_process.py`, standard library only, holds `read_batch_blob(replies)`, which returns `GitBlob`, `MissingBlob`, `MalformedBlobReply` or `TruncatedBlobReply`. It also holds `TreeEntry`, `parse_tree_listing`, `blob_contents` and `parse_status_z`. A blob length that Python cannot read returns `MalformedBlobReply`.
- `tree_entries` stays in `style_ledger.py` and calls `parse_tree_listing`, because `test_the_split_blob_cache_reads_each_tree_once_and_keeps_versions_distinct` patches `style_ledger._git`. `style_ledger.py` imports `TreeEntry` and `blob_contents`, so `ledger_api` names still resolve.
- Each caller keeps its transport and its failure policy: `rules.py` (persistent process), `affected_modules.py`, `phase_process.py` and `feature_log/inventory.py` use `read_batch_blob`. `bulk_run.plan_constants` uses `ledger_api.tree_entries`. `unit_files.changed_files` and `affected_modules.dirty_paths` use `parse_status_z`.
- The full test on the phase commit is green: 715 modules, 6818 CPU s, memory peak 4.556 GiB. A trial merge with `origin/sdlc` 40e200dd0 is green.

**Files:**
- `scripts/style/git_process.py`, `scripts/style/test_git_process.py` — the parsers and their tests
- `scripts/style/style_ledger.py`, `scripts/style/bulk_run.py`, `scripts/style/unit_files.py`, `scripts/style/rules.py` — style callers
- `scripts/production/affected_modules.py`, `scripts/direct/phase_process.py`, `scripts/feature_log/inventory.py` — other callers

**Binds later work:** A new reader of a `cat-file --batch` reply, an `ls-tree -rz` listing or a `status --porcelain -z` output uses these parsers. Phase 44 finds `copies.standing` at `bulk_run.py:1043`.

**Gotchas:** `phase_process.py` and `inventory.py` start as plain scripts, so each adds the repository root to `sys.path` before its import.

**Ruled out:** `direct/review_tree.py`, `buildlog/treekey.py`, `direct/tree_watch.py` and `hana_shot/hana_shot.py` keep their own reads. `style/style_plan.py:404` reads each status code, so it is no copy of the parser.

### Phase 53 — `board.sh` starts no process to find its folder  · status: done
**Depends on:** Phase 49

#### As-built

- `scripts/direct/board.sh` finds its folder by parameter expansion when it starts from a path with a slash that is no symlink. A filename start or a symlink start still calls `readlink -f`.
- A `board.sh read` takes 6.01 ms median, from 9.23 ms, in 200 random-order pairs at a load of about 26. The median pair difference is 3.09 ms.
- A fixture PATH needs `readlink` only for a filename or symlink start, so `isolate_path_without_taplo` does not list it.
- Each start form returns rc=0 on natedev and on the Mac (Darwin 27.0.0, bash 5.3.9).

**Files:**
- `scripts/direct/board.sh` — the start form
- `scripts/direct/verify_lint_scope_test_support.py` (owner verify) — the fixture tool list
- `scripts/direct/test_board_start.py` — one test per start form, each posts one board line

### Phase 54 — The assign launcher reuse and identity tests run in half their time  · status: done
**Depends on:** none

#### As-built

- `FirstDispatchFixture.first_assignment` in `assign_launcher_test_support.py` runs one real first dispatch per role and option set, saves its files, and returns `CompletedFirstDispatch` with `FirstDispatchArtifact` and `FirstDispatchObservations`. A later test restores that state. `test_assign_launcher_reuse.py` uses it in 9 of 9 tests and `test_assign_launcher_identity.py` in 5 of 9. Each later dispatch stays a real launcher process. Every test name and assertion stays.
- Same-load pair medians at load 55-70: reuse 91.7 s to 57.4 s (0.63), CPU 70.5 s to 42.5 s; identity 67.8 s to 55.8 s (0.82), CPU 57.3 s to 47.2 s. Unpaired runs at lower load gave 0.40 and 0.64.
- Floor: each later dispatch is a real launcher process because `require_live_director` needs a live Claude or Codex ancestor. One process takes 2.6-3.2 s. The coordinator takes 1.80 s of that in 12 `subprocess.run` calls: follow 0.73 s, compact 0.39 s, recorder children 0.60 s, can-follow plus release-follow 0.66 s, model resolver 0.06 s, board and heartbeat 0.09 s.

**Files:**
- `scripts/direct/assign_launcher_test_support.py` — `FirstDispatchFixture` and its record types
- `scripts/direct/test_assign_launcher_reuse.py`, `scripts/direct/test_assign_launcher_identity.py` — the modules that use it

**Binds later work:** `FirstDispatchFixture` serves `test_assign_launcher.py` with no support file change. Its first-dispatch boundary tests and later dispatches stay real.

**Gotchas:** A restored file replaces the first test's root with the current root. The restore starts the stub server with the current pid and port. `from scripts.whoami import agent_accounts` stays after `scripts.production.staff_test_support` in the support file.

**Ruled out:** In-process launcher calls: the identity check needs the real process chain.

### Phase 55 — The Claude launcher records test uses half its CPU  · status: done
**Depends on:** Phase 54

#### As-built

`FindingsFixture` shares one real first launch per setup kind. `setUpClass` clears the class's `completed_setups`, and `first_worker_launch(*, repair=False)` copies a finished launch's files for each later test. Each decision stays on a real launch.

Same-load medians of three pairs: CPU 62.325 to 33.024 s (47.0%), processes 1,687 to 1,116, execs 2,217 to 1,478, wall 101.245 to 59.589 s. Real launches 16 to 11. Findings setup commands 12 to 4. 51 assertions and nine test names stay. The tests pass in reverse order, and each passes alone.

The targeted test on the gate had three red modules, and none came from this phase. Phase 65 caused two. The third, `production/test_merge_gate_suites_admission.py`, hung at load 140 and passes alone on the base.

**Files:**
- `scripts/direct/test_implement_launcher_records.py` — the tests call `first_worker_launch`
- `scripts/direct/implement_launcher_test_support.py` — the shared first launch

**Binds later work:** the floor is 1.861 CPU s above half. The rest is repeated interpreter starts at inline Python sites in `implement.sh`, `agent_bg.sh`, `claude_account.sh` and `heartbeat_watch.sh`, a proposal the showrunner holds.

**Gotchas:** the snapshot lines repeat `FirstDispatchFixture.first_assignment` in `assign_launcher_test_support.py`. Phase 68 settles that copy.

**Ruled out:** a floor claimed from each cut alone. The first worker's result missed the repeated first launches.

### Phase 56 — The SSH retained and retry tests run in half their time  · status: done
**Depends on:** none

#### As-built

- The shared fixture waits on events, not on fixed seconds. Each module loses about 28 s of fixed waits; CPU does not change.
- Same-load pair medians, load 52-65: `test_verify_ssh_targets_retained.py` 62.67 s to 35.46 s, ratio 0.566, 4 to 7 tests. `test_verify_ssh_targets_retry.py` 64.50 s to 42.11 s, ratio 0.653, 4 tests. Half is not reached.
- `verify` holds `memory-hook-ack` open with `os.O_RDWR` from before the start until its end. The hook reads exactly the acknowledgment length, so a hook that skips its read blocks nothing.
- `test_verify_returns_when_settled_hook_skips_acknowledgment` and two more regression tests pin the settled hook, early exit and output drain paths.

**Files:**
- `scripts/direct/verify_ssh_targets_test_support.py` — the shared fixture
- `scripts/direct/test_verify_ssh_targets_retained.py` — the module and the regression tests
- `scripts/direct/test_verify_ssh_targets_retry.py` — unchanged; it gains through the fixture

**Binds later work:** The floor is the child process starts and the coordination imports through `build_hold.py`, as in Phase 24. `recovery_start_seconds` stays 5 s (Phase 27 constraint). Measure both modules in pairs when queue-unit's `build_hold.py` cut is on builds.

**Gotchas:** A FIFO open for write blocks until a reader opens it, so a test holds one read-write descriptor. A retry interval near 0.01 s starves ready admission replies. A short retry repair has no regression test, because it needs a scheduling delay injected in a production file.

**Ruled out:** A warm command server in the fixture: it tests a different process boundary.

### Phase 57 — The merge tip holds the queue stack, and the unit's narrow run is called targeted test  · status: done
**Depends on:** none

#### As-built

- The branch holds builds 2cd281ee3 and this unit's Phases 34 and 36-54.
- The unit's narrow run is `scripts/production/targeted_test.py`, with tests in `test_targeted_test.py`. `merge_gate.SuiteMode.TARGETED_TEST` is `"targeted-test"`.
- Config keys: `names.targeted-test=targeted test` (`build_steps.conf`), `prefixes.targeted-test=targeted-test-` (`build_folders.conf`), `peak_hold_seconds.targeted-test=180` and `program_first_peak_gib.targeted-test=4` (`build_admission.conf`).
- `scripts/lib/suite_runners.py` holds `SUITE_RUNNERS = frozenset({"merge_gate.py", "targeted_test.py"})`. `admission_code.py`, `admission_service.py`, `buildlog/index.py` and `hooks/pre-tool-use-build-hold-guard.sh` use the new step. `StepNames.memory_cap_text` is gone, because the queue stack removed its only caller.
- `scripts/direct/board.sh:289` starts its Python block through `"$BOARD_DIR/../lib/py"`. `docs/plans/builds-queue.md` Phase 10v items 6 and 7 stand as builds wrote them.
- `test_change_review.py` pins `unit_producer` on the exact staff name across productions, and `UnknownProducer` for duplicate and absent names.
- Merge gate on the merged tree: one red module, `production/test_change_review.py`, later repaired. Its 112 tests pass on the tip merged with a8e9b1c42. Gate tests took 6220.74 s at load 55-135, with a peak of 2.006 GiB.

**Files:**
- `scripts/production/targeted_test.py`, `scripts/production/test_targeted_test.py` — the unit's narrow run and its tests
- `scripts/lib/suite_runners.py` — the runners the guards recognize
- `config/build_steps.conf`, `config/build_folders.conf`, `config/build_admission.conf` — the step's name, folder prefix and limits
- `scripts/production/test_change_review.py` — exact-name producer tests
- `scripts/direct/board.sh` — the board's Python start

**Binds later work:** Until the script is on main, a targeted run uses the tree's script with `CONF_DIR='{tree}/config'`, or the merge gate. Stored `full-test` rows in `anon_peaks.jsonl` and `queue_times.jsonl` stay as history. `build_hold.py:493` keeps the old word until the send freeze ends.

**Gotchas:** Before the tip lands, a plain targeted run refuses with `REFUSED: no first peak for targeted-test`. Before the tip is on builds, the selection covers about 564 of 716 modules, because the base is the merge base with builds. `publication_changes` can print "Producer stays empty" and keep `UnknownProducer` (`change_review.py:975-982`).

**Ruled out:** A test for a different relative production path: `read_production` and `production_doc` take `row.doc.path` from the staff row, so no caller can pass that path.

### Phase 58 — The hana_shot launch test reads no live build log  · status: done
**Depends on:** Phase 57

#### As-built

- `test_launch_and_cleanup_leave_the_default_buildlog_absent` runs with `HOME` under the test's scratch folder, so it reads no real log and another build cannot fail it. It asserts that the isolated log root is inside the scratch folder and that the default log root stays absent after launch and cleanup. The other assertions on exit code, state file, scratch folder and isolated log rows stand.
- The module has 115 tests and takes 52 s. A `store.root` that ignores `BUILDLOG_DIR` fails the test at its `assertFalse(default_root.exists())` line.

**Files:**
- `scripts/hana_shot/test_hana_shot.py` — the launch and cleanup test

**Gotchas:** The test reads the default root with `BUILDLOG_DIR` removed, under the patched `HOME`.

**Ruled out:** A proof that appends to the real shared log: it puts false rows in a log other tools read.

### Phase 59 — `style/test_style_proposals.py` uses half its CPU  · status: done
**Depends on:** Phase 61, Phase 64

#### As-built

`style/test_style_proposals.py` uses 47.0% less CPU, with all 186 test names and 838 assertion calls kept. Three same-load pairs: CPU 53.75 to 28.51 s, processes 19,147 to 14,152, execs 18,841 to 14,031, wall 83.86 to 63.54 s.

- `setUpClass` runs `fixture.prepare_fixture()` once and copies `fixture.root` to `cls.fixture_seed`.
- `setUp` copies the seed, rewrites the seed root in `staff.json` only, and binds the patches through `use_fixture()`. It starts no Git command.
- `approved_decision` and `decision_closed_as_built` keep their real writes and assertions.

**Files:**
- `scripts/style/test_style_proposals.py` — the module

**Gotchas:** the remaining cost is rule loading: `_load_rule` in `scripts/style/rules.py` starts `git hash-object` for each rule read, 6,556 starts and 9.85 CPU s across 2,080 calls. The proposal for one immutable rule result per content version went to the style owner, with an estimated gain of 4.9 CPU s.

**Ruled out:** more seeds for the decision helpers, because their findings and later mutations differ.

### Phase 60 — `show.py top` ranks by CPU, and `module_cost.py` counts process starts  · status: done
**Depends on:** none

#### As-built

`show.py top` for `~/.claude` ranks gate modules by median CPU. The columns are rank, suite/module, median CPU s, median s, last s, tests run, slowest kept test, and the sum line sums median CPU. The nextest view for another repository is unchanged.

`module_cost.py --tree <path> <folder>/<file> ...` prints one row for each module and a total row: CPU s, processes, execs, wall s, test status. One run gives CPU s and wall s from `os.wait4` and the clock. A separate `strace -f` run gives the counts: successful `fork`, `vfork`, `clone` and `clone3` calls without `CLONE_THREAD`, and successful `execve` calls. A red module or failed trace start prints `RED (test=<n>, trace=<n>)` in its row, later modules still run, and the command exits nonzero. No `strace` on PATH prints one error line and exits 2.

Measure: `direct/test_verify_mac_arguments.py` gives 40.353 CPU s, 1,936 processes, 1,972 execs and 62.311 wall s; verify's method counts 1,925 processes on the same tree, a 0.6% difference. A warm `show.py top` takes 0.455 s.

**Files:**
- `scripts/test_times/show.py` — the CPU rank
- `scripts/test_times/test_show.py` — the rank's tests
- `scripts/test_times/module_cost.py` — module costs
- `scripts/test_times/test_module_cost.py` — count tests from captured lines, one real two-child run, and the failed trace start
- `commands/test_times.md`, `config/README.md` — the text

**Binds later work:** the verify batches measure with `module_cost.py`. Its count matches only a trailing `<unfinished ...>` marker, so a quoted marker in an argument does not hide an exec.

**Gotchas:** the first `show.py top` after a gap took 1m58 at load 70, with no explained cause.

**Ruled out:** rewriting done Phase 4's wall-time text; done phases stay byte-identical.

### Phase 61 — Two large verify test files test logic by direct calls  · status: done
**Depends on:** none

#### As-built

`test_verify_mac_only.py` and `test_verify_lint_cache_versions.py` check their argument, routing, selection and result logic through direct calls of the real functions. They keep the real `verify.sh` runs that prove what no direct call can. Each moved check was proved by a broken step on a tempdir copy.

| File | CPU s before, after | Processes before, after | Wall s before, after |
| --- | --- | --- | --- |
| `test_verify_mac_only.py` | 180.0, 107.4 | 6,665, 4,820 | 214.3, 127.6 |
| `test_verify_lint_cache_versions.py` | 87.7, 44.6 | 6,079, 3,379 | 141.0, 72.9 |

**Files:**
- `scripts/direct/test_verify_mac_only.py` — `mac_result()` holds the direct call form for result functions
- `scripts/direct/test_verify_lint_cache_versions.py` — the harness form for lint functions

**Binds later work:** a process count does not rank CPU. Add up CPU by command before a move. The four SSH files lost 52% of their processes and no CPU, because they keep real Python target commands and one live admission server per test (Phase 66). The 38 parser cases of `test_verify_mac_only.py` and the 28 real starts of `test_verify_lint_judgment.py` wait for verify's two function moves (Phase 67).

**Gotchas:** a measure run started with `&` has SIGINT ignored, so a SIGINT test goes red there. Measure with `env --default-signal=INT`.

**Ruled out:** moving the SSH cases in this phase with no CPU gain. The worktree keeps that first step for Phase 66, which keeps a move only if it cuts CPU or another proof needs it.

### Phase 62 — A test runner ends each process its tests leave  · status: done
**Depends on:** none

#### As-built

On Linux, `module_run.py` marks itself a child subreaper and forks before it imports test code. The child runs the tests. The parent reaps each adopted orphan at once. When the test process ends, or the parent receives SIGTERM, SIGINT or SIGHUP, the parent sends SIGKILL to each direct child and reaps until no child stays. It then ends with the test process's status. A SIGKILL of the parent stops this end step. Where `prctl` does not exist, the runner does not fork.

The merge gate's module time limit now calls `stop_gate_jobs([job])`, so SIGTERM comes first and the end step runs.

Measure: runner CPU per module 0.063 to 0.088 s, in 30 same-load pairs at load about 80. That is one more process per module, and about +18 CPU s per gate over 717 modules. `process_memory_mib` sums the root and its descendants, so a module's sampled memory now includes the parent's RSS and any orphan that stays in the tree.

**Files:**
- `scripts/test_times/module_run.py` — the fork and the end step
- `scripts/test_times/test_module_run.py` — the cases
- `scripts/lib/descendants.py` — the one subreaper function
- `scripts/lib/build_folders.py`, `scripts/build_queue/ci_cargo_front.py`, `scripts/message/process_test_support.py` — its callers
- `scripts/production/merge_gate.py` — the time limit path
- `scripts/production/merge_gate_suites_test_support.py`, `merge_gate_test_support.py`, `test_merge_gate_suites.py`, `test_merge_gate_suites_resources.py` — the time limit tests
- `docs/as-built/merge-gate-and-test-speed.md` — the rule

**Binds later work:** a process count from before this phase is one lower per module. A test process's own CPU counts do not hold an orphan's CPU, because the parent reaps it.

**Gotchas:** a test run with `&` in a non-interactive shell has SIGINT ignored, so a SIGINT test fails falsely. Run these tests in the foreground. The three old live fixture processes stayed alive: queue-unit asked the user about them.

**Ruled out:** a subreaper in the test process itself, which leaves each orphan as an unreaped zombie.

### Phase 63 — Three verify test files stop failing at random  · status: done
**Depends on:** none

#### As-built

Each random failure form is reproduced with a forced delay, and each fix passes it.

- `test_a_foreign_mac_block_keeps_lint_in_the_memory_wait_until_natedev_is_ready`: the read found `''` because the file exists before its content. The probe writes `<name>.pending`, then renames it.
- `test_a_stopped_call_leaves_no_step_or_copy_running`: the read found an empty `cargo-compiling`. The test now uses `wait_for_pid`, sends SIGTERM to the verify process only, and waits with `wait_for_marker_exit` before the unchanged empty-set assertion. Removing the body of `stop_copy` in `scripts/mac_test/copy_watch.py` fails it.
- `test_edit_during_the_test_run_records_no_pass` got rc 77 when the edit came before the watcher's first read. Two tests now fix each order: the cancel test uses the real watcher at a 0.01 s interval and a held Cargo stub. The recording test keeps a first-read hook. Changing the `tree_watch.py` signal fails the cancel test.

**Files:**
- `scripts/direct/test_verify_token_mac_step.py` — the atomic probe
- `scripts/direct/test_verify_mac_copy_ownership.py` — the cleanup wait
- `scripts/direct/test_verify_example_edits.py` — two fixed orders

**Gotchas:** the historical gates kept no logs, so their exact causes stay unproved. The origin of a marked process seen in one copy ownership run stays unproved. If it recurs, capture its command and parent at the failing scan.

### Phase 64 — `module_cost.py` names the tests with the most CPU  · status: done
**Depends on:** Phase 60, Phase 62

#### As-built

`module_cost.py --tests N` prints the N tests with the most CPU, with each test's CPU s and wall s. `--commands N` prints the N commands with the most CPU, with starts and CPU s, then an `unassigned` line with its sign: the run's `RUSAGE_CHILDREN` CPU less the sum of all rows.

- `module_run.py` adds `cpu_s` to each test row and writes a row for each class and module fixture, with its own `cpu_s`. It wraps a fixture only when the value is not `None`. It skips the module fixtures of a class whose module is not in `sys.modules`, as unittest does. `coverage_overlap.py` keeps its three-value tuples.
- `gate_record._test_time` keeps only test, s and status, so gate records do not grow. `show.py` and the build log store do not change.
- `module_cost.py` starts both of its runs through `module_run.py`, so each process count holds the supervisor, and the end step of Phase 62 runs. It removes `TEST_TIMES_OUT` from the trace and command runs. `--commands` adds one run; without it, the other runs do not change.
- `task_cpu.measure` forks a child that blocks on a pipe read, then seizes it with `PTRACE_SEIZE`. The options trace fork, vfork, clone, exec and exit, and add `PTRACE_O_EXITKILL`, so the tracees end with the tracer. It stops at no system call.
- A task's first stop assigns its command from `/proc/<pid>/status`: a thread takes its `Tgid`'s row, a process takes its `PPid`'s row. An exec stop reads `/proc/<pid>/cmdline`. An exit stop reads the first field of `/proc/<pid>/schedstat`.
- A group stop (`SIGSTOP`, `SIGTSTP`, `SIGTTIN`, `SIGTTOU`) calls `PTRACE_LISTEN`, so the task stays stopped and its real parent sees the stop. A signal-delivery stop passes its signal on, `SIGSTOP` included.
- `command_name` knows two families. Python (`python*`, `pypy*`) takes values for `-W` and `-X`. Shells (`bash`, `sh`, `zsh`) take values for `-o` and `-O`. A short cluster ending `c` gives `<program> -c`. A Python cluster ending `m` gives `<program> -m <name>`. `--` ends the options. Other programs group by program name.

Measure: `unassigned` was +0.0056 s of 2.599 CPU s on `message/test_process_test_support.py`, and +0.39 s of 36.7 CPU s on `direct/test_verify_ssh_targets_retained.py`.

**Files:**
- `scripts/test_times/task_cpu.py` — the kernel task counters by command
- `scripts/test_times/module_run.py` — `cpu_s` and the fixture rows
- `scripts/test_times/test_module_run.py` — the runner cases
- `scripts/test_times/module_cost.py` — `--tests`, `--commands`
- `scripts/test_times/test_module_cost.py` — the real-module cases
- `commands/test_times.md` — the options and limits

**Binds later work:** an orphan is reaped by the parent process, so its CPU is not in the test process's count. A speed phase reads `--commands` for orphan CPU.

**Gotchas:** a failed `PTRACE_SEIZE` leaves the blocked child reading end of file when the tracer exits, and it then runs untraced. A forked task with no exec takes its parent's current row. A recycled pid can take an old row. A long option with a value, such as `--rcfile`, reads its value as the script. A task ended by `SIGKILL` reports no exit stop, so its CPU goes to `unassigned`.

**Ruled out:** `wait4` usage, because most waits in a module request none. Script groups for perl, ruby and node. A cleanup path other than `PTRACE_O_EXITKILL`.

### Phase 65 — The first test time list after a gap appears in under a second  · status: done
**Depends on:** Phase 60

#### As-built

`show.py` reads the index first and refreshes after the print. A list holds every gate record that the last complete update read. A newer record appears on a later run.

- `update_in()` writes the `meta` key `updated_at` inside its transaction, when rows changed or the key has no number. `open_for_update()` sets `cache_spill`, so a reader does not wait for an ordinary refresh.
- `open_report_index()` opens the current schema's index when it has `updated_at`. Otherwise `index.py` finds the newest other index with the key and the same `CREATE TABLE` SQL for all four `GATE_TABLES`. When no index qualifies, it updates first. This path can take minutes.
- One read transaction covers the report rows and the time, so both describe one update.
- After the output, `show.py` closes its connection, flushes and forks one child, which calls `os.setsid()` and `index.update()`. The parent exits at once.
- Stderr prints `rows as of <HH:MM zone>`, with `MM-DD` for another day. Stdout does not change.

Measure: a first list on a scratch history took 0.116 CPU s and 0.166 s wall at load 66. A second list during a refresh took 0.120 and 0.147. An older compatible index took 0.117 and 0.127. Before the phase, a 30-minute gap took 2.77 CPU s and 14.3 s wall under `cProfile`, and a new index took 222.0 CPU s and 351.6 s wall.

**Files:**
- `scripts/test_times/show.py` — read first, the refresh, the time line
- `scripts/test_times/test_show.py` — the real-process cases
- `scripts/buildlog/index.py` — the key, `cache_spill`, the compatible index search; owner report-unit
- `scripts/buildlog/test_index.py` — the index cases
- `commands/test_times.md` — the time line and the rule

**Binds later work:** the first list after a gate can omit that gate. A reader that needs each record reads the records, not this list.

**Gotchas:** a refresh child that fails ends with no message, and the time line shows the old time. A burst of lists queues refresh children on `update_lock_in`; each child after the first is cheap. An index with no `updated_at` gets one synchronous update. The original 1m58 is not classified, because no matching lock trace exists.

**Ruled out:** an update before the print, which cannot reach 1 s after a gap.

### Phase 66 — The four SSH target test files use half their CPU  · status: done
**Depends on:** none

#### As-built

No test file changes. The four files keep their real `verify.sh` runs. The measured floor is 146.1 CPU s at same load, against the 102 CPU s target.

| File | CPU s, same-load median | Wall s | Processes |
| --- | ---: | ---: | ---: |
| `test_verify_ssh_targets_routing.py` | 66.56 | 82.7 | 2,672 |
| `test_verify_ssh_targets_results.py` | 41.64 | 47.6 | 3,297 |
| `test_verify_ssh_targets_retry.py` | 16.02 | 17.4 | 1,302 |
| `test_verify_ssh_targets_retained.py` | 21.87 | 22.9 | 1,268 |
| Total | 146.10 | | 8,539 |

Cost breakdown, from one traced measure of 249.6 CPU s: child commands use 228.2. `build_targets.py` uses 128.4 of that, over 270 starts, and a cold import costs about 0.83 CPU s per start. Admission threads use 8.0, cleanup scans 6.0, and inventory 0.2.

The one operation that limits the floor is a cold start of a `build_targets.py` command. The cut belongs to verify-unit. It joins verify's item "Each verify run starts fewer helper processes", after its Phase 8. Requests sent to verify-unit: an eligibility consumer from `initialize_step_record`, a result consumer from `try_mac_test` with the next step of `route_test`, and reservation and retry orchestration around `command_reserve`. Revisit when verify's hash arrives: same-load pairs of the four files. The gain is an estimate until then, with an upper limit of the 128.4 CPU s share.

SIGINT at its default did not prove the cause of any failure in Spec step 5. `event, = self.ssh_events()` received several events once on the base and once in the measure; a full-context rerun did not reproduce it, so the cause stays uncertain.

**Files:** none changed.

**Binds later work:** a direct call keeps the decision that the test proves. `route_test` and the queue-age handoff are Bash decisions with no narrow function, so their tests stay real until verify's functions land.

**Ruled out:**
- The `route()` form of Phase 61: 52% fewer process starts and no CPU gain, with command-line paths lost.
- The `offload_result` fixture: 41.64 to 14.39 CPU s in the results file, but it calls each target itself and precomputes each attempt. A stop after a busy result and a lost `BUILDLOG_MEM_WAIT_SINCE` pass unseen. The two tests that could stay save about 8 CPU s, against a 90-line fixture that patches global state beside the admission thread.

### Phase 67 — The lint judgment and parser cases move onto verify's new functions  · status: done
**Depends on:** Phase 61

#### As-built

- `test_verify_lint_judgment.py` calls `run_lint_judgment`, `run_lint_held_sequence` and `run_lint_sequence` through `shell_functions`. It keeps a real `verify.sh` start only for a path that no direct call proves. Same-load CPU: 68.3 → 19.1 s.
- `test_verify_mac_only.py` checks its parser cases through `parse_routing_arguments`. `test_policy_refusals_start_nothing` keeps one real `verify test sample --env SHOTS` run: exit 2, the `--env and --fetch need --mac` line, and no runner, cargo or call-record event. Same-load CPU: 101.5 → 96.5 s.

**Files:**
- `scripts/direct/test_verify_lint_judgment.py` — lint judgment cases; direct calls plus the real starts only a real run proves.
- `scripts/direct/test_verify_mac_only.py` — Mac-only policy and parser cases; one real refusal run.

**Gotchas:**
- `test_verify_mac_only.py` stays at its floor until `verify.sh` makes one `build_targets.py` call per start that returns one JSON (verify owns this work). Count the file at this floor until then.

### Phase 68 — The assign launcher tests use half their CPU  · status: done
**Depends on:** Phase 54

#### As-built

The four assign launcher test files use 37% less CPU, with every checked behavior kept. Three same-time pairs on `/tmp`: 482.4 to 303.6 CPU s. `test_assign_launcher.py` 286.6 to 214.8, `_reuse` 89.8 to 36.1, `_identity` 59.1 to 21.2, `_review` 46.9 to 31.5.

- `invoke_assignment` in `assign_launcher_test_support.py` runs the real coordinator in process. It patches `require_live_director`. Forty tests use it.
- `snapshot_files` and `changed_files` hold the first-dispatch snapshot. `FirstDispatchFixture.first_assignment` and `AssignClaudeLauncherFixture.first_worker_launch` both use them, and each keeps its own restoration.
- The process tests that stay real cover the ancestor check, launcher ownership, worker failure and concurrent review stages.

**Files:**
- `scripts/direct/assign_launcher_test_support.py` — the assign fixture, `invoke_assignment` and the snapshot helpers.
- `scripts/direct/assign_claude_test_support.py` — the Claude launcher fixture.
- `scripts/direct/test_assign_launcher.py`, `test_assign_launcher_reuse.py`, `test_assign_launcher_identity.py`, `test_assign_launcher_review.py` — the four test files.

**Gotchas:**
- `AssignLauncherFixture` inherits `unittest.TestCase` and does not set the child `TMPDIR`.
- The remaining cost is the process tests in `test_assign_launcher.py` and the recorder and resolver children (58.6 CPU s in the command profile).

### Phase 69 — The remote copies review test uses half its CPU  · status: done
**Depends on:** Phase 64

#### As-built

`copies/test_review_remote_copies.py` uses 65.7% less CPU, with all 28 tests and 152 assertion statements kept. Three same-time pairs on `/dev/shm`: CPU 350.0 to 120.2 s, wall 616.2 to 205.5 s, process starts 1,684 to 813, execs 2,308 to 842.

- Each test class copies one immutable Git seed with `ImmutableGitSeed.copy_to`.
- `warm_claim_servers()` runs a warm fork `ClaimServer` over the real `floor_claims` source and entry points.
- `seed_interpreter_cache` replaces repeated interpreter probes, with `CLAUDE_PYTHON` empty and `XDG_CACHE_HOME` set.
- The threaded cancellation test keeps fresh subprocesses, and the real slot shell stays.

**Files:**
- `scripts/copies/test_review_remote_copies.py` — the module
- `scripts/copies/remote_test_support.py` — seed and warm transport; also imported by `test_retire_unit.py` and `test_tidy_wrapped.py`

**Gotchas:** warm fork children keep the module_run command name until an exec, so a command table credits their CPU to it. Two probes stay green on base and new: a claim reply with no mirrors, and a server with no admission lock. These cases have no test.

### Phase 70 — The token order test stops hanging  · status: done
**Depends on:** none

#### As-built

The goal was not reached: the hang is not fixed and its cause stays open. The hang did not reproduce in ten runs and five forced stops.

`test_the_token_goes_to_the_call_that_waited_longest` now reports the call output and the queue file names when its guard ends the wait. A forced hang on a tempdir copy shows both.

**Files:**
- `scripts/direct/test_verify_token_fifo.py` — the hang report

**Gotchas:** one unproved condition is PID reuse at `verify.sh:2953-2956`. The gate deletes its temporary log, so the report stays readable only in a log that the gate's caller keeps. The next recurrence names the wait.

### Phase 71 — Index refreshes leave reads and unchanged indexes alone  · status: done
**Depends on:** Phase 65

#### As-built

An unchanged index update writes nothing, a read leaves no side file, and a list reads during an ordinary refresh.

- `open_for_update()` uses the rollback journal and sets `PRAGMA cache_spill` from `INDEX_SPILL_PAGES=65536` in `config/buildlog.conf`. SQLite reads that value through 8 bits (65536 & 255 = 0), so cache spill is off: no index update spills, and every update takes the exclusive lock only at commit (builds report Phase 35, 2026-11-08).
- `update_in()` writes the `meta` key `updated_at` only when the transaction changed rows or `has_numeric_update_time()` is false. `rows as of` names the last update that changed rows.
- `complete_gate_index_in()` waits up to `INDEX_READ_WAIT_SECONDS=1` while it selects an index. The `show.py` report connection waits `BUSY_TIMEOUT_MS`, 30 s, so a writer that takes the exclusive lock after selection does not stop the report.
- A list during a refresh on a scratch index of 100 gates takes 0.111 CPU s, 0.187 wall s and 5 processes. That refresh peaks at 66.9 MiB RSS.

**Files:**
- `scripts/buildlog/index.py` — journal mode, spill size, the key write, the selection wait; owner report-unit
- `scripts/buildlog/test_index.py` — the index cases
- `scripts/test_times/show.py` — the report connection
- `scripts/test_times/test_show.py` — the real-process case
- `commands/test_times.md` — the time line
- `config/buildlog.conf` — the two keys

**Gotchas:** with cache spill off, an update keeps all its changed pages in memory until commit; no size limit applies. A value that keeps spill on must not reduce to 0 in 8 bits. Memory for a full build at live scale is not measured; report measures the value, and any value change goes to the user first.

**Ruled out:** WAL, because an unchanged update and a read then change the index files; a 1 s wait on the report connection, because a commit after selection then stops the report.

### Phase 72 — Three gate tests stop failing from load and live staff  · status: done
**Depends on:** none

#### As-built

- `direct/test_findings_simplify.py` runs its recorder sequence inside `isolated_staff_file`. An unreadable `STAFF_FILE` gave `StaffUnreadable` before and passes now.
- `LifecycleFixture.remove_fixture` renames the fixture root to a new `finished-` folder before `shutil.rmtree`. One failed removal stays one error, and the next test gets its path.
- `AdmissionFixture.loop_turn` and the fixture shutdown wait `TEST_HANG_GUARD_SECS` (600 s) in place of 3 s. A forced 4 s delay fails on the old form and passes now.

**Files:**
- `scripts/direct/test_findings_simplify.py` — staff isolation
- `scripts/production/production_lifecycle_test_support.py` — fixture cleanup
- `scripts/build_queue/admission_test_support.py` — fixture waits; queue-unit owns this file

**Gotchas:** two causes stay unproved. The process that wrote to `origin.git/objects` did not show in 66 delayed cleanups under strace, with zero live writers. No stack exists from the first admission hang at load 140. A real hang can report at up to 1200 s, below the 1800 s module limit.

**Ruled out:** a retry in `rmtree`, because it hides the writer; one shared deadline for the two waits, because it could fail a slow passing test.

### Phase 73 — Two stopped-call tests stop failing at random  · status: done
**Depends on:** none

#### As-built

No code change. Both causes are named from evidence, and neither cause is in a test.

- Mac case: `test_a_stopped_call_leaves_no_step_or_copy_running` failed in queue's tree, which lacks Phase 63's `wait_for_marker_exit`. Phase 63 (c6deef7b5) fixes it.
- Token case: 3 of 60 paired runs (5%) failed at `test_verify_token_memory_history.py:110`. Each survivor was `sleep 60` from `verify.sh:3259` (`sleep "$TOKEN_RENEW_S" &`). It stayed alive at least 10 s in the verifier's process group, with no pending signal. `stop_token_renewer` (`verify.sh:3271-3272`) signals and waits only for the renewer pid.
- verify-unit owns the token defect. Its next tip carries the `jobs -p` fix and a forced regression test. The line 110 assertion stays as the acceptance test for that fix.

**Files:**
- `scripts/direct/test_verify_token_memory_history.py` — unchanged
- `scripts/direct/verify_token_wait_test_support.py` — unchanged
- `scripts/direct/test_verify_mac_copy_ownership.py` — unchanged
- `scripts/direct/verify_mac_offload_test_support.py` — unchanged

**Gotchas:** the forced-pass form in the goal is not reached for the token case, because a longer wait would hide the production defect. The exact signal timing inside the renewer stays unproved.

**Ruled out:** a longer wait or a retry in the test, because it hides a process that `verify.sh` leaves running.

### Phase 74 — `copies/test_copy_guard.py` uses half its CPU  · status: done
**Depends on:** none

#### As-built

`copies/test_copy_guard.py` uses 51.1% less CPU, with all 51 tests and 76 assertion calls kept. Three same-load pairs: CPU 64.15 to 31.36 s, processes 1,308 to 446, execs 1,261 to 449, wall 83.90 to 43.04 s.

- An `ImmutableGitSeed` class seed is made once in `setUpClass`. Each test copies it in place of a new Git repository.
- `repository_findings()` caches one strict repository scan. Each repository test filters it by its own `settings.allow_list`.
- The mend front test keeps 1 real `copy_guard.py` process. Its other 12 cases call `copy_guard.main` through `invoke_cli`.

**Files:**
- `scripts/copies/test_copy_guard.py` — the module

**Gotchas:** the cached scan is valid only while no test writes into the scanned tree. A test that edits repository files must scan again.

### Phase 75 — `production/test_add_unit.py` uses half its CPU  · status: done
**Depends on:** none

#### As-built

`production/test_add_unit.py` uses 66.0% less CPU, with all 64 tests kept. Three same-load pairs: CPU 59.76 to 20.34 s, processes 2,575 to 2,483, execs 2,414 to 2,234, wall 68.56 to 26.73 s.

- `setUpModule` patches `herdr.Herdr.start_command` with `unittest.enterModuleContext`. The patch runs the argv through `herdr.run_program`, which the existing fake transport answers.
- `test_real_brief_admission_can_switch_to_its_approved_plan` calls the brief in process for its two admissions.
- The standby test and the cross-production refusal test keep their real CLI processes.

**Files:**
- `scripts/production/test_add_unit.py` — the module

**Gotchas:** the Herdr tests own the waiting `start_command` behavior. They cover CLI completion, observation and deadline expiry, but not a `Popen` failure or `AgentExited`; the old add-unit tests did not force those cases either.

### Phase 76 — Verify hold fixtures read their own run root  · status: done
**Depends on:** none

#### As-built

The verify hold and token wait fixtures keep every run root inside the test root. Live `/tmp/claude/unit` opens per module go from 289-867 to zero. All 36 importer modules (123 tests) pass, and CPU does not change (59.19 to 58.99 s for the four hold modules).

- `VerifyHoldTools.setUpClass` sets `ROSTER_RUN_ROOT` and `UNIT_RUN_ROOT` to `<root>/unit` and `SCRATCH_ROOT` to `<root>/scratch`.
- The token wait fixture makes a `unit` folder and sets the same three keys under each test root.
- The seven other `verify_*_test_support.py` families make no live read and do not change.

**Files:**
- `scripts/direct/verify_hold_wait_test_support.py` — hold fixture class seed and environment
- `scripts/direct/verify_token_wait_test_support.py` — token wait fixture environment

**Binds later work:** a fixture that starts `verify.sh` sets `ROSTER_RUN_ROOT`, `UNIT_RUN_ROOT` and `SCRATCH_ROOT` inside its test root.

**Gotchas:** `verify.sh:1272` reaches `progress_history.last_dispatch` (`ROSTER_RUN_ROOT`), and `unit_runs.held` and `progress_history._supplier_address` (`UNIT_RUN_ROOT`). `SCRATCH_ROOT` sets the `unit_runs` defaults at import, and `copy_record.py` reads it.

### Phase 77 — `style/test_crate_run.py` uses half its CPU  · status: done

#### As-built

`style/test_crate_run.py` uses 21% less CPU, with all 97 tests and their assertions kept. Three same-load pairs: CPU 67.62 to 53.25 s, processes 29,883 to 28,158, execs 31,009 to 29,476, wall 206.3 to 180.3 s (pair 1). The half-CPU target is not met; the rest is the measured floor of the production Git wrappers.

- `setUpClass` builds the full fixture once into a class seed. Each test copies the seed back to the original root path, then opens a fresh queue and ledger connection. Setup cost falls from 15.9 to 1.1 CPU s.
- The production Git wrappers cost 40.8 CPU s: `bulk_run.py` and `git_process.py` make 10,224 Git calls (14.8 s), and `copies.py` makes 10,799 (26.0 s). Fsync costs 0.02 CPU s under `/dev/shm`.

**Files:**
- `scripts/style/test_crate_run.py` — the module

**Gotchas:** the seed copy keeps symlinks, and only `staff.json` holds the original root path, so each test restores the seed at that same path.

**Ruled out:** more test-side cuts; the test bodies already call production functions directly. A production cut, reuse of the held validated checkout in `CrateRun.integrate` (upper bound 5.0 CPU s), belongs to natedev-style.

### Phase 78 — `production/test_staff.py` uses half its CPU  · status: done
**Depends on:** none

#### As-built

`StaffCommandTestCase` runs 72 staff CLI calls in process through `invoke_cli` (`scripts/production/cli_fixture.py`). Gate CPU goes from 91.8 to 28.9 s, and process starts from 393 to 177, in three same-load pairs. All 122 tests pass.

- `StaffCommandTestCase.setUp` sets `ROSTER_RUN_ROOT`, `UNIT_RUN_ROOT` and `SCRATCH_ROOT` inside the test root before any CLI call.
- The `pause` calls, the Mac transport test, the fake SSH processes and the lock, concurrency and killed-writer tests keep real processes.

**Files:**
- `scripts/production/test_staff.py` — staff CLI tests; command tests call the CLI in process

**Gotchas:** `staff.py pause` finds its caller through `runtime_id()`, which walks the parent processes. An in-process call has no such parent, so `pause` keeps `self.script(STAFF_SCRIPT, "pause", ...)`.

### Phase 79 — `style/test_add_style.py` uses half its CPU  · status: done

#### As-built

`style/test_add_style.py` uses half its CPU, with all 31 tests and their assertions kept. Three same-load pairs: CPU 57.09 to 27.73 s (down 51.4%); 22 mutations still fail their tests. The module passes at 27.4 CPU s on the branch.

- `AddStyleTests.setUpClass` builds one repository seed through `prepare_repository`. Each `setUp` copies the seed with `shutil.copytree`.
- The bootstrap runs in process through `invoke_cli(add_style, lambda: add_style.main(argv), argv, self.env, self.repo)` from `scripts/production/cli_fixture.py`.
- Two `run_bootstrap_process` tests and the rules-listing CLI keep one real process each.

**Files:**
- `scripts/style/test_add_style.py` — the module

**Gotchas:** the local seed adds an origin, an upstream branch and its own commit message, so `initial_tip` depends on it.

**Ruled out:** a shared `ImmutableGitSeed`; it changes the repository state the tests assert on.

### Phase 80 — Claim tests catch a reply with no mirrors and a server with no admission lock  · status: done

#### As-built

`scripts/copies/test_review_remote_copies.py` fails when a claim reply leaves out the mirrors, and when the claim server takes no admission lock. All eight claim mutations fail the 29-test module.

- A test reads the mirrors that the claim reply carries.
- `test_claim_server_keeps_a_second_admission_waiting_until_release` shows that a second admission waits while the lock is held.
- `RemoteEntryTests.setUp` sets a private `STAFF_FILE` inside the test root before `warm_claim_servers()`, so admission reads no live run pointer.

**Files:**
- `scripts/copies/test_review_remote_copies.py` — the module

**Gotchas:** without a private `STAFF_FILE`, admission reads the live staff record and its run pointers.

**Ruled out:** a CPU claim; the before and after samples ran under different loads.

### Phase 81 — Affected-module tests remove their Git repository without a race  · status: done

#### As-built

`production/test_affected_modules.py` sets `maintenance.auto false` in each test repository before its first commit. No Git process writes into `.git` after a test body ends, so `TemporaryDirectory` cleanup never fails with "Directory not empty". The module passes 20 runs in a row under load; the proof driver fails on the old fixture and passes 100 repetitions on the new one.

**Files:**
- `scripts/production/test_affected_modules.py` — the module

**Gotchas:** `git commit` starts a detached `git maintenance run --auto`. Its repack writes `.git/objects/info/packs` after the commit exits, so any fixture that commits in a tempdir repository can race its own cleanup.

**Ruled out:** a retry, a sleep or `ignore_cleanup_errors` in cleanup.

### Phase 82 — The branch takes builds with its package imports  · status: done

#### As-built

Merge 82e4ed73a puts builds 7ab78b74e into this branch with phases 35 to 83. Its parents are the Phase 83 checkpoint and the builds tip. Entry files run through `scripts/lib/py`, and imports use the package form (`from scripts.<package>.<module> import ...`).

- `queue_lines.step_text(step, names)` and `queue_lines.step_prose(step, names)` show the project with the step's shown or sentence name from `StepNames`. `queue_card`, `queue_evidence` and `queue_view` pass the model's names.
- `build_steps.RECORDED_STEP_NAMES` shows each step as the queue records it. `admission_client` uses it and reads no configuration.
- `merge_gate.py` keeps the suite mode (`SuiteMode`) and the aws machine (`SharedMachine | WholeMachine`). `required: FullSuite | NoFullRunRequired` is bound to `NoFullRunRequired()` before `if shared:`.
- `aws_target/test_gate_trial.py` expects the stuck fixture to end on TERM: exit `-signal.SIGTERM` and the log text `exit=-15`.
- `direct/test_verify_mac_only.py` gives the target table its fifth field, the platform (`macos`).

**Files:**
- `scripts/build_queue/queue_lines.py`, `queue_card.py`, `queue_evidence.py`, `queue_view.py` — project and step names
- `scripts/build_queue/admission_client.py`, `scripts/lib/build_steps.py` — recorded step names
- `scripts/production/merge_gate.py` — mode and machine
- `scripts/aws_target/test_gate_trial.py`, `scripts/direct/test_verify_mac_only.py`, `scripts/build_queue/test_queue_card.py` — test expectations

**Gotchas:**
- The package-import converter refuses `scripts/test_times/module_run.py`; that file keeps `sys.path[0] = os.getcwd()`.
- `scripts/build_hold/build_hold.py` is frozen and equals builds' copy.
- `direct/test_claude_worker.py` can fail once with `BrokenPipeError` at `delivery.sendall` and pass alone.

### Phase 83 — The gate tests need no real type checker  · status: done

#### As-built

`scripts/production/test_merge_gate_suites_types.py` holds 23 tests. None runs the real `basedpyright`, and the module does not import `venv`. A gate host needs no type checker install to run the gate tests.

**Files:**
- `scripts/production/test_merge_gate_suites_types.py` — merge gate type-check tests with stubs only

### Phase 84 — The lint cache version and step state tests use half their CPU  · status: done
**Depends on:** Phase 67

#### As-built

The lint cache version and step state tests use 66% less CPU, with all 13 tests kept. Same-time pairs on `/dev/shm`: 50.9 to 17.1 CPU s. `test_verify_lint_cache_versions.py` 22.6 to 9.7, `test_verify_step_state.py` 28.3 to 7.4.

- `test_verify_lint_cache_versions.py` checks the Mend, Rustfmt, Clippy and Taplo version keys by direct calls to the cache helper, with fresh version files per call. Two real `verify.sh` runs stay: startup with pass publication, and empty-version handling through startup.
- `test_verify_step_state.py` shares one recorded lint sequence per class. The tree-step test calls the production `run_lint_sequence`, `fmt_cargo` and `invoke_mend` with the real `run`.

**Files:**
- `scripts/direct/test_verify_lint_cache_versions.py` — version-key tests by direct call, plus two real runs.
- `scripts/direct/test_verify_step_state.py` — step-state tests on one recorded sequence per class.

**Gotchas:**
- A direct-call test goes through the production function that holds the checked branch. A test that calls a lower helper passes while that protection is bypassed; only a mutation of the branch shows it.

### Phase 85 — The style ledger ticket and finding tests use half their CPU  · status: done
**Depends on:** none

#### As-built

The style ledger ticket and finding tests use 49% less CPU, with all tests kept. Same-time pairs on `/dev/shm`: 89.4 to 45.2 CPU s. `test_style_ledger_tickets.py` 45.4 to 22.7, `test_style_ledger_findings.py` 44.0 to 22.5.

- Each module runs `style_staff_fixture` once per class and copies the staff record to each test with its own paths.
- Each module stops Git maintenance in its fixture repository, so no background repack writes during cleanup.

**Files:**
- `scripts/style/test_style_ledger_tickets.py` — class staff seed, copied per test.
- `scripts/style/test_style_ledger_findings.py` — class staff seed, copied per test.

**Gotchas:**
- The per-test cost is in `LedgerTestCase.setUp`, which six modules share. Phase 90 moves the seed there and removes the two module copies.
- A text replace of paths misses a JSON-escaped path. Phase 90 decodes the JSON to rewrite them.

### Phase 86 — We know which tests to remove, merge or move to streamline the suite  · status: done

#### As-built

- Two reports sort every test module under `scripts/` into Retired, Trivial, Repeat, Cross-module repeat, Table and Wording candidates. They change no test.
- Report A covers `production`, `direct`, `agents`, `lint`, `message`, `hooks` and `lib`: 433 modules and 8,320 test methods. It has no safe deletion, 309 Table candidates in 127 groups, 3 Wording candidates and 736 conditional Retired candidates in a module that a later hierarchies phase deleted.
- Report B covers every other folder: 300 modules and 10,453 test methods. Its Table merges remove an estimated 307 methods and keep every input case.
- Both reports credit CPU savings only to the deletion of that retired module. Every Table merge credits 0 CPU s per gate.
- Each report ends with growth patterns and one proposed rule for each. The user approved rules 1 and 2 on 2026-11-07.

**Files:**
- `docs/plans/builds-natest-streamline-a.md` — report A
- `docs/plans/builds-natest-streamline-b.md` — report B

**Gotchas:** a Table candidate is not proof of one body shape. A sample of ten groups found 9 of 10 in report A and 5 of 10 in report B with one shape. Check each group body before a merge.

**Ruled out:** a Table-merge cleanup phase, because the merges save no CPU.

### Phase 87 — The three costliest production modules keep only the rare-case tests that matter  · status: done
**Depends on:** none

#### As-built

- Rule 2 (keep a rare-case test only when its defect shows the user a wrong result, damages saved state or loses work) applies to three production modules.
- `test_fast_track.py` drops four fixture-only rare-case tests and `GIT_HANG_GUARD`: 56 → 52 tests.
- `test_staff.py` drops the staff-row scan-count test, `CountedStaffRows` and its `Iterator` import: 129 → 128 tests. `DocumentLookupTests` sets `maintenance.auto false` in its main repository.
- `test_add_unit.py` keeps every test: each is a main path or guards saved state.

**Files:**
- `scripts/production/test_fast_track.py` — fast-track main paths and the kept rare cases.
- `scripts/production/test_staff.py` — staff record tests.

**Gotchas:**
- Same-load CPU did not change (fast_track 57.56 → 57.48 s, staff 28.65 → 28.60 s). The cost of these modules is the temporary git repository each test builds, not the rare-case tests.

**Ruled out:**
- Rule 2 removal as a CPU tool for these modules: no measured gain.

### Phase 88 — The fast-track, staff and add-unit tests build their temporary Git repository once per module  · status: done
**Depends on:** none

#### As-built

The staff, add-unit and fast-track test modules use less CPU, with all 14,774 assertion sites kept. The Git seeds were already built once per class; the real costs were 42 fake SSH process starts and Git maintenance. `staff_test_support.py` now runs the fake SSH calls inside one owner process per module, and the other fixtures turn off Git maintenance in their test repositories. Same-load CPU: the staff modules 49.2 to 26.2 s, add-unit 23.7 to 14.6 s, fast-track 66.6 to 58.4 s.

**Files:**
- `scripts/production/staff_test_support.py` — the staff fixture and its fake SSH owner process
- `scripts/production/add_unit_test_support.py` — the add-unit fixture; serializes fake process publication
- `scripts/production/merge_checkpoint_test_support.py` — the merge-checkpoint fixture
- `scripts/production/test_fast_track.py` — the fast-track tests

**Gotchas:**
- Cleanup kills the owner's process group after a timeout, then reaps the owner. A hung fake SSH call otherwise leaves a forked child, and cleanup waits with no limit.
- A group signal in `scripts/` goes through `process_group.send_process_group`; `lib/test_process_group.py` fails on a direct `os.killpg`.
- The fake SSH script loads the package with `scripts/lib/package_root.py`, not `sys.path`.

**Ruled out:**
- One Git seed per module: the seeds were already built once per class.

### Phase 89 — The main assign launcher test file uses half its CPU  · status: done

#### As-built

- `assignment_helpers()` in `assign_launcher_test_support.py` seeds the interpreter cache once and patches `subprocess.run`: `phase_table.py` runs through `invoke_cli(phase_table, phase_table.main, ...)` and `findings.py` through `invoke_findings(...)` in the test process. The patch prints captured output when the caller does not capture it and honors `check`.
- `AssignLauncherFixture.setUp` and `PaneReviewLauncherTests.setUp` enter the context. `HookAssignmentFixture` and the native completion step stay unchanged.
- 63 tests stay, and no assertion is removed. `module_cost.py` CPU 95.0 → 61.1 s, processes 4444 → 3785, execs 3939 → 3449, wall 96.9 → 71.8 s. Same-load pairs (/tmp roots, default bytecode cache): CPU 47.2 → 26.0 s (44.8% less), wall 51.3 → 29.0 s.
- The module is at a CPU floor: `models_registry.launch_settings` starts a shell and a Python registry command for each launch. The models unit owns that resolver change.

**Files:**
- `scripts/direct/assign_launcher_test_support.py` — shared assign launcher fixture; `assignment_helpers()` runs helper commands in the test process
- `scripts/direct/test_assign_launcher.py` — main assign launcher tests

**Gotchas:**
- `assign_launcher_test_support.py` is the hub every assign launcher test module imports. One writer holds it.

**Ruled out:**
- An `assign.resolve_model` change: it leaves the process count unchanged.

### Phase 90 — The style ledger tests seed staff once per class and close every database  · status: done
**Depends on:** Phase 85

#### As-built

The six `LedgerTestCase` modules use 28% less CPU, with all tests kept. Same-load pairs: 109.0 to 78.3 CPU s. `test_style_ledger_sites.py` 37.8 to 19.0, `test_style_ledger.py` 22.1 to 11.3, `test_style_ledger_corrections.py` 2.11 to 1.33, `test_refill_speed.py` 2.15 to 1.63. The tickets and findings modules keep their Phase 85 times (22.2 and 22.9).

- `LedgerTestCase.setUpClass` runs `style_staff_fixture` once against the template repository and keeps the staff record text in `staff_seed`.
- `LedgerTestCase.setUp` decodes that record, rewrites each `doc.path` and `worktree.path` under the test root, writes it, and enters `isolated_staff_file`.
- The template repository sets `maintenance.auto false` before its first commit.
- `judgment_rows` and the three database reads in `test_style_ledger_sites.py` use `closing(sqlite3.connect(...))`, so each connection commits and closes.
- `test_style_ledger_tickets.py` and `test_style_ledger_findings.py` hold no seed code of their own.

**Files:**
- `scripts/style/ledger_test_support.py` — `LedgerTestCase` per-class staff seed and per-test copy.
- `scripts/style/test_style_ledger_tickets.py`, `scripts/style/test_style_ledger_findings.py` — use the shared seed.
- `scripts/style/test_style_ledger_sites.py` — closes its SQLite connections.

**Gotchas:**
- Path rewrites use `relative_to(template_repo.parent)` on the decoded JSON, never a text replace: a non-ASCII `TMPDIR` is escaped in the JSON text.

### Phase 91 — The SSH result tests pass under load, whatever time an admission pass takes  · status: done
**Depends on:** none

#### As-built

The eight SSH result tests no longer depend on how long an admission pass takes. `VerifySshTargetsFixture.control_admission_clock()` runs the admission client with a frozen monotonic clock (`ADMISSION_BEFORE_RETRY`), so no leave pass can fire before local admission. `test_verify_ssh_targets_results.py` calls it in `setUp`. No interval changed, and all 47 assertions and exact attempt counts stay. Under load: 20 of 20 passes. Module CPU 59.9 to 49.9 s.

**Files:**
- `scripts/direct/verify_ssh_targets_test_support.py` — the fixture; `install_admission_client(script)` routes `lib/py .../admission_client.py` to a test script (the frozen clock or the memory-hook observer)
- `scripts/direct/test_verify_ssh_targets_results.py` — the result tests

**Gotchas:**
- While a local step waits for admission, the leave hook retries a free non-Mac target at each running pass. This is the intended production policy (verify-unit, 2026-11-08): fix such flakes in the tests, not in `verify.sh`.
- The frozen clock also freezes the client's failure, silence and outage timers. An unreachable admission service in a result test ends at the test hang guard.

**Ruled out:**
- A longer `running_pass_seconds`: the frozen clock removes the dependence without a slower interval.
- Live failure deadlines under the frozen clock: only a broken admission service reaches them, and the test still fails.

### Phase 92 — A merge gate's test files in tmpfs end with their module  · status: done
**Depends on:** none

#### As-built

A find with no code change; the builds showrunner closed it so on 2026-11-08. At 11:19 UTC the builds slice held 27.48 GiB of shmem. The gate tmpfs is `/dev/shm` (30.2 GiB). In the same window the herdr gate's `test_verify_mac_memory_handoff.py` recorded a 27,000.8 MiB peak and `test_verify_mac_local_release.py` 9,383.4 MiB; their reruns stayed under 254 MiB. The sizes match, so the runaway verify module is the likely writer. The evidence went to builds for verify Phase 41r.

**Files:** none.

**Gotchas:**
- The files stay only while the module runs. At herdr 7c5e53574, `finish_gate_job` kills the module's process group and removes its `TMPDIR` when the module ends, so `merge_gate.py` has no leak.
- The gate clone was deleted, so no file list or file sizes remain. The match is by size and time only.

**Ruled out:**
- A gate cap on a module's `TMPDIR` size: it is a new check that needs the user's approval, and verify Phase 41r fixes the cause.

### Phase 93 — The build queue shows a merge gate as "merge gate", with no hyphen  · status: done
**Depends on:** none

#### As-built

The build queue shows each step by its configured name. `config/build_steps.conf` `[names]` maps `merge-gate` to "merge gate" and `targeted-test` to "targeted test". The queue table, the cards and the cloud rows show names through `StepNames.shown`; recorded step ids and keys stay raw.

**Files:**
- `config/build_steps.conf` — `[names]`: the shown name of each step id
- `scripts/build_queue/queue_view.py` — cloud row text shows `model.names.shown(identity.step)`
- `scripts/build_queue/test_queue_view.py`, `test_queue_card.py`, `test_build_queue.py` — read names through `read_step_names()`, never a mapping in the test
- `scripts/build_queue/golden/` — cloud and unit-override card and view files show the configured names

**Gotchas:**
- A shown name can hold a space. Row tests read table cells by header column, not by a whitespace split.

### Phase 94 — The merge gate stops a module that goes above its memory limit  · status: done
**Depends on:** none

#### As-built

On a shared machine, a merge gate stops a test module if its memory use exceeds `merge_gate_governor_gib` (4 GiB).
The sample includes resident and swapped memory for the module and its descendants.
`killed_for` records the peak and the limit. `stop_gate_jobs` ends the module.
`memory_stop_reruns` in `config/gate.conf` lets the module run again alone once.
The `rerun.max_failed_modules` setting controls ordinary failures only.
A further memory overrun fails the gate. A stopped run records no peak in `module_peak_mib.json`.

After the result is known, each stop sends one message to the `gate-alerts` duty holder through `session_send.send_argv`. The message gives the gate mode, branch, checkpoint, module, peak, and limit. It says whether the module runs again alone or the gate fails. A failed send prints one line and preserves the gate result.

**Files:**
- `scripts/production/merge_gate.py` — the stop in the sampling loop, `tell_memory_stop`, `can_retry_memory_stop`, the memory rerun pass
- `config/merge_gate.conf` — `memory_stop_reruns`
- `config/README.md`, `docs/as-built/merge-gate-and-test-speed.md` — the stop, the rerun and the message
- `scripts/production/merge_gate_test_support.py` — fake `send.py` (a send-fails file makes it exit 3) and the `sampling_module_memory` hook
- `scripts/production/test_merge_gate_suites_reruns.py`, `test_merge_gate_suites_resources.py` — stop, rerun, fail and message rows

**Gotchas:**
- `WholeMachine` mode has no admission, so it has no memory stop.
- A tripwire result never reruns; its memory-stop message says "the gate fails".

### Phase 95 — The verify wait-holder test file uses half its CPU  · status: done
**Depends on:** none

#### As-built

`scripts/direct/test_verify_wait_holder.py` keeps its 29 tests and 125 assertions at a measured floor of 81.5 CPU s (same-load pairs: 94.1 to 81.5 CPU s, wall 127.8 to 114.4 s).

- `RecordedWaitFixture` seeds `isolate_run_sources` and `record_phase` once for each class. `VerifyMemoryWaitHolderTests` and `VerifyRecordedTokenIdentityTests` use it.
- `VerifyTargetWaitHolderTests.setUpClass` seeds the recorder once, and `setUp` applies the recorded environment again.
- `isolate_run_sources` sets `UNIT_DETACHED_RUN=1`, so `verify.sh` skips its detach attempt.
- The memory observer is a shell wrapper. It sends only `admission_client.py admit` calls to the Python observer.
- Target tests call the real `build_targets.py`. Only the pinned starting-target case uses `capacity-tool.py`.
- The floor is held by real target, reservation and recorder commands in production code.

**Files:**
- `scripts/direct/test_verify_wait_holder.py` — verify wait-holder tests with class seeds

**Gotchas:**
- A class seed keeps absolute paths valid only because the class root is the same as each test root.

**Ruled out:**
- Direct calls for routing cases: no narrow production function exists, and a fixture must not copy the routing decision.
- The remaining cost is verify-unit's: `step_selection.py` imports (2.4 CPU s measured), a lazy `cell_value` import (1.6 CPU s measured), and a routing boundary (up to 15.0 CPU s estimated).

### Phase 96 — A changed config file selects the tests that read it  · status: done
**Depends on:** none

#### As-built

A changed `config/<name>.conf` selects every test module whose transitive import closure reaches a source that reads `<name>`. There is no hand map. Full-tree selection takes 22.98 s with an empty fact cache and 0.39 s with a warm cache.

- A source reads `<name>` through an AST call `conf.<fn>("<name>")` on the conf module (`import conf`, `from scripts.lib import conf`, `import scripts.lib.conf [as x]`), through a call to a function imported from `scripts.lib.conf` with a string-literal first argument, or through a `<name>.conf` path token. The read is the literal's file name with `.conf` removed.
- `SourceFacts` carries `config_reads` and `syntax` (`ValidPython` | `InvalidPython(message)`). `SourceGraph(imports, tokens, config_reads)` is the parsed graph; `transitive_config_reads` carries reads back through importers. `EXTRACTOR_VERSION` is 6.
- Every tracked source is parsed and its facts are cached by blob (`source_blobs`), so a warm cache parses only changed blobs.
- A changed `.py` file still selects only through direct imports, tokens and the same folder.

**Files:**
- `scripts/production/affected_modules.py` — selection, fact extraction and the blob fact cache
- `scripts/production/test_affected_modules.py` — selection tests, with rows for a two-hop reader, a function import, a path token, an unrelated config and a warm cache

**Gotchas:**
- A syntax error in a non-test source does not raise. Only an invalid test module raises `SyntaxError`.
- At Phase 96, `config/postmaster.conf` selected 574 of 738 modules: 572 reached `send_budget.py`, most through a module that a later hierarchies phase deleted. Only the targeted test widens; merge gates run all modules.

**Ruled out:**
- A narrower closure: the wide selection follows the approved design.

### Phase 97 — The remote copies review test uses half its CPU again  · status: done

#### As-built

`copies/test_review_remote_copies.py` uses 52.6% less CPU, with all 29 tests and 167 assertions kept. Three same-time pairs on `/dev/shm`: median CPU 45.8 to 21.7 s, wall 51.8 to 24.8 s. `module_cost.py`: 60.9 to 23.6 CPU s, 771 to 568 processes, 848 to 609 execs. No floor and no architecture proposal.

- `RemoteEntryTests` saves each interrupted mirror once per `(moment, stage)` key: `save_interrupted_mirror` copies the tree and its removal authority into a class seed under `interruption_root`. Later cases call `restore_interrupted_mirror`, which copies them back and registers the mirror again.
- `remove_trees_through_cli` runs the real `copies.main` remote CLI in process through `invoke_cli` (`scripts/production/cli_fixture.py`). It patches `copies.subprocess` only for that call, so no SSH interpreter starts. The two recovery-interruption matrices use it.

**Files:**
- `scripts/copies/test_review_remote_copies.py` — remote copy entry, interruption and recovery tests.

**Gotchas:**
- A restored seed must call `copies.register_remote` again, because the registry lives outside the copied tree.
- Other SSH paths in the module stay real.

### Phase 98 — The merge gate resources test never waits out its hang guard  · status: done

#### As-built

- `SharedCPUPool.acquire` in `scripts/production/merge_gate.py` waits in `select` on the jobserver descriptor and a private signal wakeup pipe (`os.pipe2(O_NONBLOCK | O_CLOEXEC)`, `signal.set_wakeup_fd`). A stop signal wakes the wait when the kernel delivers it to another thread, or when it arrives just before the wait starts. Either case used to leave the gate blocked in `read()` until the 600 s hang guard.
- When the jobserver is readable, `acquire` takes the token through `try_acquire` inside `cancellation.defer_cleanup_signals()`. Another gate can take the token first. The loop then waits again. `try_acquire` keeps the empty-read `GateRefused` and slot ownership.
- `test_merge_gate_suites_resources.py` patches `select.select` and waits on the real `pool.blocking`. `test_stop_during_a_blocking_read_returns_every_owned_slot` has rows `before_wait`, `process` and `sender_thread` (`signal.pthread_kill` to the sender thread). `test_stop_after_blocking_acquisition_returns_the_new_slot_too` has rows `read` and `return`. Every row requires every token to return.
- Measured on copies with a 3 s guard: guard waits 11/40 alone and 1/40 under CPU load before; 0/40 and 0/40 after.

**Files:**
- `scripts/production/merge_gate.py` — `SharedCPUPool.acquire` (owner sdlc devtools-unit)
- `scripts/production/test_merge_gate_suites_resources.py` — the stop and acquire rows

**Gotchas:**
- The wakeup descriptor is set and restored inside `cancellation.defer_cleanup_signals()`. `ExitStack` restores the previous wakeup descriptor before it closes the pipe.

**Ruled out:**
- A signal pipe in the test fixture only: it hides the production race.

### Phase 99 — The Claude assign launcher test file uses half its CPU  · status: done

#### As-built

- `direct_launcher_helpers()` in `scripts/direct/assign_claude_test_support.py` patches `subprocess.run`. It runs the `progress_history`, `phase_reservation`, `worker_state` and `build_folders` CLIs in the test process through runpy and `invoke_cli`.
- Merged output (`stdout=PIPE, stderr=STDOUT`) uses `invoke_cli(..., combined_output=True)` and returns `CompletedProcess(args, code, stdout, None)`.
- The fixture flag `direct_cli_calls: ClassVar[bool] = False` selects the adapter. When it is set, the child source runs inside `with direct_launcher_helpers():` (`child_bootstrap` + `child_source`).
- `run_assignment` runs the child in process, with patched `scripts.direct.__path__` and the assign and assign_claude `SCRIPTS` and `PYTHON` values, unless `process_boundary_for_case` names the case.
- 19 tests and 76 assertions stay; 6 tests keep a real process boundary. `module_cost.py` CPU 49.3 → 14.9 s. Same-load pairs on `/tmp`: CPU 43.4 → 22.4 s (0.517), wall 59.7 → 33.0 s.

**Files:**
- `scripts/direct/assign_claude_test_support.py` — the adapter and the in-process child
- `scripts/direct/test_assign_claude.py` — the launcher tests
- `scripts/direct/test_assign_claude_test_support.py` — the adapter against a real run, 3 capture modes × 2 arguments

**Binds later work:** `test_assign_launcher.py` imports `assign_claude_test_support.py`. A reuse of `direct_launcher_helpers()` from `assign_launcher_test_support.py` imports it inside the function that uses it, to avoid an import cycle. `direct_cli_calls` on the Claude fixture does not change `AssignLauncherFixture`.

**Gotchas:**
- A merged-capture caller must get `stderr=None`; `invoke_cli` merges the streams itself.

### Phase 100 — The director turn-wait hook tests use half their CPU  · status: done

#### As-built

- `DirectorWaitFixture` takes `execution: Literal["direct", "process"] = "direct"`; `director_wait_fixture(*, execution=...)` passes it on.
- The direct path builds a `ConversationPauseFixture`, sets its `root`, and runs the real hook through `execute_script(script, [str(HOOKS / hook)], environment, payload)`. A `subprocess.Popen` patch keeps each child; the fixture reaps each one with `wait(timeout=TEST_HANG_GUARD_SECS)` and restores the SIGALRM handler and ITIMER_REAL.
- Two tests keep `execution="process"`: `test_final_decision_and_gate_lines_start_one_user_wait_and_allow_the_stop` and `test_typed_user_prompt_finishes_the_user_wait_before_conversation_pause`.
- 25 tests and 48 assertions stay. `module_cost.py` CPU 33.3 → 4.0 s, processes 315 → 225, execs 283 → 193, wall 36.1 → 5.7 s. Same-load pairs (TMPDIR on tmpfs, sockets under `/tmp`): CPU 26.1 → 3.9 s (85% less), wall 27.3 → 4.9 s.

**Files:**
- `scripts/hooks/test_direct_turn_wait_hooks.py` — director turn-wait hook tests; the hook runs in the test process by default

**Gotchas:**
- A test that asserts on Stop output or a typed prompt across the process boundary keeps `execution="process"`.

### Phase 101 — The herdr tests use half their CPU  · status: done

#### As-built

- `HerdrTests.setUp` patches `subprocess.run`: a synchronous fake herdr command runs through `run_fake` in the test process. Tests marked `@process_boundary` (from `scripts.production.cli_fixture`) keep a real process.
- `run_fake` replaces the environment when the caller gives `env` and inherits `os.environ` otherwise, as `subprocess` does.
- `StartupClock.advance(seconds)` drives a test clock. The two `LaunchDestinationTests` refusal tests patch `herdr.time` with `SimpleNamespace(monotonic=..., sleep=clock.advance)`, so no ten-second production deadline elapses.
- 370 tests stay, and no assertion is removed. `module_cost.py` CPU 44.1 → 5.6 s, processes 1092 → 122, execs 1069 → 99, wall 72.5 → 6.2 s. Same-load pairs: CPU 26.0 → 5.7 s (78% less), wall 46.6 → 6.2 s.

**Files:**
- `scripts/herdr/test_herdr.py` — herdr library tests; fake herdr commands run in the test process by default

**Gotchas:**
- Three tests keep a real process through `process_boundary`: pane labels, Darwin process identity and an unreadable observation.

### Phase 102 — The verify result environment tests use half their CPU  · status: done

#### As-built

- `test_result_values_distinguish_unset_empty_and_changed_values_in_saved_passes` runs one shared first pass and repeat with `NO_COLOR` and `CLICOLOR` set, under `--filter result_values`. Then, for each name, it sets the value to empty and then unsets it, and each step runs again.
- Real `verify.sh` calls drop from 18 to 16. 7 tests and 29 assertions stay, and no assertion is removed.
- Same-load pairs: /tmp roots, default bytecode cache, CPU 41.2 → 37.7 s (8.3% less); /dev/shm roots, empty bytecode cache, CPU 77.6 → 70.5 s (9.1% less).
- The module is at a CPU floor: real `verify.sh` routing, admission, key and record work (`build_targets.py`, `tree_watch.py`, `admission_client.py` starts). verify-unit owns the target-selection, recorder import and routing boundary proposals for that cost.

**Files:**
- `scripts/direct/test_verify_result_environment.py` — result environment behavior through real `verify.sh` runs

**Gotchas:**
- Bytecode cache state changes the measured CPU by about two times. Compare readings only under the same roots and cache state.

**Ruled out:**
- Direct policy calls for the remaining cases: they cannot prove Cargo input, cache reuse or remote command input.

### Phase 103 — The progress history tests use half their CPU  · status: done

#### As-built

- `test_progress_history.py` runs `phase_table.py` in process: a `subprocess.run` side effect in setUp sends only `phase_table.py` commands to `invoke_cli(phase_table, phase_table.main, ...)`; every other command runs as a real process.
- Findings calls use `invoke_findings`, and recorder calls such as `phase-count` use `invoke_recorder`. setUp seeds the interpreter cache with `seed_interpreter_cache`.
- setUpClass builds one seed Git repository (`git init -b feature/rubric`). setUp copies it with `shutil.copytree`.
- Real processes stay for concurrent writers, cold imports and the recorder refusal. All 286 tests, 1,020 assertion rows and 6 embedded assertions are kept.
- CPU under module_cost (no bytecode writes): 61.5 -> 26.1 s sequential, 41.8 -> 17.7 s pair median (57.6% less); processes 2124 -> 1757; execs 2231 -> 1871. Pairs on `/tmp` with a warm bytecode cache: 24.8 -> 17.1 s (31% less).

**Files:**
- `scripts/direct/test_progress_history.py` — progress history recorder tests

**Gotchas:**
- `invoke_cli` ignores the `timeout` argument of the routed `phase_table.py` calls.
- Fewer child starts save more CPU with no bytecode writes than with a warm cache. State the bytecode condition with each measurement.

### Phase 104 — The AWS box tests use half their CPU  · status: done

#### As-built

- `test_box.py` runs the fake aws and ssh tools in process. setUp replaces `aws_target.subprocess` with a namespace whose `run` is `run_tool`, except for cases marked `@process_boundary`.
- `run_tool` resolves the tool with `shutil.which`. A tool in the test's own `bin` folder runs the compiled fake source (`FAKE_CODE`) through `invoke_cli`; any other tool runs through the real `subprocess.run`. It sets `result.args` and calls `check_returncode` when `check` is set.
- `@process_boundary` keeps a real process for stdin and exit-status cases, such as the SSM stdin key test and the refusal stderr test.
- All 61 test bodies and 337 assertions are kept. 46 moved cases fail when the production function under test is broken. `test_deploy.py` passes.
- CPU in worker pairs on tmpfs with no bytecode writes: 136.1 -> 9.2 s pair median (93.2% less); 98.4 -> 8.7 s sequential; processes 1296 -> 150; execs 1297 -> 151. Pairs on `/tmp` with a warm bytecode cache: 24.3 -> 3.2 s CPU (86.8% less), 24.5 -> 3.4 s wall.

**Files:**
- `scripts/aws_target/test_box.py` — box command tests; fake tools run in process

**Gotchas:**
- `invoke_cli` restores signal handlers and changes the process cwd, environment and streams. Call it only for sequential calls on the main thread.

### Phase 105 — The change page tests use half their CPU  · status: done

#### As-built

- `test_change_page.py` builds one seed Git repository and copies it for each test.
- setUp patches `subprocess.run` with a `run` side effect. A main-thread call of a test-owned CLI entry runs in process through `invoke_cli`. A call from any other thread, from a `@process_boundary` case, or for another command runs through the real process.
- `serve.py` answers HTTP calls on worker threads, so CLI calls made inside an HTTP request keep their real `change_page.py`, `change_review.py` and `feature_log.py` processes.
- 7 `@process_boundary` tests keep a real process. All 139 tests and 829 assertions are kept.
- `module_cost` on a copy of `befc1a04a`: 30.7 -> 25.7 CPU s; processes 3040 -> 1001. `change_review.py` keeps 55 starts and 13.4 CPU s from HTTP-thread calls.
- Same-load pairs against `befc1a04a`: `/tmp` with a warm bytecode cache 23.5 -> 17.7 CPU s (24.6% less); `/dev/shm` with no bytecode writes 36.9 -> 18.0 CPU s (51.2% less).

**Files:**
- `scripts/review_links/test_change_page.py` — change page tests; seed repository copy and main-thread in-process CLI calls
- `docs/plans/builds-natest-next.md` — Floors row for the change page tests

**Gotchas:**
- `invoke_cli` changes process state. Use it only on the main thread; a call from an HTTP worker thread keeps a real process.
- The warm-cache floor is `change_page.py` starting `change_review.py` and `feature_log.py` as child processes. An in-process call in production removes about 10 CPU s; sdlc owns that change.

**Ruled out:**
- Queueing HTTP worker-thread CLI calls onto the main thread: it removes the process boundary that the HTTP path needs.

### Phase 106 — The memory admission tests use half their CPU  · status: done

#### As-built

- The config fault tests write a complete config with `write_memory_config` and change only the selected key; a missing key passes `None`. The real reader still recovers the committed value of that key through Git.
- `RepositoryHistoryTests.setUpClass` builds one initialized seed repository (`repository_seed`); `checkout()` copies it with `shutil.copytree` for each test.
- The queue client runs from a generated `queue-client.py` file (`TEST_QUEUE_CLIENT`), built from the source of `queue_leave_client_main`. The real client, shell and socket boundaries stay.
- `ShellTests.test_invoke_twice_with_temporary_home` calls `allow_next_start()` before each shell run.
- All 375 tests and 1194 assertions are kept. Processes: 11100 -> 1614.
- Same-load pairs against `8cd6189b8`: `/tmp` with a warm bytecode cache 19.5 -> 10.2 CPU s (47.8% less); `/dev/shm` with no bytecode writes 26.7 -> 10.1 CPU s (62.1% less).

**Files:**
- `scripts/lint/test_memory_admit.py` — memory admission tests; direct config writes, seed repository copy, generated queue client
- `docs/plans/builds-natest-next.md` — Floors row for the memory admission tests

**Gotchas:**
- `write_config_fault` stays in `memory_test_support.py`: `mac_test/test_offload.py` and `buildlog/test_parse.py` use it.
- The warm-cache floor is the real admission client start at each shell boundary.

**Ruled out:**
- A source-stamp path change in the queue client: about 0.5 CPU s (3%) of gain, with a path-equivalence risk across platforms (showrunner, 2026-11-09).

### Phase 107 — The change page tests drop the processes kept at the floor  · status: done

#### As-built

- `test_change_page.py` no longer patches `subprocess.run` with an adapter. devtools `52256c239` makes `change_page.py` call `change_review` and `feature_log` in its own process, so the adapter had no route left.
- Five tests lost obsolete `@process_boundary` marks; none of them reaches `self.command`. Two marked tests keep six real `change_page.py` starts: exit status, saved state across restarts, and publication from startup paths.
- All 139 tests and 832 assertions are kept. Processes: 879 -> 879.
- The phase base `ea13a357b` was already at the floor. Worker pairs: `/dev/shm` with no bytecode writes 10.384 -> 10.388 CPU s; `/tmp` with a warm bytecode cache 7.022 -> 7.004 CPU s. No gain is claimed.

**Files:**
- `scripts/review_links/test_change_page.py` — change page tests; adapter and five marks removed
- `docs/plans/builds-natest-next.md` — Floors row for the change page tests

**Gotchas:**
- A floor that waits on another unit's change needs a remeasure when that change reaches builds; the gain can already be taken.

**Ruled out:**
- A deferred `feature_log` import in `change_page.py`: no CPU gain in three pairs per condition.
- The architect's reword of the Phase 106 Floors row: the showrunner said to keep that row as it is.

### Phase 108 — The hook dispatch tests use half their CPU  · status: done

#### As-built

- `CopyGuardDispatchTests.dispatch_cases` sends a list of Bash payloads through the real `hook_dispatch.main` and the registered hooks in one isolated main-thread driver process. `invoke_cli` captures each case's return code, stdout and stderr. A driver crash fails the test with the driver stderr.
- Three matrix tests use it: registered dispatch, interpreter vectors with unresolved programs, and recorded commands. Real dispatcher process starts stay for the refusal, pass and first unresolved case.
- All 39 tests, 136 matrix cases and 95 assertions are kept. Sequential `module_cost`: 47.1 -> 13.4 CPU s, processes 411 -> 280.
- Director pairs on base `5db3e42fd`: `/tmp` with a warm bytecode cache 26.9 -> 10.3 CPU s (62% less); `/dev/shm` with no bytecode writes 36.7 -> 12.2 CPU s (67% less).

**Files:**
- `scripts/hooks/test_hook_dispatch.py` — hook dispatcher tests; `dispatch_cases` groups matrix cases in one driver

**Gotchas:**
- Cases in one driver share `sys.modules`. `hook_dispatch._execute` loads each hook as a fresh module, so hook globals do not carry; keep HOME, PATH and cwd the same for all cases of one driver.

### Phase 109 — The sender guard folder goes when its test module ends  · status: done

#### As-built

- `forbid_real_sender()` makes the `sender-guard-` folder with `unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="sender-guard-"))`, so the folder goes when its module ends. No `atexit` registration and no signal handler exist.
- A module cleanup records the result in the in-memory `real_sender_started` value, restores `TEST_SENDER_GUARD` to its value before the install and resets `refusal_marker`. A later module in the same process makes its own folder. The record is never a file.
- `real_sender_was_started()` returns `real_sender_started` or the existence of the installed marker file. `module_run.py` calls it, and a module that started the real sender exits 1 with `<pattern>: started the real scripts/message/send.py`.
- A `TEST_SENDER_GUARD` value from a parent process makes no folder, and the module cleanup keeps that value.

**Files:**
- `scripts/message/session_send_test_support.py` — guard install, module cleanup, outcome record
- `scripts/test_times/module_run.py` — reads the outcome through `real_sender_was_started()`
- `scripts/test_times/test_module_run.py` — `setup_exit` row; cleanup and no-folder assertions in the runner fixtures
- `scripts/message/test_session_send.py` — `GUARD_PROBE` asserts the marker reset and the kept inherited value

**Gotchas:**
- Module cleanups run in reverse order. The record step registers after the folder context, so it runs before the folder goes.
- A `SystemExit` in `setUpModule` ends the module before its cleanups run. The marker file still exists at that time, so `real_sender_was_started()` reads both sources.

**Ruled out:**
- A guard for a test that runs a second in-process `unittest` runner: no test does this, and module cleanups are process-wide in `unittest`.

### Phase 110 — The nightly type check is a footnote under the slowest modules list  · status: done

#### As-built

- `show.py top` in the `~/.claude` repository ranks test modules only. `types/basedpyright` takes no rank, no `--limit` slot and no share of the `sum of median CPU` line.
- After the sum line, one footnote gives the type check's latest passed run: `types/basedpyright runs nightly, so it is not ranked: last run <cpu> CPU s, <wall> s`. With no qualifying run, no footnote prints.
- The footnote reads the same history query as a module: host, configured checkout, age limit, status 0, no restart, not aborted.
- The `module`, `suites` and nextest views are unchanged, and the gate still records the type check.

**Files:**
- `scripts/test_times/show.py` — ranked rows and the footnote
- `scripts/test_times/test_show.py` — the limit, the sum, the footnote values and the history filters, in three existing tests
- `commands/test_times.md` — the `top` description

### Phase 111 — A targeted test runs only what the unit's own change can reach  · status: done

#### As-built

- `select_affected` in `scripts/production/affected_modules.py` builds its base candidates from the certified base, when one exists, and `git merge-base HEAD refs/remotes/origin/<branch>` for each branch of `landing_branches` in `config/merge_gate.conf`. A missing ref or a branch with no common ancestor gives no candidate.
- It compares each distinct commit once and takes the candidate with the fewest changed paths. On a tie the certified base comes first, then the config order. With no candidate the result is `FullSuite("no certified base")`.
- A landing candidate is a `CertifiedBase` with its committer time, so `report_selection` prints it unchanged. Each landing passed a merge gate that runs all modules, so landed work is not this unit's change.
- `SuiteMode.MERGE_GATE` still runs all modules. Dirty paths, removed-file facts, the module rules and the fact cache are unchanged, and `merge_gate.py` and `cloud_gate.py` take no edit.
- Replay of 19 landings on `builds`: the old rule selects a median 692 of 743 modules and 5193 CPU s, and the new rule a median 6 modules and 78 CPU s (mean 72 modules, 642 CPU s).

**Files:**
- `scripts/production/affected_modules.py` — the base choice
- `config/merge_gate.conf` — `landing_branches`
- `docs/as-built/merge-gate-and-test-speed.md` — the base rule, its reason and the fallback
- `scripts/production/test_affected_modules.py` — landing bases, a merge with a landing branch, a dirty file at the tip, and candidate priority
- `scripts/production/test_targeted_test.py` — the fixture sets a private branch list

**Gotchas:**
- An edit of `config/merge_gate.conf` alone selects 429 modules through the approved transitive config rule.
- A missing `landing_branches` key gives a full suite through the graph-error result.

**Ruled out:**
- The import closure in place of the same-folder rule: replay selects more modules (596 against 426 on one 39-file run).

### Phase 112 — A targeted test skips folder neighbors that do not name the changed file  · status: done

#### As-built

- In `select_affected` in `scripts/production/affected_modules.py`, a changed non-test Python file selects a test module of its folder only when that module's text holds the file's stem as a whole word. Imports, strings and comments each count. Removed files count.
- The selector reads the text only for a module in such a folder that no earlier rule selected. A read or decode error gives the existing graph-error result.
- The other module rules, the base choice and the fact cache are unchanged.
- Replay of 19 landings on `builds`: mean 91 to 68 modules, mean 768 to 590 CPU s, median 77 to 64 CPU s. With no folder rule at all the mean is 67 modules and 581 CPU s.

**Files:**
- `scripts/production/affected_modules.py` — the folder rule
- `scripts/production/test_affected_modules.py` — the changed rows and the new rows
- `scripts/production/test_targeted_test.py` — the fixture's folder neighbor names the changed file
- `docs/as-built/merge-gate-and-test-speed.md` — the fourth rule

**Gotchas:**
- A test that reaches a changed sibling only through a helper, and does not name it, is not selected. The merge gate still runs it.
- The transitive config rule now holds most of the targeted cost: two `config/lint.conf` edits ran 580 modules each, 86% of the replay's CPU. A question to the user about it is open.

**Ruled out:**
- A measured per-module file map: the name check keeps nearly the same gain with much less work.
- Config selection by changed key: replay gain is small (590 to 569 CPU s), because `scripts/lint/sweep.py` alone reaches 477 test modules by imports.

### Phase 113 — A private admission server costs less to start and to keep running  · status: done

#### As-built

- `ObservedAdmissionServer` in `scripts/build_queue/admission_test_support.py` keeps one class-level record of source paths, keyed by the count of `sys.modules`. A fixture start with an unchanged count stamps the kept paths and resolves none.
- `SERVING_POLL_SECONDS` is 0.05. `serve()` marks its thread with `serves_loop`, and `serving()` wakes the loop at stop through `wake_loop`.
- `loop_turn` takes `turn_gate` at depth 0, wakes the loop when the caller is not the loop thread, then takes `loop_access`. A nested call skips `turn_gate`.
- `wake_loop` and `close` both hold `wake_lock`, so a wake cannot write a descriptor that a restart closed.
- Same-load measurement, three rounds: setup plus close 13.4-13.7 ms to 6.0-6.3 ms, idle loop 1.8-3.3 ms/s to 1.1-1.7 ms/s, median turn wait 7.04 ms to 0.02-0.03 ms. Gate estimate: about 27 of 3,056 CPU s.

**Files:**
- `scripts/build_queue/admission_test_support.py` — the poll value, the path record, the turn gate and the wakes

**Gotchas:**
- Shared fixtures are a small part of a gate. Python child processes are 57% of gate CPU, and the helper chain per `verify.sh` call is about 18%.

**Ruled out:**
- Rewriting the process scans with `os` calls: it saves 23%, because the kernel read of each process environment is 77% of a scan.

### Phase 114 — A test that starts Python for one function stops loading what the function does not use  · status: done

#### As-built

- `test_each_module_uses_a_temporary_log` in `scripts/buildlog/test_index.py` runs one `lib/py -c` parent. The parent imports each production module named on its command line, with no `try`, then forks one child per test module. Each child imports its test module and prints `store.root()`. The production list comes from the folder listing, without `test_*.py`, `*_test_support.py` and `__init__.py`. Children run one at a time, so wall time rises from 7.1 s to 16.0 s and CPU falls.
- `CliWork`, `MeasuredCliRun`, `probe_cli` and `measure_cli_work` live in `scripts/buildlog/cli_probe_test_support.py`. `test_report.py` and `test_mac_report.py` import them. The host is read in the parent under `mock.patch.dict(os.environ, environment, clear=True)`.
- `configured_host_cli` in `test_memory_window.py` receives `configured_local_host()!r` from the parent, and its bootstrap imports only `store`.
- The fake child in `scripts/mac_test/test_linux_runner.py` matches `argv[1] == "-c"` with `sweep.sweep_workspace` in `argv[2]`, and yields to `use_real_sweep`. Four tests keep `use_real_sweep = True`.
- Same-load pairs, three rounds, median CPU s: `test_index` 30.7 to 12.0, `test_linux_runner` 27.3 to 13.3, `test_report` 24.8 to 23.1, `test_mac_report` 15.7 to 12.8, `test_memory_window` 7.6 to 7.5; total 106.1 to 68.7. The test names and assertions are the same.

**Files:**
- `scripts/buildlog/test_index.py` — the preloaded parent and its forked children
- `scripts/buildlog/cli_probe_test_support.py` — the shared CLI probe helpers
- `scripts/buildlog/test_report.py`, `scripts/buildlog/test_mac_report.py` — use the shared helpers
- `scripts/buildlog/test_memory_window.py` — the small CLI bootstrap
- `scripts/mac_test/test_linux_runner.py` — the fake child match

**Gotchas:**
- Index isolation must keep a separate test-module import in each child. Sharing that import removes what the test proves.
- Floors per site, by the largest import: `scripts.buildlog.report` 0.41 s, `scripts.buildlog.memory` 0.19 s, style `queue_place` 0.146 s, statusline `update_registration` 0.30 s, `scripts.accounts.accounts` 0.12 s. Each lower cost needs a production import change.
- Blanket no-op helpers in `verify.sh` make every test red. Per helper, `record.py` and `progress_history.py` stay green at 171 CPU s per gate, `tree_watch` fails four lint scope tests, and `step_record` is required.

**Ruled out:**
- A style CLI helper split: 206-249 ms per start against 225-247 ms, because the fake must import `queue_place`.
- Bytecode work: compiling the whole tree costs 3.4 CPU s, and main-script compile across all starts costs 67.3 CPU s.
- A preloaded Python start server: tests inspect real process trees, signals and process groups.
- A test-only path in `verify.sh`: it breaks the one-way rule.

### Phase 115 — Measurements show how much CPU each cheaper Python start saves, and which tests each breaks  · status: done

#### As-built

- This phase is research. No repository file changed for it, and no prototype landed.
- Each start variant has an estimate: the paired per-start CPU difference of the top 20 commands, multiplied by the start counts of the baseline survey. The estimates cover startup, imports and compile for those 20 commands only.

| Variant | CPU s saved per gate | At cloud factor 1.62 | New failures |
| --- | ---: | ---: | --- |
| Preloaded parent | 474.5 | 768.7 | 36 entries, 7 modules missing |
| `-S` | not established | not established | 49, and two 1,800 s timeouts |
| `-I` | 7.5 | 12.1 | 130 entries, 16 modules missing |
| `-I -S` | 26.4 | 42.7 | 139 entries, 15 modules missing |
| Warm bytecode | 19.1 (14.8 net) | 31.0 | 0 |
| Thin entry scripts | 80.3 | 130.1 | 136 entries, 2 modules missing |
| Delayed shared imports | 186.7 | 302.4 | 0, and 1 module incomplete |

- A native survey of 740 of 744 modules records 4,975 CPU s. The interpreter alone costs 13.6 ms per start, 8.6 with `-S`, 12.6 with `-I` and 7.95 with both.
- The routes that start Python: `lib/py` 22,281 execs, an absolute path, `sys.executable` or a shebang 11,885, Python on `PATH` 2,791, and other absolute paths 1,160.
- One `progress_history.py` start costs 40 ms for standard-library imports, 140 ms for repository imports and 50.6 ms for main-script compile. Its large dependencies are `plan_history`, `session_staff` and `phase_reservation`.
- The delayed-imports pilot used the standard-library `LazyLoader` over 309 production modules. It saved 100.5 CPU s across 58 matched passing modules, 1,610.1 to 1,509.6.

**Files:**
- `docs/plans/builds-natest.md` — this record

**Binds later work:**
- Delayed shared imports is the only variant that keeps tested behavior and has a large saving. It lands in the small form, with one start path for tests and real use.
- `scripts/direct/test_review_launcher.py` timed out under the pilot, and its cause is not known.
- The typing and thread behavior of the pilot's `LazyLoader` are not verified.

**Gotchas:**
- One whole-gate pair takes 45 minutes and about 10,000 CPU s.
- The whole-gate confirmation of the preloaded parent stopped with SIGTERM twice, at 94 of 744 modules. The sender is not known.
- `-S` runs need the startup hook. Without it, a pair shows hook failures, so its raw difference of 131 CPU s is not a saving.
- One failure entry can be a module import failure and not one test.
- A process name can hold invalid UTF-8 bytes, so a measurement tool must decode with replacement.

**Ruled out:**
- A preloaded parent: it breaks process ancestry, PID ownership, signals, process groups, startup hooks and pipe ownership.
- `-S`, `-I`, `-I -S` and thin entry scripts: 49 to 139 new failures for 7 to 80 CPU s.
- Warm bytecode: 14.8 CPU s net, which is too small to justify a preparation step.

### Phase 116 — A targeted test run selects every test that reads a changed file as text  · status: done

#### As-built

`names_changed_file(graph, path, changed, folder_names)` in `scripts/production/affected_modules.py` decides whether a test names a changed file as text. A source names the file when one of its tokens equals the whole path, or when a token equals the base name and the source sits in the file's folder or holds a token equal to the folder name. The sources of a test are the test module and each `*_test_support.py` module it reaches through test-support imports; production modules are not followed. `select_affected` builds `folder_names` from the changed paths, so a file at the repository root matches by whole path only. The rule uses the existing tokens and imports: the extractor, `CACHE_FORMAT_VERSION` and `EXTRACTOR_VERSION` are unchanged, and the selector adds no parse and no Git process.

Replay over the last 20 first-parent merges on `origin/builds`, one graph from the current tree: a mean of 16.45 added modules per landing and a maximum of 107 (73 to 180, and 20 to 127). No merge loses a module. The changed set `{scripts/direct/verify.sh}` selects 147 modules, 4 before, and includes `direct/test_verify_lint_output.py`.

**Files:**
- `scripts/production/affected_modules.py` — `names_changed_file` and its call in `select_affected`
- `scripts/production/test_affected_modules.py` — rows in `test_complete_path_tokens_select_only_the_test_that_names_the_path`
- `docs/as-built/merge-gate-and-test-speed.md` — selection rule 3 and the summary

**Gotchas:** A name used only by a fake command also selects the test; the largest additions come from `build_targets.py` and `targets.py` names in verify test-support modules. A folder scan does not name a file: 26 direct test modules scan repository folders, and `targeted_test.py --full` is the full-coverage check for those changes.

**Ruled out:** following production modules for names, because `test_indirect_path.py` must stay unselected; a new source fact or cache version.

### Phase 117 — Scripts and tests start faster because the heaviest shared imports load only when used  · status: done

#### As-built

Four shared imports load at the function that uses them: `unit_lookup` in `read_production` of `scripts/direct/phase_table.py`, `findings` in `_review_trial` of `scripts/direct/progress_history.py`, and `offload` and `buildlog.sync` in each function of `scripts/mac_test/mac_test.py` that uses them. `mac_test.py` keeps `offload` under `TYPE_CHECKING` for its annotations. A whole-gate pair at the same load, phase base against the change, measured 5161.3 to 5122.7 CPU s: 38.7 CPU s saved per gate, above a modeled noise of 26.6 s. Both sides ran 746 modules and 18,556 tests with no missing result and no signal stop.

**Files:**
- `scripts/direct/phase_table.py` — delayed `unit_lookup` import
- `scripts/direct/progress_history.py` — delayed `findings` import
- `scripts/mac_test/mac_test.py` — delayed `offload` and `buildlog.sync` imports
- `scripts/copies/test_review_remote_copies.py` — patches `scripts.mac_test.offload`, the package import target

**Gotchas:** A test that patches a delayed import patches the package attribute, not the old module-level name. Shared import costs overlap, so a ranking by single-import CPU overstates the saving by about half. Readiness-deadline tests can error under whole-gate load on either side of a pair. The SIGTERM that stopped earlier whole-gate runs came from the user systemd manager, through the preloaded design's scope cleanup.

**Ruled out:** a repair for the `test_review_launcher.py` timeout, because it did not reproduce; deferral of imports below 5 CPU s per gate.

### Phase 118 — The test_times report tests pass on every date  · status: done

#### As-built

`REPORT_PROCESS` in `scripts/test_times/test_show.py` replaces the report module's `datetime` with a subclass whose `now` returns the time in `TEST_REPORT_EPOCH`. `report_process` sets `TEST_REPORT_EPOCH` to `EPOCH + 300`, the time the in-process `ReportTime` returns. The report child and the in-process tests use the same fixed clock, so the module passes 33 of 33 tests on every date. The first-report test expects the same-day stamp `rows as of 09:30 EST`; the module-report stamp test keeps the other-day stamp.

**Files:**
- `scripts/test_times/test_show.py` — the report child's fixed clock

**Gotchas:** A patch of `show.datetime` in the parent does not reach a child process; every child report needs `TEST_REPORT_EPOCH`. A fixed fixture date with the seven-day `TOP_MAX_AGE_DAYS` window fails seven days after that date when the clock is real.

**Ruled out:** fast track for this file, because it refuses Python files that import `scripts/production/staff.py`.

### Phase 119 — A targeted test with no selected module ends at once and starts no cloud box  · status: done

#### As-built

A targeted test with no selected module ends at once and starts no cloud box. With requested type checks, it runs them locally.

- `select_targeted_modules(repo, tested_tree, modules, *, source="tests-only")` in `merge_gate.py` is the one targeted selection. It returns the selection and its `PassedTreeLedger`.
- `TreeSelection(paths, tree)` holds the selected paths and the Git tree that the selection read. `AllModules` asks for every discovered module.
- `run_gate_suites` selects before `cloud.route`. An empty selection reuses or records its ledger pass, records the gate run, and returns a certified `GateRun` with no modules.
- `cloud_gate.prepare` takes `selected: AllModules | TreeSelection`, and raises `GateRefused` before any request or bundle when its snapshot differs from `selected.tree`. `run_cloud` includes the modules and the selection tree in its identity.
- A local fallback calls `run_suites` without `selected`, so it selects again against its own tree.

**Files:**
- `scripts/production/merge_gate.py` — selection, `TreeSelection`, `CloudGateRoute`, the empty return.
- `scripts/aws_target/cloud_gate.py` — the tree check and the selected paths.
- `scripts/production/test_merge_gate_suites.py`, `scripts/aws_target/test_cloud_gate.py` — empty selection, tree change during reservation, and fallback rows.

**Binds later work:** a queue merge-gate step merges builds first, keeps selection before `cloud.route`, and keeps the empty return, requested local type checks and fallback selection.

**Gotchas:** the cloud reservation can wait, so a fact computed before it must carry its tree. The targeted test runs main's gate code, so a real cloud run of the empty path is unproved until this code is on main.

**Ruled out:** passing the old selected paths to the local fallback.

### Phase 120 — Test fixtures stop starting Python to check the version  · status: done

#### As-built

A whole gate starts 997 interpreter version checks instead of 3,351. At a paired cost of 20.83 ms per check, this removes about 49 CPU s per gate on natedev and about 78 on a cloud box.

- `scripts/lib/py` runs its version check (`new_enough`) when the interpreter cache file is absent or `CLAUDE_PYTHON` is set. A set `CLAUDE_PYTHON` skips the cache.
- `interpreter_cache_environment(cache_home)` in `scripts/lib/py_floor_test_support.py` seeds the cache with `seed_interpreter_cache` and returns `{"XDG_CACHE_HOME": ...}` for a fixture's environment.
- Fixtures that start scripts through the launcher in a temporary home seed the cache. Fixtures that set `CLAUDE_PYTHON` only to find Python drop it, and pop an inherited value inside their `patch.dict`.
- These fixtures keep their interpreter setting because their tests check it: the hold family (its shell reads `PY=$CLAUDE_PYTHON`), observer and stub interpreters, the floor, root and shim fixtures, cold-cache and too-old tests, and the explicit interpreters of the override-guard, settings and merge-checkpoint fixtures.

**Files:**
- `scripts/lib/py_floor_test_support.py` — `seed_interpreter_cache`, `interpreter_cache_environment`.
- Test modules and support files in `scripts/` agents, build_hold, build_queue, build_targets, direct, hana_shot, hooks, lib, lint, mac_test, message, production, review_links, settings, style, test_times, usage, whoami and worktree — seed or drop per fixture.

**Binds later work:** the approved `scripts/style/style_sync.py` ledger change (one `style_ledger.open_ledger` around the `lint` record loop, `RuleValidationError` and `sqlite3.Error` in the `except`, no `LEDGER` constant or `diagnostic_file` write) is not in this phase.

**Gotchas:** an inherited `CLAUDE_PYTHON` makes a seeded cache useless; pop it inside the fixture's `patch.dict` so cleanup restores it.

**Ruled out:** a test-only start path in `scripts/lib/py`; a whole-gate paired timing for this gain, because its noise is about 27 CPU s.

### Phase 121 — Board helpers and the style lint record stop starting Python  · status: done

#### As-built

`flatten()`, `lock_guard()` and the `style_sync.py lint` record loop start no Python process. The estimated saving is about 42 CPU s per gate on natedev: 28.4 from the two board helpers (paired per-call cost times the Phase 115 whole-gate call counts) and 13.5 from `style/test_style_sync.py` (median 44.0 to 29.5 CPU s in `module_cost.py` pairs).

- `flatten()` in `scripts/direct/board.sh` uses bash parameter expansion. It replaces newline, CR and tab with a space, removes each character outside `[[:print:]]`, and cuts to `MAX_MESSAGE_CHARS` characters. It pins a UTF-8 locale in a `local LC_ALL` (C.UTF-8, then en_US.UTF-8, then UTF-8), so text keeps its non-ASCII characters in a C or empty caller locale.
- `lock_guard()` opens descriptor 9 in the shell and takes `flock(LOCK_EX|LOCK_NB)` with one perl call; perl exits 75 when the lock is busy. The shell keeps the lock after perl exits. The return codes do not change. It finds perl on PATH, then at `/run/current-system/sw/bin/perl` and `/usr/bin/perl`, as `scripts/lib/py` does for python3, so a caller with a cut PATH (`test_verify_lint_tool_failures`) still gets the guard.
- `style_sync.py lint` opens `style_ledger.open_ledger(repo)` once, only when records exist, and calls `ledger.lint_record` per record. `main` also catches `rule_catalog.RuleValidationError` and `sqlite3.Error`. The `LEDGER` constant and the diagnostic file are gone; `style_ledger.py lint-record` stays.

**Files:**
- `scripts/direct/board.sh` — `flatten`, `lock_guard` (owner sdlc).
- `scripts/direct/test_board_text.py` — Unicode and limit rows in the inherited, C and no-locale cases.
- `scripts/style/style_sync.py`, `scripts/style/test_style_sync.py` — in-process lint records (owner style unit).
- `docs/as-built/build-memory-admission.md` — the perl guard line.

**Gotchas:** bash `[[:print:]]` and `${#text}` follow the locale; a launchd job or an `env -i` child has none. perl resolves from the `verify.sh` PATH: `/run/current-system/sw/bin/perl` on natedev, `/usr/bin/perl` on the Mac. The locale rows did not run on the Mac (SSH timed out).

**Ruled out:** a whole-gate paired timing for this gain, because its noise is about 27 CPU s.

### Phase 122 — Progress records start faster because the staff and plan imports load only when used  · status: done (declined)

#### As-built

Declined by the builds showrunner on 2026-11-10: the gain is under the 30 CPU s per gate bar. Checkpoint `8c9858589` was reverted by `25ec7c5ef`; the code is unchanged.

- Change measured: `progress_history.py` and `plan_history.py` imported the staff, plan, reservation and worker modules inside the functions that use them, with type-only imports under `TYPE_CHECKING`.
- `import scripts.direct.progress_history` went from about 87 ms to about 45 ms.
- Paired CPU per start, minimum of 30 pairs on natedev under load: `start-wait` 132.5 to 106.2 ms, `finish-wait` 136.1 to 108.3, `start-activity` 132.7 to 108.3, `finish-activity` 133.7 to 105.0, `review-trial` 137.0 to 115.6. The saving is 21-29 ms per start, about 20 CPU s per gate at 772 starts.
- The probe estimate (about 47 ms per start) was too high: every state read still loads `staff` (about 17 ms) for the run owner, and `models_registry` (about 14 ms) loads for a module constant.

**Ruled out:** a recorder import phase while every state read needs `staff`; a larger gain needs a recorder that does not resolve the owner through staff on each start.

### Phase 123 — A changed shell script selects the tests of the scripts that call it  · status: done

#### As-built

A changed shell script now selects the tests of every script that calls it, directly or through other scripts. A `board.sh` change selects `test_verify_lint_tool_failures`, the test the Phase 121 repair missed.

- `script_callers` in `scripts/production/affected_modules.py` seeds from the changed scripts (non-Python files under `scripts/` that end in `.sh` or have an execute bit, removed `.sh` files included). It adds each script that calls a member until no new caller is found.
- `calls_script` counts a call by the test rule (`names_path`: the full path, or the name with its folder), by a token that ends in `/` and the full path, or by a token that ends in `/` and the name in the caller's own folder (`"$SCRIPT_DIR/board.sh"`).
- Tests select by the unchanged test rule against the changed files plus the closure. Python files are not callers. Script text is read only when a changed script exists; the fact cache does not change. The closure costs 40-50 ms per selection.
- Selection, before and after, of 745 modules (recorded median CPU, full suite 5,075 s): `board.sh` 117 to 264 modules and 1,358 to 2,905 CPU s; `lint` 152 to 264; `build_hold/cargo` 115 to 267; a Python-only change 5 to 5. About 260 tests run `verify.sh`, which sources `board.sh`.

**Files:**
- `scripts/production/affected_modules.py` — `path_tokens`, `folder_names_of`, `names_path`, `is_script`, `calls_script`, `script_callers`.
- `scripts/production/test_affected_modules.py` — the call-chain test, with sibling, full-path, executable, fragment, other-folder and Python rows.
- `docs/as-built/merge-gate-and-test-speed.md` — the targeted selection lines.

**Gotchas:** `~/.claude/scripts/lib/py -m` imports main's code from a worktree; run local tests with the worktree's `scripts/lib/py`.

**Ruled out:** Python files as callers (a `board.sh` change would select 521-575 modules). A changed Python file that a shell script runs still selects only its importers and the tests that name it.

### Phase 124 — Test modules start faster because three test-support files load their heavy imports only when used  · status: done

#### As-built

Three test-support files load their heavy imports at the function that uses them, in the phase 117 form. `memory_test_support.py` imports `read_memory_config` in `admission_configuration_fixture`. `queue_fixture.py` imports `roster` and `UnitLabels` in `QueueFixture.__init__`, and `head_facts` and `queue_view` in `model`; it keeps `queue_view` and `UnitLabels` under `TYPE_CHECKING`. `admission_test_support.py` imports `step_estimator` in `history`. A paired import scan of 745 gate test modules, phase base against the change, measured 149.8 to 117.0 and 143.2 to 115.2 CPU s: about 30 CPU s saved per gate. 440 modules load less, and the classes built fell from 428,232 to 322,648. The targeted gate passed 109 of 109 modules.

**Files:**
- `scripts/lint/memory_test_support.py` — delayed `admission_records` import
- `scripts/build_queue/queue_fixture.py` — delayed `roster`, `unit_labels`, `head_facts` and `queue_view` imports
- `scripts/build_queue/admission_test_support.py` — delayed `step_estimator` import

**Gotchas:** Dataclass creation is about two thirds of test-module import CPU, so a cut is worth the classes it skips. `-X importtime` names only the first loader of a module; use paired CPU scans to rank a cut.

**Ruled out:** a dataclass code cache in the module runner, because it replaces a private stdlib name; a delayed `pane_record` import in `staff_test_support.py`, because its isolation patches `RECORD_DIR` only when that module is already loaded.

### Phase 125 — Message sends and test modules start faster because roster, pane records and unit lookup load the herdr client only when they call it  · status: done

#### As-built

New `scripts/herdr/herdr_types.py` holds the one definition and the one import path of `HerdrFailure`, `HerdrMissing` and `NATIVE_ID_MARKS`. `herdr.py` imports them for its own use and does not re-export them; all 53 caller files, production code and tests, read them from `herdr_types`. `roster.py`, `pane_record.py` and `unit_lookup.py` take `HerdrPlace` from `place.py`, keep annotation-only names under `TYPE_CHECKING`, and import `herdr` in each function that calls the client. Importing any of the three loads no `scripts.herdr.herdr`. A paired import scan of 745 gate test modules found 201 modules that load less, and the classes built fell from 322,685 to 304,696. Those modules saved 8.3 and 5.8 CPU s, about 7 CPU s per gate. A roster read, which each `send.py` roster lookup pays, saved 31-41 ms of a 258-302 ms median at host load above 40.

**Files:**
- `scripts/herdr/herdr_types.py` — new; failure types and native ID marks
- `scripts/herdr/herdr.py` — imports the moved names; no re-export
- 53 caller files across `production`, `herdr`, `agents`, `message`, `accounts`, `hooks`, `direct`, `lib` and `hana_instances` — read the moved names from `herdr_types`
- `scripts/message/roster.py`, `scripts/agents/pane_record.py`, `scripts/production/unit_lookup.py` — delayed `herdr` imports
- `scripts/herdr/test_herdr.py`, `scripts/production/unit_status_test_support.py` — isolated-copy lists add `herdr_types.py`
- `scripts/production/test_unit_lookup.py` — reads `unit_lookup.HerdrPlace`

**Gotchas:** One owner switches all callers: a re-export kept for old callers is a forbidden shim (builds, 2026-11-10). `staff.py` loads `herdr_types` through its lazy `import_module` form. A test that copies `herdr.py` to an isolated folder must also copy `herdr_types.py`. `send.py` loads `roster` lazily, so its bare start does not change. The `-X importtime` self cost overstated the gain by about half, because other paths still load part of the same closure.

**Ruled out:** a split of `admission_records.py` now, because alone it is under the bar and the queue unit has phases there; it is in the next items.

### Phase 126 — A targeted test reads the same working tree each time, so its cloud snapshot check no longer fails at random  · status: done

#### As-built

A private copy of the git index now keeps the mtime of the bytes it copies, so git keeps its racy-entry check. Before, `cloud_gate.working_tree` used `shutil.copyfile`. The copy got a new mtime, and git skipped a same-size edit made in the clock tick of the last index write. This gave the flaky `test_merge_gate_suites` tree mismatch. In 3,300 local repeats, `copyfile` gave 6 stale trees, and a copy that keeps the mtime gave none. New `scripts/lib/git_index.private_copy(source, destination)` opens the index once, takes `fstat` of that file, copies its bytes, and sets the copy's mtime from the same `fstat`. All six Python private index copies call it. `validate_ci.sh` `worktree_tree` copies from one file descriptor and takes the time with `touch -r /dev/fd/3`.

**Files:**
- `scripts/lib/git_index.py` — new; `private_copy`
- `scripts/aws_target/cloud_gate.py`, `scripts/hooks/checkpoint_gate.py` (two copies), `scripts/lib/models_registry.py`, `scripts/copies/copies.py` (`staged_tree`), `scripts/style/style_footprint.py` (`worktree_commit`) — call `private_copy`
- `scripts/validate_and_push/validate_ci.sh` — descriptor copy; ShellCheck removed two unused bindings
- `scripts/aws_target/test_cloud_gate.py`, `scripts/lib/test_git_index.py`, `scripts/validate_and_push/test_rerun.py` — one regression each; each fails with the old copy

**Gotchas:** `shutil.copy2` is not enough. It stats the path again after the read, and git replaces the index by rename, so a rewrite between the two gives old bytes with a newer mtime. Do not copy a git index with `cp` or `shutil.copyfile`; use `git_index.private_copy`. The macOS run of the `validate_ci.sh` regression is not verified.

### Phase 127 — A config edit selects only the tests that really read that config file  · status: done

#### As-built

Config reads are recorded at run time. When the environment has `CONF_READ_LOG`, each read through `conf.py` or `conf.sh` appends the config stem to that file with one append write; without the variable, the readers do no added work. `module_run.py` sets the log per module, so child processes inherit it, and writes the sorted stems to the module's times file as `config_reads`. The gate record and the build log index (schema 37, `gate_modules.config_reads`) carry them. A module with no times file has no record (NULL), which is different from an empty list.

`affected_modules.select_affected` selects, for each changed `config/<name>.conf`:
- the modules that recorded `<name>` in the newest full, non-aborted gate with at least one config record (`latest_config_reads`); a newer gate without records does not replace it;
- the modules with no record in that gate;
- the modules whose own text names the file (direct `SourceFacts.config_reads`).

The transitive config closure is deleted. An index read error gives `FullSuite` with a reason. On 19 builds merges, the estimate is targeted CPU 17,861 to 10,042 CPU s (median 280 to 126 per merge); selection takes under 3 s.

**Files:**
- `scripts/lib/conf_reads.py` — new; the recorder (`record`, `read_text`), standard library only
- `scripts/lib/conf.py`, `scripts/lib/conf.sh` — record each read
- `scripts/test_times/module_run.py`, `scripts/test_times/gate_record.py`, `scripts/buildlog/index.py` — carry the records
- `scripts/production/affected_modules.py` — `latest_config_reads`, `select_affected`
- Nine direct config readers read through `conf_reads.read_text`

**Gotchas:**
- `conf_reads.py` binds `os.open`, `os.write` and `os.close` at import, so a test that patches them does not catch the record.
- A fixture checkout that copies `conf.py` must also copy `conf_reads.py`.
- Nine raw readers do not record: `statusline.sh`, `lint_config.sh`, `progress_history.py`, `verify.sh`, `new_account.py`, `zone.py`, `tune.py`, the `models_registry.py` edit snapshots and `deploy.py`.
- A new reader is missed until the next full gate records it.

**Ruled out:** the transitive closure rule of Phase 96 — one `merge_gate.conf` edit selected 429 of 743 modules.

### Phase 128 — Test runs start no background Git upkeep  · status: done
**Depends on:** Phase 127

#### As-built

- No repository change. The trial gained 2.8 CPU s on the 21 most Git-heavy modules, far under the 30 CPU s bar, and did not land.
- The trial: `module_run.py` appended `maintenance.auto=false` and `gc.auto=0` through `GIT_CONFIG_COUNT`, one fixture helper kept those settings, and nine per-fixture copies were removed. Review closed four findings, and the full gate passed (748 modules).
- Measure: `module_cost.py --commands` on 21 Git-heavy modules, base and change side by side. Command CPU 451.3 to 448.5 CPU s, Git CPU 92.1 to 90.2 CPU s, Git starts 82,028 to 79,432 (3%). No measured row was a detached `gc` or `maintenance` task.
- Floor: the per-fixture copies already turned off most upkeep. The Work Order estimate (about 50 CPU s on 12 modules) did not hold on this base.

**Ruled out:** a runner-wide Git upkeep setting for speed. Keep the per-fixture copies; several of them are race guards for fixture removal.

### Phase 129 — Every config reader records its read, so a config edit selects its tests  · status: done
**Depends on:** Phase 128

#### As-built

- Nine config readers record each config file they read in the `config_reads` record that `module_run.py` writes per module. The targeted selector uses that record to pick the tests that read an edited config file.
- Shell readers call `conf_record <stem>` from `scripts/lib/conf_record.sh`. It is POSIX, appends to `CONF_READ_LOG` with builtins only, and starts no process. `conf.sh` sources it, and `conf_value` calls it.
- `statusline.sh` sources the recorder only when `CONF_READ_LOG` is set. It records `statusline` and the stem of the zone file it reads.
- `lint_config.sh` and `verify.sh` `lint_code_key` record the stem of the lint file they read. `verify.sh` sources only `conf_record.sh` before `lint_code_key`; its `conf.sh` source stays before `TOKEN_HOLD_S`.
- Python readers: `progress_history.py` (`direct`), `new_account.py` (`statusline`), `tune.py` (the source stem) and `models_registry.py` (`models`, once before its snapshot reads) call `conf_reads.record`. `zone.py` and `deploy.py` read through `conf_reads.read_text`.
- Test rows prove the record in `test_conf_sh.py`, `test_statusline.py`, `test_new_account.py`, `test_progress_history.py`, `test_deploy.py`, `test_models_registry.py`, `test_invoke_scope.py` and `test_verify_lint_cache_versions.py`. The lint-cache row routes the log only around `lint_code_key` in its own harness script, so the Clippy reader cannot satisfy it.
- Raw reads that still record nothing: `production/dailies_counts.py` `read_specs`, generic file hashing in `direct/tree_watch.py` and `direct/progress_history.py`, and fixture readers in `findings_test_support.py`, `assign_launcher_test_support.py`, `rename_unit_test_support.py`, `memory_test_support.py` and `offload_test_support.py`.

**Files:**
- `scripts/lib/conf_record.sh` — the shell recorder.

**Gotchas:**
- Seven fixtures copy shell helpers one by one, and each must also copy `conf_record.sh`: `assign_claude_test_support.py`, `review_launcher_test_support.py`, `test_board_start.py`, `test_verify_nix_shell.py`, `test_verify_run_place.py`, `test_process_group.py` and `test_settings_local_keys.py`.
- `verify.sh` runs top-level code before the nix re-exec, and some fixtures copy `verify.sh` alone. Source only `conf_record.sh` there, never `conf.sh`.

**Ruled out:** rows for `tune.py` and `zone.py`, because the parsed read in the same call records the same stem; a test-only read-log branch in `verify.sh`.

### Phase 130 — A test that scans repository folders runs when a file in those folders changes  · status: done
**Depends on:** Phase 129

#### As-built

- `module_run.py` installs the `RepositoryFolderScans` audit hook when a times file is requested. It records `os.scandir` and `os.listdir` listings inside the running checkout as repository-relative folders (`.` for the root), and skips listings made by the import system. A `git ls-files` child process (with or without `-C`) records each pathspec as a recursive prefix with a trailing `/`; no pathspec records `/`, the whole repository. The sorted set is `folder_scans` in the times JSON; `[]` means no scan.
- `gate_record.py`: `ModuleReadRecord` holds `config_reads` (`RecordedConfigReads | NoConfigReadRecord`) and `folder_scans` (`RecordedFolderScans | NoFolderScanRecord`). `module_read_record` is the one reader of both stored fields.
- `buildlog/index.py` schema 38 adds `gate_modules.folder_scans` (sorted JSON; NULL means no record).
- `affected_modules.py`: `latest_module_reads` reads each field from its newest full, non-aborted gate that has it. A listed folder selects its lister only when an added or removed path has that folder as its parent (`changed_path_parents`; a path in a new folder uses its nearest ancestor that exists at the base). A recursive prefix or `/` selects its module for any changed path under it (`scans_changed_paths`). A module with a NULL folder record is selected; with no gate that has folder records the rule selects nothing.
- Measured on the first cloud full gate: 327 of 748 modules scan folders (about 3,100 of 4,584 CPU s), 288 list `config/` through `scripts/lint/memory_test_support.py`, and only `agents/test_no_old_model_names.py` records `/`. Over the last 10 builds merges the selection grew from 1,321 to 1,380 modules (11,344 to 11,683 CPU s); each change under `scripts/`, `docs/` or `commands/` now selects `production/test_staff_accessors.py` and `production/test_roles_audit.py`.

**Files:**
- `scripts/test_times/module_run.py` — the folder audit hook.
- `scripts/test_times/gate_record.py` — `ModuleReadRecord` and its reader.
- `scripts/buildlog/index.py` — the `folder_scans` column.
- `scripts/production/affected_modules.py` — the combined reader and the folder rule.

**Binds later work:** the stored folder strings (`.` root, `/` whole repository, trailing `/` recursive) are the inputs that "A test that reads the files it finds in a folder runs when one of those files changes" decodes into named states.

**Gotchas:**
- Each targeted selection reads the module records (1.2-2.6 CPU s), and the first index update on a host after the schema change rebuilds the index (99 CPU s on natedev).
- Listings in child processes and Git listing commands other than `ls-files` record nothing.
- A test that patches `os.path.realpath` counted the hook's own calls until the hook bound its functions at install time.

**Ruled out:** selecting a lister on a content change in its listed folder, because 288 modules list `config/` and the rule selected all of them for each config edit.

### Phase 131 — A test that reads the files it finds in a folder runs when one of those files changes  · status: done
**Depends on:** Phase 130

#### As-built

- `module_run.py`'s `RepositoryReadAudit` records each read-mode `open` of an existing regular file inside the checkout as a repository-relative path. It skips `config/`, `__pycache__/` and opens made by the import system. The sorted set is `content_reads` in the times JSON; `[]` means no read.
- `gate_record.py`: `ModuleReadRecord` adds `content_reads` (`RecordedContentReads | NoContentReadRecord`). `module_read_record(configs, folders, contents)` decodes the stored folder strings into `ListedDirectory(path)`, `RecursiveDirectory(prefix)` and `WholeRepository()`; `folder_scan_strings` encodes them back to the same JSON.
- `buildlog/index.py` schema 39 adds `gate_modules.content_reads` (sorted JSON; NULL means no record).
- `affected_modules.py`: `latest_module_reads` reads `content_reads` from the newest full, non-aborted gate that has it. A module is selected when a changed non-config path is in its content reads, or when its content record is NULL. With no gate that has content records, the rule selects nothing. `scans_changed_paths` matches on the three folder states.
- `module_cost.py`: `runner_command(tree, module)` builds the `module_run.py` command from the requested tree for the time, trace and `--commands` runs.
- Measured on the first cloud full gate: all 748 modules have a content record, 487 read repository files, and the records add 907 KB of JSON per gate. Over the last 10 builds merges the targeted selection grew from 978 to 1,072 modules (8,368 to 9,214 CPU s). A warm selection costs 0.14 CPU s more.

**Files:**
- `scripts/test_times/module_run.py` — the read audit.
- `scripts/test_times/gate_record.py` — the content record and the three folder states.
- `scripts/buildlog/index.py` — the `content_reads` column.
- `scripts/production/affected_modules.py` — the content rule.
- `scripts/test_times/module_cost.py` — `runner_command`.

**Gotchas:**
- The audit `open` event carries no `dir_fd`, so a read through `os.open(name, dir_fd=fd)` records nothing. No repository test reads repository files that way.
- Reads in child processes record nothing.
- 19 modules read over 500 repository files (the largest about 1,700), so almost every change under `scripts/` selects them.

**Ruled out:** a `dir_fd` fix, because no current reader needs it.

### Phase 132 — A script change runs the scan checks that read it, not the slower tests beside them  · status: done
**Depends on:** Phase 131

#### As-built

- Nine modules keep their repository scan tests in `test_<stem>_sources.py` in the same folder. Each original module now reads 0 to 9 repository files (before: 609 to 1,701), so a script change selects only the scan module.
- A scan module imports its helpers by function name from the original module. Each helper is defined there, not re-exported. Each moved test body and assertion is unchanged.
- `scripts/lib/test_nix_env_integration.py` is deleted. The gate runs the `lib/test_claude_launch_scan.py` tests once.
- Measured: over the last 10 builds merges, the targeted selection went from 1,072 modules (9,210 CPU s) to 1,081 (9,008 CPU s). Seven merges are about 34 CPU s lower each. The full gate went from 4,636 to 4,618 CPU s. The scan modules keep most of the old cost (3 to 19 CPU s each).

**Files:**
- `scripts/copies/test_copy_guard_sources.py` — both repository copy-policy scans (shared cached scan).
- `scripts/astra/test_design_roles_sources.py` — retired design role name scan.
- `scripts/lib/test_process_group_sources.py` — group signal scan of every script.
- `scripts/message/test_session_send_sources.py` — sender guard scan of test modules.
- `scripts/direct/test_one_launch_path_sources.py` — worker launch command scan.
- `scripts/accounts/test_launch_accounts_sources.py` — Python and shell launcher account scans.
- `scripts/lib/test_claude_launch_scan_sources.py` — repository launch guard scan; the scanner stays in `test_claude_launch_scan.py`.
- `scripts/lib/test_py_floor_sources.py` — interpreter-floor parse of every script.
- `scripts/notify/test_push_texts_sources.py` — literal phone send and Pushover host scans.

**Gotchas:**
- A scan module must never import a `TestCase` class or the original module object. The loader then runs those tests twice.

**Ruled out:**
- Splitting `lib/test_one_hang_guard.py`, `lib/test_process_failure.py` and `agents/test_no_old_model_names.py`, because each is almost only its scan.
- Splitting `production/test_staff_accessors.py` and `lib/test_user_zone.py`, because each costs under 1 CPU s.
- Changing the four tree-copy modules (`production/test_update_registration_commands.py`, `build_queue/test_memory_feed.py`, `aws_target/test_control.py`, `mac_test/test_floor_sweep.py`), because their read records are a correct over-approximation of the child's imports.

### Phase 133 — Find where the two slowest source scans spend their CPU  · status: done
**Depends on:** Phase 132

#### As-built

- No code changed. The phase is a stage profile of the two largest source scan modules, `scripts/copies/test_copy_guard_sources.py` and `scripts/lib/test_process_group_sources.py`. Each stage ran as a separate process over 3 alternating paired rounds on natedev, 2026-11-11.
- Median CPU s of each added stage:

| Added work | copy guard sources | process group sources |
| --- | ---: | ---: |
| start and imports | 0.13 | 0.12 |
| list and read | 0.10 | 0.38 |
| parse | 2.55 | 8.43 |
| one walk | 1.27 | 6.03 |
| check (full minus one walk) | 22.49 | 5.62 |
| full module | 26.6 | 21.5 |

- Removing all of the parse and one walk in both modules saves 18.3 CPU s at most. No shared-parse or shared-walk design reaches the 30 CPU s bar, so builds dropped the source-scan speed work.
- The copy guard check is 22.5 CPU s of non-parse work. It parses each file twice (1,012 parse calls for 506 files). This item is in the next-items file for verify-unit.

**Files:**
- `docs/plans/builds-natest-next.md` — the copy guard check item for verify-unit.

**Gotchas:**
- Each scan module runs in its own gate process. A parse that a shared helper caches does not cross modules.
- Name a cost inside a check only from a measured stage difference, never from cProfile totals.

**Ruled out:**
- A shared helper that parses each file and builds a full parent and scope node index: paired runs showed no saving (process group sources 10.6 -> 14.4 CPU s) and about 20 MiB more peak memory in each scan module.
- A one-process run that keeps every tree in memory: 31 to 36 CPU s slower, with a 3.5 GB peak.
- Any shared-parse or shared-walk design across the scan modules: at most 18.3 CPU s.

### Phase 134 — The next slowest test module uses at least 30 CPU s less  · status: done
**Depends on:** Phase 133

#### As-built

- `run_style_command(root, case, command, ...)` in `scripts/style/style_plan_test_support.py` runs ledger, planner and nested `style_footprint.py` commands in process with real parsers, Git, ledger files, stdout, stderr and exit codes. `StylePlanFixture.run_command` delegates to it; `StandingCheckpointTests.cli` uses `partial(run_style_command, self.root, self)`. A case that `process_boundary_for_case` marks keeps its real child process.
- `invoke_checkpoint` (`scripts/production/merge_checkpoint_test_support.py`) takes `scripts/lib/py` as the interpreter, so `progress_history.py` calls reach `invoke_recorder`.
- aws paired trial, 3 rounds: `style/test_standing_checkpoint.py` 51.3 to 11.9 CPU s (15 tests); `production/test_merge_checkpoint.py` 37.8 to 16.5 CPU s (39 tests); 60.7 CPU s saved per gate.

**Files:**
- `scripts/style/style_plan_test_support.py` — `run_style_command`.
- `scripts/style/test_standing_checkpoint.py` — `cli` through `run_style_command`.
- `scripts/production/merge_checkpoint_test_support.py` — `invoke_checkpoint` interpreter rule.

**Ruled out:** progress history parser reuse (6.9 CPU s, 1 pair); style sync Git seed (2.6 CPU s); bulk run Git seed (-1.5 CPU s).

### Phase 135 — One cached command shows the daily trend of gate CPU, wall time and cost  · status: done
**Depends on:** none

#### As-built

- `show.py trend [--days N]` (default `TREND_DAYS`) prints one table for each place and selection (`full`, `affected`). Columns: day, runs, CPU mean, CPU p95, wall mean, wall p95, cost mean, cost p95, cost total. An `affected` table adds median modules run.
- Rows use passing, non-aborted runs with at least one module, grouped by day in the user's zone. Run CPU is the sum of `gate_modules.cpu_s` over all attempts; run wall is `gate_runs.wall_s`. p95 is nearest-rank (`nearest_rank`: index ceil(0.95n)-1). Seconds print as whole numbers; USD has 3 decimals.
- `gate_costs()` joins `gate_runs.id` to `"gate-" + GateReservation.attempt` from `CostLedger.read_snapshot()`. Cost is `rate.usd_per_hour` x the charged lifetime (reservation start to `GateTerminated.at`) + `allowance_usd`. A `not priced` rate or a reservation that is not terminated gives `CostNotRecorded`.
- Place is `aws` for a run that joins a reservation or an EC2 host name; any other host is its own place and shows `—` for cost. Cost statistics use only costed runs; a note line `<N> of <M> runs have no cost record.` follows the table.
- `gate-trend.json` beside the gate index (`TREND_CACHE_VERSION = 2`) holds the rows of done days. A day is done when the completed index refresh started at least `TREND_SETTLE_MINUTES` (default 60) after the day ended. Every read-change-write holds `file_lock.exclusive`; the refresh start keeps its maximum. Writes are atomic; a missing, unreadable or other-version cache is rebuilt.
- A first run reads the whole gate index (about 9 s); a run from the cache takes about 0.4 s.

**Files:**
- `scripts/test_times/show.py` — `trend`, `trend_day`, `gate_costs`, `nearest_rank`, the cache readers and writers, `refresh_trend_index`.
- `scripts/test_times/test_show.py` — trend grouping, p95, place, cost join, missing cost, settle and cache cases.
- `config/test_times.conf` — `TREND_DAYS=8`, `TREND_SETTLE_MINUTES=60`.
- `commands/test_times.md` — the `trend` usage and rules.

**Gotchas:** The cost ledger re-prices every stored reservation with its newest AWS bill at each reserve and resolve, so a cost cached with a day goes stale.

### Phase 136 — Trend costs always match the cost ledger  · status: done
**Depends on:** Phase 135

#### As-built

- The trend cache (`TREND_CACHE_VERSION = 3`) keeps, for each done day and each place and selection group, a `TrendDay` with the cost-free cells (day, runs, CPU mean and p95, wall mean and p95, median modules run) and `run_ids`.
- Each `trend` run reads the ledger once through `gate_costs()` and computes cost mean, p95, total and the missing-cost count over the run ids, for cached and open days alike. The gate index is queried only for open days.
- A cached day keeps the place it was cached with.

**Files:**
- `scripts/test_times/show.py` — `TrendRun.run_id`, `TrendDay.run_ids`, cost cells at print time in `trend`.
- `scripts/test_times/test_show.py` — the settled-day case re-prices the ledger and checks the cached day's new cost and note.
- `commands/test_times.md` — the ledger and cache rules.

### Phase 137 — Find where the slowest test module spends its CPU  · status: done

#### As-built

- Research only; no repository file changed. `direct/test_verify_wait_holder.py` measures 76.0 CPU s, 5,404 processes and 27 tests at `4900e5d38`.
- Recorder starts cost 19.6 CPU s in 88 starts; `build_targets.py` target selection costs 8.9 CPU s in 50 starts. Most CPU is in real Python children, not fixtures.
- One local pair each: deferred recorder and staff imports save 16.4 CPU s; the seeded interpreter cache (`verify_hold_wait_test_support.py`) saves 2.2 CPU s; routing synchronous holder calls through the existing verify helper saves 7.3 CPU s; all three together save 9.0 CPU s. The isolated savings overlap.
- Importing `progress_history` costs about 133 ms; 57 test modules and `verify.sh` start the recorder.

**Binds later work:** The recorder import change ("Recorder commands import only what they use") is sdlc's code; sdlc gave the go after its owner lands on the same files.

**Ruled out:** another class seed or a shorter fixture sleep (the dominant cost is child starts); a preloaded fork server (process ownership).

### Phase 138 — Recorder commands import only what they use  · status: todo
**Depends on:** Phase 134
**Blocked by:** three lands on the same files — sdlc phase 22 (`plan_history.py`, progress_history tests), hierarchies staff-copies section 9 (`session_staff` readers), and the builds verify worker wait fix (`progress_history.py`). sdlc gave the go on 2026-11-11 and names when both reach main; start after builds carries them.

#### Work Order

**Goal:** A recorder start costs less CPU, and the gate modules that start the recorder use less CPU in sum, with the same tests. User, 2026-11-11: any measured saving ships.

**Decision:** Director, 2026-11-11, from the Phase 137 research: deferred imports saved 16.4 CPU s in `direct/test_verify_wait_holder.py` alone. Savings may join across modules.

**Spec:**
1. In `scripts/direct/progress_history.py`, `scripts/direct/plan_history.py` and `scripts/production/session_staff.py`, move each top-level import that only a function uses into that function.
2. Keep each import that a module expression, class base or argument default uses at the top level.
3. Keep every supported module attribute at the top level: explicit exports (`OPEN_PHASES_KEY`, `STATE_FILENAME`), names that tests patch (`progress_history.subprocess`, patched at `scripts/direct/test_progress_history.py:491` and near line 7557), decorator and module-expression names, and `session_staff`'s runtime aliases for staff types, configuration types and `HerdrPlace` (`session_staff.py:113` and near line 668). Import names used only in annotations under `TYPE_CHECKING`.
4. Change no recorder, staff or holder decision. Keep every process boundary.
5. Change no test body or assertion.

**Files:**
- `scripts/direct/progress_history.py`
- `scripts/direct/plan_history.py`
- `scripts/production/session_staff.py`

**Workers:** 1 writer; three small edits in one import chain.
- impl: all three files.

**Constraints from prior phases:**
- Phase 122 rejected a smaller recorder-only import change because real commands still loaded `staff`. That cause remains: `_read_state` calls `staff.initial_snapshot()` (`progress_history.py:485`), and the module constant near line 217 needs `models_registry`. Measure real commands, not an import probe.
- Phase 137 research report: `phases/137/research_report.md` in the unit session. Its 16.4 CPU s is one local pair before Phase 134; Phase 134 already removes recorder starts in `merge_checkpoint_test_support.py`, so that number is not acceptance evidence.
- Phase 134 gives the aws paired trial command for acceptance.

**State:** none.

**Acceptance gate:**
- basedpyright reports zero errors and zero warnings on the three files and their callers.
- The direct and production suites pass.
- An aws paired trial, 3 rounds, over the five modules with the most `progress_history.py` starts gives a summed paired median saving greater than zero, with the same test counts. Both trial revisions contain Phase 134 and the three owner lands.
  1. Find the five modules: `python3 scripts/test_times/module_cost.py --tree . --commands 15 <module> ...` over `direct/test_verify_wait_holder.py` and the direct and production modules that start the recorder. Count `progress_history.py` rows.
  2. Run `python3 -m scripts.aws_target.gate_trial --base <base full sha> --changed <changed full sha> --modules <the five modules> --rounds 3`.

### Phase 139 — Find where the fast-track test module spends its CPU  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. `production/test_fast_track.py` measures 45.7 CPU s, 8,618 processes and 52 tests at `bcda46a2e`. Git commands use 13.9 CPU s in 7,703 starts; repeated setup uses 1.0 CPU s.
- No absolute CPU floor is established. Git and required children dominate. devtools-unit owns the Git read path. Phase 143 asks which of these Git calls the tests need.

**Gotchas:** One local pair on natedev can vary by more than 10 CPU s. Check process and exec counts before trusting a local saving.

**Ruled out:** direct fixture calls (-2.6 CPU s alone); retained immutable Git reads (-4.9 CPU s alone); both together remove only 16 of 8,618 processes.

### Phase 140 — Find where the style sync test module spends its CPU  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. `style/test_style_sync.py` measures 46.3 CPU s, 4,218 processes and 70 tests. Git uses 3.6 CPU s in 3,263 starts.
- Three test-only candidates, one pair each: private sender CLIs in process (11.6 CPU s), the scratch `cargo-save` CLI in process (7.6 CPU s), and a seeded initial Git repository (7.5 CPU s). Together they save 19.5 CPU s. Phase 142 implements them.

**Gotchas:** A harness that patches the unqualified test module counts nothing; the runner loads the qualified module. Check each candidate counter before trusting a pair.

**Kept:** signal, lock, verifier, lint driver and workspace integration processes stay real.

### Phase 141 — Find where the crate run test module spends its CPU  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. `style/test_crate_run.py` measures 61.7 CPU s, 27,662 processes and 97 tests. Git uses about 30.8 CPU s in 26,573 starts; `rev-parse` runs 8,182 times and `fetch` 764 times.
- No candidate gave a stable saving. Phase 143 asks which of these Git calls the tests need.

**Ruled out:** batched checkout metadata (+8.7 CPU s in one pair, queue-unit); batched ledger location (-2.7 CPU s); both together (-3.7 CPU s).

### Phase 142 — The wait holder and style sync test modules use less CPU  · status: done
**Depends on:** none

#### As-built

- `verify_hold_wait_test_support.py`: the fixture environment no longer sets `CLAUDE_PYTHON` to `sys.executable`, so the real launcher uses the seeded interpreter cache. The two observer cases keep their explicit overrides.
- `test_style_sync.py`: the private `address.py`, `send.py`, `roster.py` and scratch `cargo-save` run in process through `invoke_cli`; supported style commands go through `run_style_command`; a class seed builds the initial Git repository once and each case copies its `.git`. Signal, lock, verifier, lint driver and workspace processes stay real.
- aws pairs, 3 rounds: style sync 42.35 → 26.40 CPU s; wait holder 65.16 → 62.60 CPU s. Same tests pass.

**Gotchas:** two aws trials failed for Spot capacity in us-east-2; the us-west-2 fallback (`4fde8afa6`) made the third run.

### Phase 143 — Find which Git calls the slowest test modules do not need  · status: done
**Depends on:** none

#### As-built

- User, 2026-11-11: "why do we need all of those git calls in our tests - maybe they're not necessary". Research only; no repository file changed.
- Git starts by module: crate_run 26,573 (20.7 CPU s), bulk_run 13,019 (10.0), fast_track 7,703 (16.7), merge_checkpoint 4,789 (5.5), standing_checkpoint 3,219 (2.7). Most calls test real Git behavior: commits, refs, index state, ancestry, recovery and publication. Those keep real Git.
- Two candidates remain: a shared `CargoProjectTests` repository seed (550 calls, natest-unit, reaches `test_bulk_rename.py`, `test_bulk_run.py`, `test_crate_run.py`) and batched manifest reads in `coverage_report.workspace` (377 calls, style owner, 42 modules). Isolated local pairs save 27.9 and 7.1 CPU s; together only 1.3 CPU s. Host noise is larger than the saving. Both wait in the next-items review; an aws pair decides.
- Report: `phases/143/research_report.md` in the unit session.

**Gotchas:** isolated local savings do not add. Measure candidates together, on aws, before naming a gain.

### Phase 144 — /test_times trend says targeted tests and merge gates, and every table right-aligns its numbers  · status: done
**Depends on:** none

#### As-built

- User, 2026-11-11, through builds: `/test_times trend` names its tables `<place> merge gates` (selection `full`) and `<place> targeted tests` (selection `affected`), merge gates first. The database keeps `full` and `affected`.
- `scripts/lib/terminal_cells.py` `is_number_cell` decides number cells (sign, `$`, `%` or `s` suffix, or `—`). `print_table` right-aligns each column whose cells are all number cells, header included; only test_times tools call it.

### Phase 145 — The dailies tests are gone and the stall-watch tests keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- User, 2026-11-11: the dailies retire; `/showrunner:units` replaces them. The accounts unit retires the dailies code, config, timers, commands and docs.
- Deleted `test_dailies_counts.py`, `test_dailies_input.py`, `test_dailies_render.py`, `test_dailies_render_agents.py`, `test_dailies_render_holds.py`, `test_unit_status_dailies.py`, `test_review_pause.py` and `dailies_input_test_support.py`. Removed dailies-only cases from eight other test files.
- Seven tests cover code that live tools still use, so they moved to live modules:
  - `parse_outstanding_entries` and `due` (used by `showrunner_footer.open_questions`): `scripts/hooks/test_showrunner_footer.py`.
  - `update_registration.read_open_items`: `test_update_registration.py` and `test_update_registration_answers.py`.
  - `unit_status.sh` → `live_units.py` session lookup (used by `/showrunner:units`): `test_unit_status_decisions.py`.
  - `waiting.eta_moment` (used by `waiting.phase_eta`): `test_waiting.py`, with a literal log line.
- `test_stall_watch.py` lost its rare-case tests under Rule 2. It keeps the damaged-history and scan-failure recovery tests.
- `unit_status_test_support.py` lost four helpers that had no user.
- Held (sdlc): `test_change_review.py`, `test_worker.py` and `test_production_lifecycle.py` wait for owner branches to reach main.

**Gotchas:** a retired feature's tests can cover code that a live tool also calls. Before a delete, list every caller of each function the tests reach.

### Phase 146 — Four style test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 30 rare-case tests: `test_style_ledger_tickets.py` 196 → 176, `test_style_proposals.py` 187 → 182, `test_style_ledger_sites.py` 169 → 167, `test_bulk_rename.py` 118 → 115.
- Removals were documentation wording, refusal order, lock timing, call counts, failure context and exception types. None of them changes saved state.
- `ledger_test_support.py` lost `record_while_stalled`, which had no user after the removals.
- Held (sdlc): `test_style_footprint.py` and `test_style_ledger_findings.py` wait for owner branches to reach main. `test_style_sync.py` stays with Phase 142.

**Gotchas:** an argument refusal is not always a rare case. Both reviews restored two `--by` refusals in `test_style_proposals.py`: without them, a blank name reaches the ledger write and erases who acted. Check where a refused value lands before removing its test.

### Phase 147 — Four direct test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- User, 2026-11-11: the Rule 2 sweep has no CPU or money bar; fewer tests is the goal. Rule 2 keeps a rare-case test only when its defect would show the user a wrong result, damage saved state or lose work.
- Removed 14 rare-case tests: `test_findings.py` 82 → 76, `test_assign_launcher.py` 65 → 60, `test_phase_reservation.py` 59 → 56. `test_phase_process.py` keeps all 73: each test guards a main path or saved state.
- Removals were parser refusals, configuration errors that already fail visibly, cleanup of unused panes or backends, and diagnostics that change no state.
- `findings_test_support.py` lost `write_partial_config`, which had no user after the removals.
- Held (sdlc): `test_progress_history.py` and `test_phase_table.py` wait for owner branches to reach main.

**Gotchas:** a removal can leave a helper in a shared `*_test_support.py` file with no user. List each module's support files under Files in a sweep phase.

### Phase 148 — Three lint test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 25 rare-case tests: `test_memory_admit.py` 375 → 367, `test_sweep.py` 363 → 348, `test_tmp_sweep.py` 99 → 97.
- Removals checked internal details, repeated reads, import cost and diagnostics.
- Kept by review: the sweep refusals for an empty `--target-dir` and a bad floor value, and the memory refusal for a missing size basis. The resources rule keeps the `test_sweep.py` rows for nested, held, symlinked and overlapping Mac targets.

**Gotchas:** in a tool that deletes files or admits work, a refusal test guards saved state. A hand-written parser needs its refusal tests; `argparse` does not cover it.

### Phase 149 — Four buildlog test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 4 rare-case tests: `test_index.py` 88 → 87, `test_record.py` 86 → 84, `test_mac_idle.py` 69 → 68. `test_report.py` keeps all 171.
- Kept by review: the unknown Mac outcome test (a broader classifier would count it as completed and give a false usable-Mac share) and the bad idle configuration warning test.
- Removed by review: a timestamp refusal test. Both callers validate timestamps first, so no caller can make that state.

**Gotchas:** reviewers can disagree on a kept test. Check the callers: a guard no caller can reach goes; a guard on a value a report counts stays.

### Phase 150 — Three production test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 7 rare-case tests: `test_add_showrunner.py` 60 → 56, `test_fast_track.py` 52 → 50, `test_roles_audit.py` 52 → 51.
- Fixed by review: `advance()` in `add_showrunner_test_support.py` no longer writes `polls.jsonl`; the removed interval test was its only reader.

**Gotchas:** a removed test can leave fixture writes with no reader. Check each fixture output the removed test read.

### Phase 151 — Four more style test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 5 tests: `test_style_ledger.py` 100 → 98, `test_crate_run.py` 97 → 96, `test_approved_renames.py` 89 → 87. `test_bulk_run.py` keeps all 108. The removed tests checked internal call counts, query-plan shape or an import cycle.
- Kept guard for the removed nested-`if` refusal test: `test_bulk_rename.py` `test_unread_enclosing_scopes_refuse_before_analyzer_rename` (no edit) and `test_style_ledger_findings.py` `test_unparsed_enclosing_condition_cannot_be_marked_built` (no built mark), with the same source.

**Gotchas:** a removal table must cite a guard that uses the same input. A wrong citation made one reviewer ask to restore a covered test.

### Phase 152 — Two more production test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Rule 2 sweep, as in Phase 147. Removed 1 test: `test_style_units.py` 46 → 45 (it only proved Python requires `ledger_paths`). `test_broadcast.py` keeps all 49: each guards a wrong delivery, a lost message or a main path.

**Gotchas:** production modules near 50 tests now yield one to four tests each.

### Phase 153 — The bulk rename tests copy one seeded project instead of building it for each test  · status: done
**Depends on:** none

#### As-built

- Checkpoint `cc41ea577`. `CargoProjectTests` (`scripts/style/test_bulk_rename.py`) builds one committed project seed per class; each test copies it with `shutil.copytree(..., symlinks=True)`. `CrateRunTests` keeps its complete class seed and builds no base seed. 157 tests keep their own commits or workspace setup.
- About 1,700 fewer Git starts (bulk rename 817 to 250). aws pairs, 3 rounds: bulk rename 14.48 to 13.80 CPU s, bulk run 46.01 to 45.25, crate run unchanged at 59.45. All 319 tests stay.

**Gotchas:** a worker report in a scratch folder is gone at review time; a report the review needs goes in the phase folder.

### Phase 154 — Find what the Mac-only verify tests spend their CPU on  · status: done
**Depends on:** none

#### As-built

- Research only; report in the unit session at `phases/154/research_report.md`. `direct/test_verify_mac_only.py`: 33.7 CPU s locally, 4,691 processes. Real `build_targets.py` (15.2 CPU s) and `verify_helper.py` (5.0 CPU s) runs lead; fixture setup costs 0.13 CPU s.
- Candidates: two result cases can use the existing `mac_result` helper (256 fewer process starts, this module only); `assert_nothing_outlives` in `verify_mac_offload_test_support.py` can skip one `/proc` scan on its clean path (68 modules use the fixture). Shell version probes cost more; rejected.

**Gotchas:** local pairs on the shared host varied from 33.7 to 52.8 CPU s for the same tree. Only aws pairs decide a saving.

### Phase 155 — The worker, style footprint and ledger findings test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `4903c6be2`. `production/test_worker.py` 121 to 115 tests, `style/test_style_footprint.py` 272 to 268, `style/test_style_ledger_findings.py` 143 to 141.
- Returned by review: `test_list_all_reads_each_record_once_without_live_calls`. It is the only guard of the documented `list all --json --all-parents` no-live-reads path (`commands/unit/worker.md:25`).

### Phase 156 — The progress history test module keeps only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `0741ab882`. `direct/test_progress_history.py` 284 to 279 tests. Removed: a header line check, phase table timeout wording, two cases that start no phase table process, and private helper names.

**Gotchas:** a merge of origin/builds landed between the work and the review, so the worker's checks covered an older tree. Run the checks on the final merged tree and record its revision.

### Phase 157 — The Mac-only verify tests start fewer processes and the offload fixture scans `/proc` once on a clean exit  · status: done
**Depends on:** none

#### As-built

- Checkpoint `79f2f1727`. Two tests in `direct/test_verify_mac_only.py` use the `mac_result` helper, so they start fewer verify processes. `assert_nothing_outlives` (`verify_mac_offload_test_support.py`) calls `reap()` only when the `/proc` scan finds a marked process; a process that exits before the reap still fails the test (`exited before reap`). One new leak test proves a marked survivor fails. aws pairs: 38.31 to 36.18 CPU s median (6%), with one more test. 810 importer tests pass.
- Minor F002 (no row for the scan/reap race) is closed: verify-unit ruled that the race fails the test, so it hides no leak.

**Gotchas:** a change that skips work on the clean path needs a row for the race between the check and the skipped work. Pass the full base sha to `gate_trial`. `direct/test_verify_mac_fixture.py` fails `test_hold_fixture_reaps_its_recorders_without_waiting_for_an_existing_recorder` on aws in the base tree too; verify owns it.

### Phase 158 — The standing checkpoint tests build their sample repository once for each class  · status: done
**Depends on:** none

#### As-built

- Checkpoint `f5024b9f3`. `style/test_standing_checkpoint.py` builds its catalog, Git repository, two worktrees and ledger tip once in `setUpClass`. Each of the 15 tests restores a private copy at the same absolute paths, so the worktree links stay valid. Git starts 3,244 to 2,907. aws pairs: 11.85 to 10.37 CPU s median (12%).

**Gotchas:** copied Git indexes carry old stat data. Run `git update-index --refresh` in each checkout after the restore. Local CPU showed 38% less; aws showed 12%.

### Phase 159 — Eight merge checkpoint test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `0d79ca025`. Eight merge checkpoint test modules go from 127 to 124 tests. Removed: the cancel-prior refusal on the Git push path, the style_sync exit 1 notice case (`test_merge_checkpoint_promotion.py` keeps the same check) and the ledger error after a child handoff. The unused `add_handoff=False` mode of `prepare_handoff_ledger` goes too.
- `test_merge_checkpoint.py`, `test_merge_checkpoint_batch.py` and `test_merge_checkpoint_history.py` stay held by sdlc until fix-rounds batch-held-items lands.

**Gotchas:** a notice runs before the completion writers (`merge_checkpoint.py` `run`), so a test of notice error handling guards saved records. Review returned the notice ValueError test. Check where a tested step sits before state writes, not only what the test asserts.

### Phase 160 — The waiting tests build their Git trees once for each class  · status: done
**Depends on:** none

#### As-built

- Checkpoint `61579526f`. `production/test_waiting.py` builds the bare origin, production checkout and two worktrees once in `setUpClass`. Each test restores them at the same paths and refreshes the three indexes. Live hosts, sockets, staff records, board files, unit files and logs stay per test. aws pairs: 28.91 to 27.76 CPU s (1.15 s, 4%); 34 tests pass.
- The two parallel ETA tests (about 14.4 s each) are now the main cost. Next item 6b takes them.

**Gotchas:** a class seed must copy every environment isolation that the old per-test setup made. Review found the seed builder kept the user's `XDG_CONFIG_HOME`; the seed now sets it to `root/config`, the folder `isolated_staff_file` uses.

### Phase 161 — Three style test modules build their sample repository once for each class  · status: done
**Depends on:** none

#### As-built

- Checkpoint `36044a56d`. `style/test_coverage_report.py`, `style/test_mechanical_classes.py` and `style/test_order_waste.py` each build one sample Git repository in a class `tempfile.TemporaryDirectory`. Each test copies it. aws pairs: 13.76 to 13.58, 3.11 to 2.97 and 2.16 to 2.08 CPU s; 20, 22 and 14 tests pass. Every saving ships (style-unit: any measured saving ships).
- Git setup is no longer the main cost in these modules. Next item 6b names the costs in the test bodies.

### Phase 162 — The last three merge checkpoint test modules keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `f8b27fda5`. Rule 2 removes `test_example_without_a_manifest_has_no_step` from `test_merge_checkpoint.py`: a missing crate manifest gives a visible failure before publication. The three modules go from 53 to 52 tests. The history and batch modules keep all their tests; each guards saved completion records or the checkpoints that lifecycle and CI decisions use.
- The merge checkpoint family review is complete (Phases 159 and 162).

### Phase 163 — The parallel ETA tests start fewer Python interpreters  · status: done
**Depends on:** none

#### As-built

- Checkpoint `a9b62f887`. The two parallel ETA tests in `production/test_waiting.py` start 12 forked children behind a barrier (`eta_request_processes`, line 653) in place of 12 fresh `waiting.py` interpreters. Each child runs the real handler with its own output capture and leads its own process group; cleanup kills each group. aws pairs: 27.59 to 14.61 CPU s (12.98 s, 47%); 34 tests pass.
- Profile of one fresh child: imports 0.49 CPU s, live unit lookup 0.15 s, state work under 0.001 s.

**Gotchas:** `process.kill()` on a forked child leaves its Git children alive; give each child its own process group and kill the group through `send_process_group` (`scripts/lib/process_group.py`). `scripts/lib/test_process_group_sources.py` refuses a direct `os.killpg`; fix `04a1f121b` after chain372 went red.

### Phase 164 — Measure the shared style Git work in three style modules  · status: done
**Depends on:** none

#### As-built

- Checkpoint `4f1e3e7f2`. A read-only measurement at `fe38cb50e`: style_sync 70 tests 21.9 CPU s, bulk_run 108 tests 38.7, crate_run 96 tests 40.8. Three changes can remove at most 2.97 CPU s across the three modules. style-unit takes the `ledger_location` single query and a narrow immutable-read change (no cache across ledger handles).
- Report: `phases/164/style_git_report.md` in the unit session. Next item 6b holds the costs and owners.

### Phase 165 — The style-plan recovery tests keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `7d9c833bb`. No test removed from `test_style_plan_recovery.py` (26) or `test_style_plan_checkpoint_refill.py` (16). Review returned `test_edited_files_of_a_read_ticket_reads_no_synced_tip`: its full file-list assertion stops a refill that assigns a two-file ticket while its second file is busy.

**Gotchas:** judge each assertion, not the test name; a full returned value can guard harm.

### Phase 166 — The bulk run tests build their workspace once for each class and the admission window test costs less  · status: done
**Depends on:** none

#### As-built

- Checkpoint `ce820d5f5`. `WorkspaceRunTests` in `style/test_bulk_run.py` builds its two-crate workspace commit once in `setUpClass` on the class seed; each test copies the seed and runs `git update-index --refresh`. The admission window test copies the prepared root once and restores it before each of its four cases. All 108 tests and 600 assertions stay. aws pairs: 45.12 to 43.85 CPU s (1.27 s).

**Gotchas:** the local measure (44.3 to 30.6 CPU s) overstated the saving tenfold; only aws pairs decide. A spot instance termination can end an aws trial after one round; run it again.

### Phase 167 — The style-plan selection tests keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `8d1005406`. Rule 2 on `test_style_plan_selection.py`, `test_style_plan_batches.py` and `test_style_plan_structure.py`: 73 to 72 tests. Removed `test_modules_reads_blocking_structure_before_scanning_decision_footprints` (read order only); `test_modules_reads_blocking_structure_before_approved_decisions` keeps the saved-ticket check. Both reviews approved the 32 kept rare cases. The family is at its floor.

### Phase 168 — Measure the forked-process candidates for repeated Python starts  · status: done
**Depends on:** none

#### As-built

- Checkpoint `fe4c134c2`. Read-only. Forked children can remove at most 4.68 CPU s across the six fork candidates, all test-only; the two `test_change_review.py` candidates (2.50 s) are under the sdlc hold. Entry imports: ci_points 0.50 s, change_review 0.22 s, detached_runs 0.14 s, agents_log 0.02 s. Lock waits cost almost no CPU. Results are in next item 6b.

### Phase 169 — Measure removable crate-copy preparation in the crate run tests  · status: done
**Depends on:** none

#### As-built

- Checkpoint `b73561f05`. Read-only. `test_crate_run.py`: 96 tests, 55.3 CPU s; 13,638 Git starts inside `copies.py` cost 26.3 child CPU s. A larger project seed removes no checkout work: `copies.fresh_tree()` makes a checkout for each standing request, and `freeze()` makes none. Test-only step: one default frozen-state seed for 27 tests (about 1.3 CPU s); the report named 28, but one test changes its base before it freezes. copies-unit proposals: one fetch for refs and the exact base (2.2 s ceiling), one metadata query (0.8 s ceiling). Results are in next item 6b.

### Phase 170 — The four unheld lock-contention tests use forked children  · status: done
**Depends on:** none

#### As-built

- Checkpoint `195ea9cda`. Four lock-contention tests start their contenders as forked children: the simultaneous watch alerts test (`test_ci_points.py`), the parallel admission starts test (`test_detached_runs.py`), and the concurrent registration and JSON append tests (`test_agents_log.py`). `scripts/lib/fork_test_support.py` (`ForkChildren`: `pipe`, `start`; `ForkChild`: `pid`, `is_alive`, `result`) owns start, pipes, output capture and cleanup; cleanup signals the child directly when its process group does not exist yet. Its tests use pipes, not multiprocessing events: a first check run hung 2h10m in an event `set()` after a killed waiter. aws pairs: 2.06 CPU s saved per gate (1.00, 0.65, 0.40); the helper tests cost 0.13 CPU s locally.

### Phase 171 — The crate run tests share one default frozen state  · status: done
**Depends on:** none

#### As-built

- Checkpoint `e870b2059`. `test_crate_run.py` builds one default frozen state for each class in a `tempfile.TemporaryDirectory`; 27 prerequisite tests copy it and rebuild ownership and locks. `test_moved_destination_clean_overlap_is_merged_and_reproved` keeps the real freeze: it changes the base first. All 96 tests and 587 assertions stay. aws CPU: 59.32 to 58.44 s (0.89 s). The three judgment continuations (`test_crate_run.py:970`) stay unseeded.

### Phase 172 — The Pushover notice tests keep only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- Checkpoint `fc3900f9b`. Rule 2 on `notify/test_pushover.py`: 86 to 86 tests. Each rare case guards delivery, saved send records, status or private data. The family is at its floor.

### Phase 173 — The test-time trend shows the booked cost of each aws gate  · status: done
**Depends on:** none

#### As-built

- Checkpoint `8c7e63ab5`. `show.py` `gate_costs()` adds `ledger.gate_allowance(row).usd` to the box-hour cost. `read_snapshot()` already decodes `booked_allowance`, so no `priced_snapshot` call is needed. `TREND_CACHE_VERSION` is 4, so each cached day is priced again once. The trend cost tests carry booked allowances that differ from `allowance_usd`.

### Phase 174 — Rank the test work by gate seconds saved per work hour  · status: done
**Depends on:** none

#### As-built

- Checkpoint `f1a98808e`. Read-only ranking; report at `phases/174/gate_value_ranking.md` in the unit session. Gate wall time follows CPU over 32 slots (r 0.994); the fixed cost per module is about 133 of 4,664 CPU s, so test bodies hold 97%. Scheduling is already longest-first. Gate records then had no module start times (report phase 50 adds them). Ranking by estimated gate seconds per work hour: admission fixture imports (36 CPU s, 6 h), coverage CLI in process (7.9 s, 2 h; Phase 178), unused ledger imports (1.87 s, 0.5 h; Phase 178).

### Phase 175 — Check whether affected-only merge gates would have caught the recorded failures  · status: done
**Depends on:** none

#### As-built

- Checkpoint `8f30bce69`. Read-only replay of the affected-test selection on 62 failed cloud merge gates (42 trees) since 11-08. Of 35 trees with a commit, the selection includes every failing module on 25, some on 4 and none on 6; 7 trees have no commit object. Most misses are whole-repository audits and fixtures that read a config file (Phase 176).

### Phase 176 — A targeted test run selects the whole-repository checks and the tests whose fixtures read a changed config  · status: done
**Depends on:** Phase 175

#### As-built

- Checkpoint `c6a39ab84`. `affected_modules.py` adds rooted source scans, fixture config reads and named paths to targeted-run selection. Scan evidence stays inside the called function and its root, and keeps the scan folder and recursion mode. An unresolved root or pattern selects at any depth under the repository root. An absolute literal under the repository root is a repository path. 55 replays keep every old selection. Of 12 replayable historical misses, 8 are caught and 4 remain; 3 more sit on trees whose commits are gone and stay unverified; builds accepted each (general import closure ruled out; `test_scratch_guard` and `test_quota_alert_delivery` not caused by the change; `test_merge_checkpoint_batch` closes in Phase 189). Added modules per targeted run: median 290, largest 478 (source scan 241). Four repair rounds; the last two fixed regressions only. Full merge gates unchanged.

### Phase 177 — Find the shared costs inside test bodies across the whole gate  · status: done
**Depends on:** none

#### As-built

- Checkpoint `3360d8b15`. Read-only census of the commands that test bodies start, in 137 high-cost and 30 random small modules (60.78% of median gate CPU); report at `phases/177/body_command_census.md`. Measured leaders: module_run task family 598.5 CPU s, `python3 -c` 166.8 (2,081 starts), `progress_history.py` 98.9 (390), `build_targets.py` 90.9 (541), `admission_client.py` 79.9 (467), `git rev-parse` 56.8 (56,622 calls). Ranked gross ceilings per work hour: recorder reuse 19.17 (Phase 182), target metadata reads 18.69, Git metadata 15.58, model resolution 13.86, admission client reuse 10.95. The census replaced `task_cpu.task_ids` in memory after a task name with byte `0xff` broke UTF-8 decoding.

### Phase 178 — The coverage report tests run the report in process, and the ledger fixture drops two unused imports  · status: done
**Depends on:** none

#### As-built

- Checkpoint `35eaebdf1`. `test_coverage_report.py` `report()` calls `coverage_report.main` in process through `invoke_cli`; one test keeps the real CLI through `lib/py`. `ledger_test_support.py` imports `style_plan` and `declarations` inside the two fixture methods that use them. aws pairs: `test_coverage_report.py` 13.56 to 3.10 CPU s; four ledger importers saved 0.23–0.35 s, `test_crate_run.py` -0.03 (noise).

### Phase 179 — Answer three questions on slow verify tests, coverage overlap and a fast-only gate  · status: done
**Depends on:** none

#### As-built

- Checkpoint `b69fac85d`. Read-only answers to item 80 A, B and C; report at `phases/179/gate_size_questions.md`. A: 338 of 414 slow verify tests start the full `verify.sh` (496 launches); at least 32 tests need the real process path. B: no full-folder `coverage_overlap.py` run exists; `scripts/direct` would cost about 2,545 CPU s and 52 serial minutes (estimate). C: a gate with only tests below 0.5 s keeps 604 of 757 modules, about 1,408 CPU s and 60 s wall (estimate; measured full gate 4,827 CPU s, 204 s). dwight: 5 of 43 failed trees (about 12%, a low estimate) fail only on slow tests.

### Phase 180 — Collect line coverage overlap across scripts/direct  · status: done
**Depends on:** none

#### As-built

- Checkpoint `68da1fa10` (plan only). One read-only `coverage_overlap.py` run over 207 `scripts/direct` modules: 1,558 tests, all pass; collector 1,711 CPU s, 43.5 min wall. 0 known, 0 candidates: every test has `child outlived its test`, from a collector defect (a launch with no seen exit counts as alive for the rest of the run). 618 tests have only that cause. Phase 184 repairs the collector and repeats the run.

### Phase 181 — The wait-holder tests call the real wait functions, and keep one full verify.sh run per wait kind  · status: done
**Depends on:** none

#### As-built

- Checkpoint `68da1fa10`. In `test_verify_wait_holder.py` three tests call the real hold and route functions (`start_hold_step`, `start_pinned_route`) in place of a full `verify.sh` entry. 27 tests; 126 assertions kept and 7 added. Fixtures unchanged. The verify keeps stay: a full entry for each wait kind, holder changes, exact NotRecorded lines, both owner paths, the memory-close retry. aws pairs: 63.99 to 62.61 CPU s (1.37 s). Local separate runs claimed 25 s: noise. The full-entry keeps hold the rest of the cost.

### Phase 182 — Review launches start the recorder fewer times, with the same pass records  · status: done
**Depends on:** none

#### As-built

- Dropped; nothing landed. A trial kept one `progress_history.py` server per review launch (bash coproc) with light relay clients. aws pairs: the three review-launcher modules saved 1.57-1.79 CPU s each; `test_progress_history.py` +0.54, `test_assign_claude_follow.py` +0.11; net about 4.45 CPU s per gate. Peak memory rose up to 111 MiB. Blind reviews found two blockers: SIGPIPE in cleanup replaced the exit status, and `coproc` needs Bash 4 (the repository keeps Bash 3.2). Simple ranks above Fast. sdlc accepted the drop and gave a go for a lighter recorder import (Phase 185).

### Phase 183 — The Mac-only tests call the real verify.sh functions where the decision is in one function, and keep the full entries verify named  · status: done
**Depends on:** none

#### As-built

- Checkpoint `8fe4448ec`. In `test_verify_mac_only.py` three tests call the real policy, eligibility and result functions in place of a full `verify.sh` entry; full entries 23 to 20. 18 tests and 115 assertions kept. Fixture unchanged. The verify keeps stay at their base boundary (signals, the Mac-only guarantee, environment wiring, the cached-pass refusal, the leak check, exact text, runner status 42). aws pairs saved 0.71 CPU s. Round 0 added 14 full entries (local CPU 33.8 to 50.9) because "keep" did not name the base boundary; Spec 3 now names it. The full entries verify named hold the rest of the cost; the next gain is a shared fixture change (next item 0).

### Phase 184 — The coverage collector stops one child with no seen exit from marking every later test unknown  · status: done
**Depends on:** Phase 180

#### As-built

- Checkpoint `0a6f179eb`. Cause: the collector gave a launch with no seen exit an end of infinity, so it counted as alive at every later test start. `line_collector.py` now wraps spawn and `waitpid` to see child exits, with a monotonic clock; a launch with no exit evidence still counts as alive (the reviewer blocker F001 kept that rule). New rows in `test_coverage_overlap.py` fail on the old code. Repeat run at `0a6f179eb` over 207 `scripts/direct` modules: 1,558 tests, all pass; 617 known (was 0), 941 unknown, 335 candidates; collector 1,665 CPU s, 45.8 min wall. Top candidate modules: `test_progress_history` 124, `test_phase_table` 49, `test_findings` 41, `test_phase_process` 40, `test_phase_reservation` 35. Largest unknown causes: unverified Bash launches 729, shared thread 602, child outlived its test 589 (most from `test_tree_watch` Git and the `test_verify_hold_*` Python children). Candidates are not removal approvals.

### Phase 185 — The recorder commands that review launches call import less  · status: done
**Depends on:** none

#### As-built

- Checkpoint `cbe16dd36`. `progress_history.py` imports `phase_reservation`, `statistics`, `agents_log` and `tag_inventory` inside the functions that use them; function and class logic unchanged; no new module. aws pairs saved 0.43–1.00 CPU s in six caller modules (review launcher, trees, style, `test_assign_claude_follow.py`, `test_verify_wait_holder.py`), about 2.7 s in all; `test_progress_history.py` 0.03 s and `test_verify_mac_only.py` −0.19 s. Local separate runs showed no gain: only pairs decide. Replaces the dropped Phase 182 server design.

### Phase 186 — The verify test fixtures answer fixed Cargo calls from a shell script, not a Python start  · status: done
**Depends on:** none

#### As-built

- Checkpoint `a8054dadf`. `install_fixed_cargo` in `verify_mac_offload_test_support.py` writes a POSIX shell `cargo` that answers the fixed replies (`--version`, metadata, `nextest run` status) and appends the same `TEST_CARGO_EVENTS` line as the Python stub; it exits 1 when the append fails. Other calls (`TEST_CARGO_HOLD`, signals, PID files, observers) still go to Python. `verify_hold_wait_test_support.py` and `verify_ssh_targets_test_support.py` use it; `verify_token_wait_test_support.py` is unchanged. `test_fixed_cargo_replies_match_python_events` in `test_verify_mac_only.py` compares both stubs byte for byte, including a `/dev/full` row. 145 importers, 2,355 tests pass. Three aws pairs saved about 1.2 CPU s per run: `ssh_targets_routing` 0.63, `wait_holder` 0.39, `token_renew` 0.22, `hold_events` 0.06, `mac_only` −0.01 (one new test), `result_environment` −0.06. The local 25 s figure was load noise: Python stub starts are not the main cost of these modules.

### Phase 187 — The task CPU measure reads a task whose name holds bytes that are not UTF-8  · status: done
**Depends on:** none

#### As-built

- Checkpoint `58aaa15cc`. `task_ids` in `task_cpu.py` reads `/proc/<pid>/status` as bytes and parses only `Tgid:` and `PPid:`. Two rows in `test_module_cost.py`: a `Name:` with byte `0xff` (fails on the old code) and an ordinary status. Nothing else changed.

### Phase 188 — The coverage collector verifies the Python descendants of a Bash launch  · status: done
**Depends on:** Phase 184

#### As-built

- Dropped; nothing landed. A trial traced each Bash launch with Linux `strace` to prove every descendant (+364 lines, an `strace` dependency). Sample of the 10 modules that hold the 59 tests with only `unverified launch bash`: 2 recovered. With real system binaries (`date`, `mkdir`, `dirname`, `cat`, `rm`, `mv` and others) added as leaves, the projection is 46 of 59, and the folder goes from 617 to 663 known of 1,558. The other 13 stay unknown (the `py` wrapper, fixture executables). The folder records cannot project more. Simple ranks above a 3% coverage gain, and no removal work is approved to use it. Patch: `phases/188/bash_descendant_evidence.patch` in the session folder.

### Phase 189 — A targeted test run uses the declared scan folders of the tests that scan the tree  · status: done
**Depends on:** Phase 176

#### As-built

- Checkpoint `60e5efdf6`. `config/merge_gate.conf` `scan_roots` declares, per tree-scanning test module, the folders and files it reads; `affected_modules.py` selects a declared module only when a change falls under one of them, in place of the whole-tree source scan. An invalid or unknown declaration fails loudly to the full suite; a declared module absent from the tree gives `FullSuite` with a graph error. The declarations for `agents/test_models_conf_publish.py` and `lint/test_style_review.py` were dropped (reads unverified). Two repair rounds: loud failure on a malformed word, five data-path declarations added; the test rows sit in the existing scan test. Evidence over 55 replay rows, bound to the final hashes: 769 selections removed in 21 modules; added execution CPU median 2572.249 to 2519.426 s (largest 3503.011 to 3440.183); selector CPU median 9.77 to 9.96 s. Every row keeps the Phase 175 selections and the 13 recovered Phase 176 misses; 36 unverified pairs stay selected.

### Phase 190 — Measure the repeated target-command work in three verify test modules  · status: done
**Depends on:** none

#### As-built

- Research; no commit. Target commands cost 28.462 CPU s in `test_verify_wait_holder.py` (7.420), `test_verify_mac_only.py` (11.064) and `test_verify_ssh_targets_routing.py` (9.978), all required eligibility, probe, reserve and release work. Repeats that read unchanged data: `target_platform` (`verify.sh:2628`), `target_for_settings` (`verify.sh:2639`), and the reserve command that `route_test` builds twice per attempt (`verify.sh:2848,2865`). Estimate, not measured: 0–0.22 CPU s for 446 excess reads. Owner proposal sent to verify-unit via builds: build `ssh_reserve_hook` once per `route_test` attempt; natest recommends no action at this gain. Report: `phases/190/target_command_report.md` in the session folder. Architect after Phase 190: the tested verify harness changes are at a practical floor; the next verify step is a startup-reuse owner trial (next items).

### Phase 191 — Profile the three slowest test modules outside verify and name their removable work  · status: done
**Depends on:** none

#### As-built

- Research; no commit. Local profiles (161 tests pass): `test_fast_track.py` 46.1 CPU s (Git 21.3 s in 7,596 starts, `fast_track.py` CLI 11.0 s), `test_crate_run.py` 55.5 s (26,619 processes), `test_standing_checkpoint.py` 6.9 s (the 39.9 s rolling median is not a paired baseline). All three already use class fixtures; most Git work supplies race and recovery proofs. Bounded estimates, not measured: zone handler called directly in function cases (`test_fast_track.py:316`, natest) 0–2.06 s; skip frozen checkout preparation for terminal resumes (`style/crate_run.py:979`, style-unit with copies-unit review) 0–2.86 s; single-file frozen seed (`test_crate_run.py:135`) 0–1.09 s; command adapter for direct publication helpers (`test_standing_checkpoint.py:237`) 0–0.78 s; extended frozen seed (`test_crate_run.py:102`) 0–0.57 s; fixed seed Git metadata (`test_fast_track.py:275,298`) 0–0.26 s. First aws trial: the zone handler change, after the test owner's go. Report: `phases/191/module_profile_report.md` in the session folder.

### Phase 192 — The fast-track tests run the zone drain through its real handler in process  · status: done
**Depends on:** none

#### As-built

- Checkpoint `46b4a770b`. In synchronous function cases, `FastTrackTests.command` runs the known `zone.py drain` through the real `zone.main` with `invoke_cli` and restores the environment, `user_zone.CONF`, cwd, stdout, stderr and exit status on success, nonzero exit and exception. The class seed keeps its common Git directory and first main commit. The full CLI case and every interruption, concurrent-process and deadline case stay real processes. 50 tests and 308 assertions kept. aws pairs: 53.77 to 51.19 CPU s (2.63 s per run); `lib/test_zone.py` unchanged. Local unpaired runs showed no gain.

### Phase 193 — The crate-run and standing-checkpoint tests reuse class seeds and the command adapter  · status: done
**Depends on:** none

#### As-built

- Checkpoint `c2bc18282`. `test_crate_run.py` adds one single-file frozen class seed (`paths=("src/lib.rs",)`) for thirteen setup calls and moves seven setup-only cases onto the default `frozen_tests` seed; each test restores its private files and opens its own ledger. `test_standing_checkpoint.py` routes the direct publish and gate helpers through `run_style_command` for `style_plan` calls only; Git calls keep their lock descriptors, and one publication-to-footprint child path and both notification CLI calls stay. The manifest, custom-source, changed-manifest, shared-proposal, dry-run, loader and pre-freeze cases keep their live paths. 111 tests and 687 assertion nodes kept. aws pairs: `test_crate_run.py` 58.29 to 57.86 CPU s (0.43 s), `test_standing_checkpoint.py` 10.25 to 9.27 (0.98 s).

### Phase 194 — A terminal crate-run resume skips frozen checkout preparation  · status: done
**Depends on:** Phase 193

#### As-built

- Checkpoint `7a5781915`. `CrateRun.advance` (`crate_run.py:977`) looks up the package and its saved stage before frozen checkout acquisition and returns for `ABANDONED` and `INTEGRATED`; the `serial` run lock and the `complete_run` context stay around the return, and the nine other stages still acquire the checkout. The proof (in the checkpoint message) shows that the terminal body, `complete_run`, `copies.workspace`, `copies.end_workspaces` and the `scratch` removal path read the canonical manifest, worker records, holds and the copies registry, never the frozen checkout; the skipped work is the unused `copies.standing` lifetime. One row in an existing terminal cleanup test (`test_crate_run.py:511`) fails on the old code. 96 tests and 587 assertions kept. aws pairs: `test_crate_run.py` 58.06 to 56.15 CPU s (1.91 s); `test_bulk_run.py` unchanged.

### Phase 195 — Profile the copy-guard source scan and name its removable work  · status: done
**Depends on:** none

#### As-built

- Research; no commit. Local runs: `copies/test_copy_guard_sources.py` 34.1 and 20.2 CPU s (two runs, both pass). Step split: Python policy evaluation 15.8–16.2 s, shell checks 2.8–3.0 s, AST parses 2.0 s, file reads 0.03 s, no child processes. Both tests already share one scan; each file is read and parsed once. Candidates (bounds, not measured; all queue-owned in `scripts/copies/copy_guard.py`): allocate fallbacks only for missing keys (`:797`) 0–9.8 s; combine scope traversals (`:900,1124`) 0–1.8 s; smaller items below 0.4 s. First aws trial: the `:797` change alone, three pairs, all 50 policy tests kept, after queue's go. Report: `phases/195/copy_guard_report.md` in the session folder.

### Phase 196 — Profile the bulk-run interruption tests and name their repeated preparation  · status: done
**Depends on:** none

#### As-built

- Research; no commit. Local runs: `style/test_bulk_run.py` 34.6 and 35.6 CPU s, 108 tests pass, 11,303 process starts per run. The four interruption subtests at `test_bulk_run.py:713` (one method) use 2.4–2.6 CPU s: cleanup 0.59–0.62, recovery 0.61–0.64, tested-stage 0.53–0.54, startup 0.25–0.26, shared fixtures 0.40–0.43. They already share one repository and staff seed. Candidates (bounds, not measured; natest-owned): prepare findings once before the seed copy (`:716,734`) 0–0.09 s; install fixed tools before the seed copy (`:716,736`) below 0.001 s. Both are below what three aws pairs can detect, so no trial runs; the interruption cases are at their practical floor. The rest of the module's CPU is in the other 104 tests. Report: `phases/196/bulk_run_report.md` in the session folder.

### Phase 197 — The copy-guard policy allocates fallbacks only for missing keys  · status: done
**Depends on:** none

#### As-built

- Checkpoint `90cd75ec3`. `_join_bindings` (`copy_guard.py:797`) builds the `ScalarValue(UnknownArgument(key))` fallback only when a branch lacks the key, in place of the eager `dict.get` default; the values given to `_union` are unchanged (reviewers compared 4,805 and 312 cases with the old code). No test changed; 275 importer tests and all 50 policy tests pass with unchanged counts. aws pairs: `copies/test_copy_guard_sources.py` 28.82 to 19.25 CPU s (9.63 s, 3/3 rounds); `copies/test_copy_guard.py` unchanged. queue reviewed and approved the change; its follow-up suggestion (`_union` linear scan) is Phase 198.

### Phase 198 — The copy-guard policy finds repeated union values by hash, not by a list scan  · status: done
**Depends on:** Phase 197

#### As-built

- No gain; nothing landed. Two queue-approved `_union` versions (`copy_guard.py:786`) were measured in aws pairs against `96e8e395f`: a dict used as an ordered set made `copies/test_copy_guard_sources.py` 3.69 CPU s slower (19.21 to 22.90, 3/3 rounds), because frozen dataclass hashes are not cached and walk every nested tuple on each insert; an identity fast path in front of the old list scan made it 0.61 s slower (19.17 to 19.78, 3/3 rounds). `copy_guard.py` is unchanged. Do not retry hashed membership for these value types without a cached hash.

### Phase 199 — Measure repeated target metadata reads within one build-target request  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. Report: `phases/199/target_reads_report.md` in the run folder. One target command costs 0.11 to 0.35 local CPU s (`eligible` 0.30–0.35, `reserve` 0.28–0.33, `register-local` 0.14–0.17, `release-wait` 0.11–0.13), so the Phase 177 group cost (541 starts, 90.862 local CPU s) is mostly process start, not repeated reads. Combinable reads are small; bounds overlap and are not savings: parsed settings outside AWS 0–0.378 s (`scripts/mac_test/offload.py:1053`), repository metadata 0–0.328 s (`scripts/buildlog/repository.py:46`), target registry 0–0.309 s (`scripts/build_targets/target_config.py:134`, already cached for `eligible` and `release-wait`), validated maps 0–0.144 s and scalar settings 0–0.050 s (`scripts/lib/conf.py:174,117`), Cargo manifests 0–0.014 s. resources and verify own every candidate; the smallest first trial is the adjacent reads at `offload.py:1057–1058` (0–0.131 s). Two SSH routing trace passes failed one unchanged assertion (an unexpected Mac run seen only under tracing); the CPU pass succeeds.

### Phase 200 — Measure repeated Git metadata queries within one caller  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. Report: `phases/200/git_metadata_report.md` in the run folder. Measured inclusive caller CPU (do not add): `copies.git` 4,479 calls 4.450 s; `copies.commit_at` 1,321 calls 1.448 s; `copies.main_checkout` and `copies.repository_name` 2,397 calls 2.248 s each; `style.run_git` 8,510 calls 5.873 s; fixture Git wrapper 650 calls 0.371 s. Candidate bounds (not savings): combine commit and tree reads 0–2.039 s (`style_ledger.py:1938–1940`, style); combine publication metadata 0–0.847 s (`models_registry.py:362,536`, `main_push_lock.py:22`, sdlc and devtools); combine the bare-flag query 0–0.755 s, 799 starts (`copies.py:476,478`, queue); reuse a verified commit 0–0.459 s (`style_ledger.py:2709,1939`, style); reuse workspace identity 0–0.216 s and common directory 0–0.147 s (`copies.py:965,982,981`, queue); fixture: reuse stable ledger locations 0–0.157 s (`ledger_test_support.py:355`, natest). Fresh refs and working-tree checks stay live. The first trial is the copies bare-flag query after linked-layout coverage.

### Phase 201 — Record-content tests call the recorder in process  · status: done
**Depends on:** none

#### As-built

- Checkpoint `1674a8375`. `scripts/buildlog/test_record.py` runs its record-content cases through `recorder.main` and `step_context.main` in process with one `invoke_cli` helper (`test_record.py:169`). The helper sets the full environment, working folder, argv, stdin and captured output per call, maps `SystemExit` to the status, patches `recorder.detach` (`setsid` and descriptor closure), and restores all of them after the call. Real CLI starts stay for `test_step_record_fields`, the metadata stdin case, the entry-point case (now with an argument-error status) and the shell integration cases. All 84 test methods and every assertion stay; no production file changed. report approved the file at SHA-256 `feb6fcda`. aws pairs: `buildlog/test_record.py` 22.90 to 11.50 CPU s (11.40 s, 3/3 rounds); `test_record_rerun.py` 0.25 s; `test_step_row.py` unchanged.

### Phase 202 — Hold-event tests run the recorder in process  · status: done
**Depends on:** none

#### As-built

- Checkpoint `9e14aa8fe`. `scripts/build_hold/build_hold_test_support.py` runs the hold-event recorder through the real `record.main` in a thread named `hold-event-recorder`, in place of one detached Python process per hold event. The row and its log path resolve under the caller environment and cwd before the caller continues; the real `store.append_line` write completes in the thread; `reap_recorders` joins every writer before a read and before teardown. The thread calls `record.main` directly, so the `record` module bindings stay stable through an append error (review fix F001; an earlier `invoke_cli` wrap restored them while the thread ran). Four cases keep real recorder processes: detached launch and reaping, two-holder record order, a locked log, and the launch-failure path. All 141 test bodies and assertions stay; no production file changed. report and resources gave the go; report checked the final support file at SHA-256 `9fd1b6cb`. aws pairs on the final file: `build_hold/test_build_hold.py` 30.72 to 9.39 CPU s (21.38 s, 3/3 rounds); wall 18.4 to 13.0 s; peak 616 to 158 MiB; `test_override_guard.py` unchanged.

### Phase 203 — Phase-table tests call the phase-table command in process  · status: done
**Depends on:** none

#### As-built

- Checkpoint `52d1e5952`. `scripts/direct/test_phase_table.py` runs its show, prune, archive and refresh content cases through `phase_table.main` in process with the shared `invoke_cli` helper (`scripts/production/cli_fixture.py:84`). The test points `showrunners.NOTIFIER_STATE_DIR` at the fixture folder and restores it after each call. `test_show_help_loads_outside_repository` keeps the real CLI entry path. All 97 test methods and 531 assertions stay; no production file changed. sdlc gave the go; file SHA-256 `98530a20`. aws pairs: 12.88 to 3.03 CPU s (9.85 s, 3/3 rounds); wall 15.7 to 5.8 s.

### Phase 204 — Screenshot tool tests call the tool in process for argument and validation cases  · status: done
**Depends on:** none

#### As-built

- Checkpoint `d3269a529`. `scripts/hana_shot/test_hana_shot.py` runs its argument and validation content cases through `hana_shot.main` in process with the shared `invoke_cli` helper. A test helper gives each direct call a private `worker_pool` and `EXIT_SIGNAL_LATCH` and closes the pool after the call. Eighteen cases keep real CLI starts: entry and cold imports, timeout limits, traceback output, background cleanup at exit, keep-awake child lifetime, and signal delivery. All 117 test methods and 575 assertions stay; no production file changed. natedev gave the go; file SHA-256 `fecae85b`. aws pairs: 24.95 to 6.88 CPU s (18.07 s, 3/3 rounds); wall 25.9 to 7.7 s.

### Phase 205 — Measure build-target command starts that tests could run in process  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. Report: `phases/205/content_call_report.md` in the run folder (160 modules, with starts, CPU, source lines, owners and isolation needs). Measured: 771 direct target-command starts (136.859 local CPU s), 211 target-wrapper starts (30.136 s) and 11 cold entries (1.092 s). Removable CPU under the verify conditions is zero in every module: direct content tests already run in process; the remaining starts check shell integration, imports, guards, waits, signals or ownership. No aws trial qualifies. All 160 modules pass after one repeat caused by a build hold.

### Phase 206 — Copies asks Git for the bare flag in one query  · status: done
**Depends on:** none

#### As-built

- `scripts/copies/copies.py` reads the common dir, the git dir and the bare flag with one `git rev-parse --path-format=absolute --git-common-dir --git-dir --is-bare-repository` call; it used two. Table rows in `scripts/copies/test_copies.py` cover normal, bare, separate-metadata and linked-worktree repositories on the old and new code; all 120 test methods remain. 25 importer modules pass (1,469 tests). aws pairs, 3 rounds: `copies/test_copies.py` 30.82 → 30.43, `style/test_crate_run.py` 56.07 → 55.00, `style/test_bulk_run.py` 43.31 → 43.06 CPU s (1.70 s saved). queue reviewed the diff. Checkpoint `5502f4ed1`.

### Phase 207 — Measure where model resolution spends CPU in tests  · status: done
**Depends on:** none

#### As-built

- Research only; no repository file changed. Report: `phases/207/model_resolution_report.md` in the run folder. `production/test_add_unit.py` costs 29.98 and 28.45 CPU s in two runs; 110 registry-reader starts cost 7.07 s. Per caller (reads / publication / catalog): add_unit 110 starts 5.585 s / 0 / 0; models_conf_publish 50 starts 2.532 s / 1,703 tasks 17.674 s / 720 tasks 3.285 s; agent_exec 48 starts 2.624 s; assign_claude_follow 14 starts 2.923 s; add_showrunner 44 starts 2.723 s. Snapshot reuse alone removes no start; the cost is Python starts. Ranked candidates pass a parsed table into an existing shell resolver: `models_registry.py:135` (models; 50 starts; 0–3.392 s), `add_unit.py:459` (devtools and sdlc; 64 starts; 0–3.219 s), `assign.py:418` (sdlc and devtools; 12 starts; 0–2.002 s). Rejected: a gate-wide snapshot, edit-base reuse, skipped catalog synchronization, reuse of the missing add-showrunner registry, nested launch reuse.

### Phase 208 — The Claude model resolver takes the parsed launch table  · status: done
**Depends on:** none

#### As-built

- `claude_model` in `scripts/lib/models_registry.py` builds one `LaunchModelConfiguration` per call and sends `configuration_shell(configuration)` through stdin to the existing Claude model shell, so the shell starts no registry-reader Python child. No resolved model, catalog or snapshot is reused. The `scripts/notify/test_review.py` process fixture accepts `input` (default `None`) and forwards it (sdlc, 2026-11-12). 44 importer modules pass (2,634 tests). aws pairs, 3 rounds: `notify/test_review.py` 10.38 → 3.38, `production/test_add_unit.py` 23.72 → 21.53, `direct/test_assign_claude_follow.py` 33.49 → 32.78, `agents/test_agent_exec.py` 19.69 → 19.60 CPU s (10.04 s saved). sdlc approved the design and saw the numbers. Checkpoint `ce9febf6d`.

### Phase 209 — The style ledger reads the commit and its tree in one Git query  · status: done
**Depends on:** none

#### As-built

- `_tip` in `scripts/style/style_ledger.py` reads the commit and its tree with one `git rev-parse --end-of-options <c>^{commit} <c>^{tree}` call; it used two. A reply that is not the echoed marker and two object ids (40 or 64 hex) raises `GitReadFailed` with status 0, so a revision range keeps a typed failure; missing, non-commit and ambiguous names keep status 128. `test_tree_entries_share_commit_and_bare_tree_inventory` in `scripts/style/test_style_ledger.py` gets four rows (missing, tree id, ambiguous prefix with SHA-1 and SHA-256 input pairs, range). By builds' order, `scripts/production/test_add_unit.py` sets `HERDR_BIN=/nonexistent/herdr` in `test_resume_uses_the_renamed_native_owner_for_arguments_and_tab`; that test raised `HerdrMissing` on a host without herdr (the aws box) since it came in (`c8dec492b`). aws pairs, 3 rounds: `style/test_style_ledger.py` 13.32 → 12.53, `style/test_style_ledger_findings.py` 27.20 → 26.20, `style/test_style_ledger_tickets.py` 23.22 → 22.37 CPU s (2.68 s saved); `test_add_unit` passes on the aws box. style approved through sdlc. Checkpoint `72252ade3`.

### Phase 210 — Usage report tests call the report in process  · status: done
**Depends on:** none

#### As-built

- `report()` in `scripts/usage/test_usage_report.py` calls the usage report `main` in process through `invoke_cli` (`scripts/production/cli_fixture.py:84`); four metric cases use scoped `METRICS` patches. Four tests keep a real process: the CLI entry with cold imports, the SQLite snapshot during a writer commit, and two `-c` scripts with their own assertions; each keeps its timeout. One embedded `assert main(...) == 0` became an `assertEqual` on the in-process status (Work Order authorized). Report script starts fell from 74 to 1. `scripts/agents/test_restart.py` binds a private `HERDR_BIN` in `RestartTestCase.setUp`; the fake-CLI override stays. On the aws box the module had 19 failures and 105 errors per run (`HerdrMissing`); now all 107 pass. aws pairs, 3 rounds: `usage/test_usage_report.py` 21.93 → 6.98 CPU s (14.92 s saved); `agents/test_restart.py` 23.15 (stops early on errors) → 24.08 CPU s, all pass. sdlc gave the owner go. Checkpoint `db1ec4e5e`.

### Phase 211 — Escalation tests call the escalation command in process  · status: done
**Depends on:** none

#### As-built

- `scripts/message/test_escalate.py` calls the escalation command in process; escalate process starts fell from 57 to 3. Tests that need a real process keep one. All tests and assertions stay. aws pairs, 3 rounds, 31 tests: `message/test_escalate.py` 13.13 → 3.93 CPU s (9.19 s saved). sdlc gave the owner go. Checkpoint `944dad03d`.

### Phase 212 — Showrunners tests call the showrunners command in process  · status: done
**Depends on:** none

#### As-built

- `ShowrunnerFixture.cli` in `scripts/production/test_showrunners.py` calls `showrunners.main` in process through `invoke_cli(production_state=True)`. Calls with pane or caller arguments keep the real CLI process. Showrunners Python starts fell from 28 to 4. All 38 tests and 154 assertions stay. aws pairs, 3 rounds: `production/test_showrunners.py` 5.03 → 2.47 CPU s (2.56 s saved). sdlc gave the owner go. Checkpoint `6ad7a4767`.

### Phase 213 — The unit director resolver takes the parsed launch table  · status: done
**Depends on:** none

#### As-built

- `director_agent` in `scripts/production/add_unit.py` reads the launch configuration in process through `models_registry.launch_configuration(os.environ, registry=models_registry.registry_path(os.environ))` in the script's checkout. The resolver shell gets the parsed table through stdin: `{ IFS= read -r -d "" table; _models_table_load "$table"; }`. Read errors become a Refusal. `models_registry.registry_path(environment)` is the one rule for `MODELS_CONFIG_FILE` or HOME. Registry-reader starts fell from 64 to 0. All tests stay. aws pairs, 3 rounds: `production/test_add_unit.py` 20.07 → 16.80 CPU s (3.28 s saved); `notify/test_review.py` no change. sdlc approved the diff. Checkpoint `719978efd`.

### Phase 214 — The assignment resolver takes the parsed launch table  · status: done
**Depends on:** none

#### As-built

- `resolve_model` in `scripts/direct/assign.py` reads the launch configuration in process with `models_registry.registry_path(env)` and sends the parsed table to the resolver shell through stdin; `call()` takes `input=`. The read form is errexit-safe: `source "$1" && { IFS= read -r -d "" table; _models_table_load "$table"; } || exit 2`. `_sync_catalog(path, environment)` reads HOME, the tier flag, the state file and both Codex sources from the call environment and runs the sync with it. `unit_effort.py` keeps its fresh editor read with `edit_base({**os.environ, OPERATION_ENVIRONMENT[1]: ""})`. Four test calls that passed `{}` pass the fixture environment, so no catalog sync starts in those tests. A direct `resolve_model` check under `SHELLOPTS=errexit` replaced a whole extra launcher row (1.80 s). aws pairs, 3 rounds: `direct/test_assign_claude_follow.py` 42.84 → 41.13 CPU s (1.55 s saved); net 1.45 s. sdlc approved the final diff. Checkpoint `b4906cdb2`.

### Phase 215 — Worker usage tests call the readout in process  · status: done
**Depends on:** none

#### As-built

- `readout` in `scripts/whoami/test_worker_usage.py` calls the readout `main` in process through `invoke_cli`. The script entry and cold-import checks keep real processes. All 27 tests and 73 assertions stay. aws pairs, 3 rounds: `whoami/test_worker_usage.py` 13.36 → 9.91 CPU s (3.44 s saved). sdlc gave the owner go. Checkpoint `745d1a5d8`.

### Phase 216 — Codex hook installer tests call the installer in process  · status: done
**Depends on:** none

#### As-built

- `run_installer` in `scripts/hooks/test_codex_hooks.py` calls the installer `main` in process through `invoke_cli`. Fresh install, dead server and closure cases keep real processes. Installer starts fell from 67 to 2. All 36 tests and 215 assertions stay. aws pairs, 3 rounds: `hooks/test_codex_hooks.py` 26.44 → 16.76 CPU s (9.68 s saved). sdlc gave the owner go. Checkpoint `b3b211e07`.

### Phase 217 — Codex wind-down tests call the wind-down command in process  · status: done
**Depends on:** none

#### As-built

- `run_script` in `scripts/production/test_codex_winddown.py` calls the wind-down `main` in process through `invoke_cli`. `start`, `triage`, `clear` and broadcast commands keep real processes; the status test keeps its CLI entry. Wind-down starts fell from 23 to 11. All 37 tests stay. aws pairs, 3 rounds: `production/test_codex_winddown.py` 16.91 → 12.16 CPU s (4.75 s saved); peak memory 128 → 143 MiB. sdlc gave the owner go. Checkpoint `ae26327bf`.

### Phase 218 — The unit lookup test module keeps only the tests that pay their way  · status: done
**Depends on:** none

#### As-built

- `scripts/production/test_unit_lookup.py` went from 67 to 60 tests under Rule 2. The removed tests checked a constructor type, timer and process-scan call counts, and a retired history tail reader. The `live_hosts` helper and unused `renamed_production` rows went with them. All 60 retained tests and 205 assertions are unchanged. Both blind reviews approved each removal. Checkpoint `76007751d`.

### Phase 219 — Gates and targeted runs stop at a time limit  · status: done
**Depends on:** none

#### As-built

- `config/merge_gate.conf` adds `GATE_TIME_LIMIT_FACTOR=1.5`. `scripts/test_times/gate_record.py` computes both limits from the newest `TOP_RUNS` passing records on the same vCPU count: a full gate uses the median gate wall time; a targeted run uses max(longest selected module median, summed module medians ÷ jobs). Any selected module with no passing history, or no history for the vCPU count, gives `NoGateTimeLimit` and one printed line. The index records `vcpus`; old records stay readable.
- `merge_gate.py` reaps finished jobs first, then applies the monotonic deadline and stops the rest through `stop_gate_jobs`. `cloud_gate.py` reads the result once more, then ends the box through the existing `terminate` call; `gate_box.py` enforces the limit on the guest. A result that finishes before the deadline passes.
- The red report reads `time limit: limit <s>; elapsed <s>; running modules: …`, then each failed module with its traceback tail. Owner notices go through `session_send.send_argv` and `send.py`, which reach unit names and staff IDs. The gate adds no signal handlers.
- One fix round closed three review findings (finished cloud result, finished local job, owner reach) and two sdlc requests. 994 tests pass in 30 modules; basedpyright clean. Live AWS teardown is not yet seen. Checkpoint `bd55aa60b`.

### Phase 220 — Pane summary tests call the summary function directly  · status: done
**Depends on:** none

#### As-built

- Three pane summary cases in `scripts/direct/test_assign_claude_panes.py` call `claude_worker._summary` directly through one `summary_turn` fixture method and the `WRITE_SUMMARY` constant (sdlc asked for both). The cleanup-before-cut case keeps the whole launcher. Launcher starts fell from 4 to 1. Three launcher exit checks became checks of the unchanged source log bytes, because `_summary` returns None; the launcher case still checks the exit. All 4 tests and 12 assertions stay. aws pairs, 3 rounds: `direct/test_assign_claude_panes.py` 8.26 → 2.46 CPU s (5.80 s saved); peak memory 157.7 → 164.0 MiB. sdlc approved the diff. Checkpoint `dcaafbc0c`.

### Phase 221 — Follow and records tests make content calls in process  · status: done
**Depends on:** none

#### As-built

- Each setUp in `scripts/direct/test_assign_claude_follow.py` and `test_assign_claude_records.py` turns on the existing `run_assignment` adapter. Nine cases keep real processes for startup hooks, child observations, recorder failures and status order. Both fixtures set `MODELS_CONFIG_TIER_ONLY=1`, so in-process calls start no catalog sync. All 18 tests and 136 assertions stay. aws pairs, 3 rounds: records 31.52 → 25.96 CPU s (5.56 s saved), peak 167.0 → 173.2 MiB; follow 32.16 → 30.92 CPU s (0.96 s saved), peak 220.2 → 225.1 MiB. sdlc approved the diff; move the repeated setUp into the shared launcher fixture when a third module adopts it. Checkpoint `a5bce07e7`.

### Phase 222 — The merge gate installs no signal handlers  · status: done
**Depends on:** Phase 219

#### As-built

- `scripts/production/merge_gate.py` and `scripts/test_times/module_run.py` install no signal handlers. Cleanup uses `cancellation.defer_cleanup_signals()`, which blocks signals through `pthread_sigmask`. The rollback handler and its `gate_box.py` caller are gone. Each gate writes one run record by atomic rename. The record contains process identities, groups, temporary roots, CPU tokens, and rollback intent. A clean end removes it. The next gate recovers a dead gate’s record. Recovery sends TERM, then KILL, to its groups even if the leader ended. Recovery restores tokens and removes folders. It checks HEAD under the checkout lock before rollback. Failed recovery keeps the record. Module children receive KILL when their parent dies. Signal tests require exact statuses: INT gives 1; other signals give `-signal`. Queue cleanup reads the previous mask before it blocks signals inside `try`. The queue test checks this order. Validation passed 323 tests in 17 modules. Checkpoint: `b17e9b84e`.

### Phase 223 — Simplify lens tests call the daily command in process  · status: done
**Depends on:** none

#### As-built

- `scripts/direct/test_simplify_lens.py` calls `simplify_daily.main` in process through `invoke_cli`. `assign_gate.called_by_assign` refuses an in-process reviewer (unittest is the ancestor), and the guard stays. `simplify_daily.py` names its launcher path in one constant, `AGENT_EXEC`; the in-process cases bind it to a private launcher with an admission stub (the `review_launcher_test_support.py:184` pattern). The full `assign.sh` case and the status-write failure case keep the real guard. All 15 tests and 80 assertions stay; assignment starts 18 → 2. aws pairs, 3 rounds: 19.23 → 9.67 CPU s (9.56 s saved), peak 143.7 → 148.1 MiB. sdlc approved the diff. Checkpoint `8ee605e7f`.

### Phase 224 — The module runner supervisor restores its signal mask on every path  · status: done
**Depends on:** Phase 222

#### As-built

- Audit only; no code change. `run_with_descendant_cleanup()` blocks SIGTERM, SIGINT, SIGHUP and SIGCHLD at `module_run.py:580` by design, so `signalfd` can read them. Its sole caller (`:664`) has no catch, so a `signalfd`, `pidfd_open` or `prctl` error ends the process. The test child restores SIGCHLD and the previous mask at `:607-608` before `main()`; parent loss kills it with SIGKILL. The supervisor restores the mask at `:659` before `sys.exit`; signal termination exits through `:653-658`. No path keeps a process running with the mask blocked. `test_module_run.py` (24), `test_module_cost.py` (10) and `test_merge_gate_suites_signals.py` (12) pass; basedpyright clean.

### Phase 225 — Change review tests prove contention without fresh interpreters  · status: done
**Depends on:** none

#### As-built

- `scripts/production/test_change_review.py`: the lock readiness case (`:1393`) uses two forked children, not fresh interpreters. The parent keeps the list lock until both children report a failed nonblocking lock attempt. The eight-add numbering case keeps one fresh CLI process (`:1724`) and seven forked processes. Each fork closes inherited lock descriptors and keeps process-group cleanup. All 136 tests and 545 assertions are unchanged.
- AWS paired trial (3 rounds): CPU 16.32 → 14.38 s; median peak 156.3 → 147.2 MiB. Local 13.73 → 9.50 s. Checkpoint `2cc7b7d02`.

### Phase 226 — Workers and claims tests share one in-process launch fixture  · status: done
**Depends on:** none

#### As-built

- `scripts/direct/assign_claude_test_support.py:633` `InProcessAssignClaudeLauncherFixture` holds one switch: its setUp calls the inherited fixture, sets `MODELS_CONFIG_TIER_ONLY=1` and turns on in-process content calls through `run_assignment` (`:445`). A `process_boundary` marker keeps 14 real-process cases (workers 2, claims 3, follow 5, records 4). Follow and records lose their own setUp copies. The adapter captures `check-launch` output so the staff-refusal assertions see stderr. All 29 test bodies and 200 assertions are unchanged.
- AWS paired trial (3 rounds, c7a.8xlarge), CPU s: claims 11.08 → 7.92, follow 30.87 → 28.28, records 26.66 → 17.28, workers 13.08 → 9.36 (18.84 s in all). Median peak rises 26–36 MiB per module (for example workers 216.4 → 249.5). Checkpoint `ff5068f46`.

### Phase 227 — Gate recovery frees CPU tokens across checkouts and rolls back only an idle checkout  · status: done
**Depends on:** Phase 222

#### As-built

- `scripts/production/merge_gate.py:799` recovery reads every checkout directory under `active-runs`, each under its own `LOCK_EX` directory lock (`:815`). A dead gate's FIFO CPU tokens return for a gate in any checkout.
- Each checkout run directory has an `operation.lock`. A live gate takes it `LOCK_SH` after its own recovery (`:859,864`) and keeps it until its clean record removal (`:875`). Rollback takes it `LOCK_EX | LOCK_NB` (`:766`) and checks HEAD and rolls back inside it. When busy, recovery frees groups, tokens and folders, keeps only the rollback intent, prints one line and leaves HEAD unchanged; a later start finishes the rollback. `scratch.copy_lock()` is unchanged; no signal handler is added.
- `test_merge_gate_suites_signals.py:81` gains two rows (other-checkout token return; deferred rollback under a live holder); both fail on the old code. 230 merge gate tests pass. Checkpoint `2c59524fa`.
- Open (routed by builds to sdlc devtools): `scripts/lib/build_folders.py:47,262,286` still installs signal handlers on the gate path through `temporary_build_folder()`.

### Phase 228 — The whole-machine cloud guest keeps no shared gate state  · status: done
**Depends on:** Phase 227

#### As-built

- Phase 222 made every gate run shared recovery, so the whole-machine guest reached `gate_state_dir()` and `test_gate_trial.py` `GuestTests.test_guest_uses_whole_machine_without_types_with_timeout_and_counts` failed. Now a `WholeMachine` run skips shared recovery (`merge_gate.py:1408`) and keeps its `run.json` and `operation.lock` in a private `merge-gate-recovery-*` directory under tmpfs (`:879`), removed at normal or failed exit. Nested runs keep their existing recovery owner. Shared recovery is unchanged; the guest test is unchanged. 179 aws target tests and 230 merge gate tests pass. Checkpoint `ef465ee86`.

### Phase 229 — Unit move and shutdown tests find and remove their in-process CPU  · status: done
**Depends on:** none

#### As-built

- `unit_move.processes_inside` scanned the host `/proc` and ignored `HERDR_PROC`, so one move mixed host processes with private test records. It now reads `herdr.proc_root()`; `herdr._proc_root` is renamed with no alias. The fixtures (`rename_unit_test_support.py`, `rename_test_support.py`) publish the private process records the host scan never needed; `UnitRenameFixture` links only its own direct children for one call and skips that bridge on Darwin. A direct test in `test_unit_move.py` covers exact, descendant, unrelated and deleted cwd paths. No assertion changes. aws pairs: unit move 18.22 to 17.47 CPU s, shutdown CLI 36.95 to 36.54 CPU s, lower in every pair; peak 148.0 to 147.4 and 226.7 to 225.7 MiB. natedev medians fell 32–35%, because natedev has many host processes. On the aws trial guest, 18 shutdown CLI resume tests fail on base and changed alike; impl4 diagnoses. Checkpoint `46ab6fa60`.

### Phase 230 — Find the tests that scan every host process  · status: done
**Depends on:** Phase 229

#### As-built

- Research only; no repository change. Report: unit session `phases/230/report.txt` (baseline `8d8ef549c`). 45 static scan sites; 209 of 210 paired comparisons pass. Host scan CPU on natedev, scan against a small private process view: `message/process_test_support.py:105` `OwnedTestProcesses.pin_descendants` 53.9 s (7 modules); `direct/verify_mac_offload_test_support.py:93` `processes_carrying` 35.0 s (70 modules); `lint/tmp_sweep.py:523` via `copies.scan_mirror_processes` 24.4 s (6); `production/merge_gate.py:618` `process_memory_mib` 11.6 s (15); `lint/memory_admit.py:873` 6.4 s (2); `direct/board.sh:311` `live_group` 5.0 s (79); `verify_token_wait_test_support.py:279` 2.4 s; `message/process_table.py:23` 1.5 s; `verify_token_ownership_test_support.py:36` 1.0 s; `lint/sweep.py:1230` 0.7 s. Each fix keeps real owned processes and reads only the owned PIDs or the selected root. Slow modules now: verify_wait_holder 90.9 CPU s (progress_history.py 89 starts 24.6 s; build_targets.py 50 starts 11.1 s), crate_run 56.2 (Git 24,108 starts 25.8 s), fast_track 37.5 (fast_track.py 22 starts 19.9 s; Git 7,446 starts 19.5 s).

### Phase 231 — Every test module run sees no host herdr  · status: done
**Depends on:** Phase 229

#### As-built

- The paired aws guest (`gate_box.py` paired environment) did not set `HERDR_BIN`, so 18 `agents/test_shutdown_cli.py` tests raised `HerdrMissing` on base and changed alike. `merge_gate.TEST_HERDR_BIN` is now the one definition; `test_module_environment` sets it after the inherited environment. The normal guest, both `module_cost.py` paths and `fast_track.fast_check` drop their copies; the paired supervisor embeds the constant beside the copied builder. `module_cost.py` now gives a module the gate's full environment. All 136 shutdown CLI tests pass through `module_cost.py` with `HERDR_BIN` unset. Checkpoint `0db93aadd`.

### Phase 232 — The chain415 gate failures are fixed or owned  · status: done
**Depends on:** Phase 231

#### As-built

- Two of the five chain415 failures came from this branch. `buildlog/test_gate_index.py` now expects the nullable `vcpus` column from Phase 219.
- Phase 222 masked cancellation signals only in the calling thread. A process-directed SIGINT taken by another thread broke `reap_gate_job`: it lost status and CPU, then raised `ChildProcessError`. `scripts/lib/cancellation.py` now owns `CANCELLATION_SIGNALS`, `defer_cleanup_signals` and `start_masked_thread`, which starts an existing thread under the mask so it inherits it. The gate_box guest memory monitor, the queue_place sampler, the `copies.available_tree` waiter and the admission test fixture loop start through it. QueuePlace records its child before the sampler starts. No signal handlers.
- Base failures with owners, sent to builds: `direct/test_verify_admission_signals.py` (builds-queue `730e73dc1`, build-followups-test-speed `f085ddb08a`), `herdr/test_worker_panes.py` (staff-copies `7676e0473`, quota-refusal `b711e365a`), `review_links/test_change_page.py` (sdlc-fix-rounds `8786bfbef3`).
- The nosignals phase removes the unused signal recorder from `build_folders.py`. Callers keep `cancellation.defer_cleanup_signals()`, which uses a signal mask. The earlier deletion order was recorded at checkpoint `4f09f6f20`.

### Phase 233 — The lifecycle tests reuse one running-state repository  · status: done
**Depends on:** Phase 232

#### As-built

- `LifecycleFixture.setUpClass` (`production_lifecycle_test_support.py`) saves a second snapshot, `running_snapshot`, after `build_running_repository()`. That method holds the Git part of the old `running()`: branch switch, running document add and commit, two pushes, two worktree adds.
- `running()` replaces `origin.git`, `checkout`, `alpha` and `beta` with copies from that snapshot. The fixed paths keep the Git worktree links valid. Then it writes the per-test staff rows, panes, transcripts, unit config, exclude entry and log.
- The test module did not change: 70 tests, all assertions and `run_lifecycle_process` stay. `running()` Git commands went from 448 to 56 in each module run.
- aws paired trial, 3 rounds on c7a.8xlarge: CPU median 32.730 s to 30.856 s (saving 1.876 s); peak 155.2 to 159.2 MiB. natedev module_cost CPU 34.848 to 26.544 s. Checkpoint `1b63e07bf`.

### Phase 234 — The unit config tests copy one seed repository  · status: done
**Depends on:** Phase 233

#### As-built

- `UnitConfigFixture.setUpClass` (`unit_config_test_support.py`) builds one seed repository under a private home: `git init` on `main` and one empty commit. `setUp` copies it into each test's new root. Each test keeps its own home, environment, staff file and staff rows.
- The three fixture classes inherit the seed. `test_unit_config.py` (45 tests) and `lib/test_git_exclude.py` (5 tests) did not change.
- aws paired trial, 3 rounds on m7a.8xlarge: `test_unit_config.py` CPU 3.099 to 2.947 s; `test_git_exclude.py` 0.295 to 0.285 s; peak unchanged. natedev module_cost 3.915 to 1.744 s for both. Taplo (158 starts, 1.16 natedev CPU s) is now the top command in `test_unit_config.py`. Checkpoint `63acaa3e0`.

### Phase 235 — The copies tests copy one source seed  · status: done
**Depends on:** Phase 234

#### As-built

- `StandingTests.setUpClass` (`copies/test_copies.py`) stores the published and unpushed source states once. `setUp` copies them with `ImmutableGitSeed.copy_to`, which rewrites the checkout origin URL. `ImmutableGitSeed.create` falls from 122 calls to 3. Each test gets its own Git config file with no path into the seed.
- `ImmutableGitSeed.copy_to` (`production/cli_fixture.py`) raises `ValueError` when the config does not hold the seed origin text, so an escaped path never leaves a copy that points at the seed. Its 11 caller modules (470 tests) pass. All 120 test bodies and 602 assertion expressions did not change.
- aws paired trial, 3 rounds on m7a.8xlarge: CPU 30.596 to 26.526 s; peak 119.8 to 119.2 MiB. Checkpoint `3ff00e6ad`.

### Phase 236 — The shutdown CLI tests copy retired and resume snapshots  · status: done
**Depends on:** Phase 234

#### As-built

- `RetireUnitTests` and `ResumeUnitTests` (`agents/test_shutdown_cli.py`) build the retired and resume repository states once per class at fixed roots. Each test copies its snapshot back. Nested retirement fixtures keep separate roots.
- `restore_repository` registers the removal of the destination before the copy, so a failed copy leaves no partial folder (closure of review finding F001). All 136 test bodies and 943 assertion sites did not change.
- aws paired trial, 3 rounds on m7a.8xlarge: CPU 37.478 to 34.466 s; peak 226.1 to 225.4 MiB. FolderRename pending move (16.6 natedev CPU s) and UnitRename identity (9.9 s) are the next costs. Checkpoint `f65598a5a`.

### Phase 237 — The build record tests copy one seed repository  · status: done
**Depends on:** Phase 234

#### As-built

- `RecordTests.setUpClass` (`buildlog/test_record.py`) builds one seed repository under a private home: `git init` on `main` and one empty commit. `setUp` copies it into each test's `self.repo`. Admission state, build records, tools, environment and patches stay private per test.
- Callers in other modules that build the fixture without class setup register the seed cleanup before the seed build, so a failed build leaves no seed. All 84 test bodies and assertions did not change.
- aws paired trial, 3 rounds on m7a.8xlarge: CPU 11.874 to 11.493 s; peak 136.6 to 135.5 MiB. Admission (`admission_client.py`, 2.9 natedev CPU s) and `module_run.py` stay the top costs. Checkpoint `4f9a19c62`.

### Phase 238 — The models publication tests copy one publication fixture  · status: done
**Depends on:** Phase 234

#### As-built

- `RegistryPublishingTests.setUpClass` (`agents/test_models_conf_publish.py`) builds the checkout, bare remote, competitor clone, registry and the dirty, staged and unstaged states once. Each test copies the whole seed back to the same fixed class root, so both absolute origin URLs stay valid, and refreshes both copied indexes. Each test gets its own environment dictionary; `initial` is a class value.
- Real writers, locks, rejected pushes and publication checks did not change. All 51 test bodies and 214 assertions did not change.
- aws paired trial, 3 rounds on m7a.8xlarge: CPU 32.828 to 31.491 s; peak 104.2 to 104.4 MiB. Git (17.3 natedev CPU s) and `models_registry.py` (6.8 s) stay the top commands. Checkpoint `0a5f1f853`.

### Phase 239 — The unit config fixtures write formatted configs without Taplo  · status: done
**Depends on:** Phase 234

#### As-built

- `production_lifecycle_test_support.py` writes the alpha and beta unit configs once before `running_snapshot`; `running()` copies them with the repository. Lifecycle fixture Taplo starts fell from 112 to 2. All 70 lifecycle test bodies did not change.
- The repair (sdlc review) removed the `ParkedConfigBaseline` cache from `unit_config_test_support.py`: it copied the side effects of park by hand, so a change to park would leave the fixture wrong without an error. `park_config` runs real park again.
- aws paired trial of the lifecycle part alone, 3 rounds: `test_production_lifecycle` CPU 29.450 to 28.069 s, peak 160.9 to 156.9 MiB; `test_unit_config` unchanged. Checkpoint `dc08e6574` and the repair checkpoint.

### Phase 240 — The message process fixture finds descendants without a host scan  · status: done
**Depends on:** none

#### As-built

- `OwnedTestProcesses.pin_descendants` (`message/process_test_support.py`) walks the descendant task trees (`/proc/<pid>/task/<tid>/children`) under the subreaper on Linux and revisits each parent after its descendants, so a child forked during the walk is found. It no longer scans every process on the host. Owner markers, pidfd pinning, the stop, kill and reap order and the macOS branch did not change.
- All 198 test bodies and 829 assertion calls in the 7 importers did not change. natedev attribution: `pin_descendants` 47.8 to 0.05 CPU s; the old scan cost grows with the host's process count.
- aws paired trial, 3 rounds, sum of 7 modules: CPU 57.11 to 55.19 s (notifier 11.67 to 9.94; `repeat_guard` 15.55 to 15.90). Peak per module changed by -13.5 to +1.9 MiB. Checkpoint `f16184193`.

### Phase 241 — The CI points tests copy one seed repository  · status: done
**Depends on:** none

#### As-built

- `production/test_ci_points.py` builds the full fixture once per class (`build_fixture` keeps the old setup body) and copies it per test to the same fixed root. Origin, document, staff and environment paths select the restored root. Each test gets its own environment dictionary and a refreshed checkout index; cleanup registrations precede each build or copy.
- setUp ran 11 Git commands in each of 34 tests; it now copies. Tested fetches, commits, locks, races and recovery stay real. All 34 test bodies and 277 assertion expressions did not change.
- aws paired trial, 3 rounds: CPU 13.399 to 11.942 s; peak 165.2 to 152.2 MiB. Checkpoint `07a15ce4c`.

### Phase 242 — The notifier tests start fewer shells  · status: done
**Depends on:** none

#### As-built

- `run_cli` in `message/test_notifier.py` computes the shown zone in process (`invoke_cli`, `user_zone.CONF` bound per call) and passes `SHOWN_ZONE` to zsh; two zone-read cases keep the real shell (`@process_boundary`).
- aws pairs: median CPU 11.749 -> 9.014 s; peak 112.8 -> 109.2 MiB. 35 tests and 172 assertions unchanged.
- Review F001 (config binding, then relative paths) and F002 (helper failure keeps the shell start) closed in two repair rounds. Checkpoint 4afd7c4f5.

### Phase 243 — The rename tests reuse their restored fixture state  · status: done
**Depends on:** none

#### As-built

- Folded into Phase 252; no separate checkpoint. The change binds `RUN_ROOT` and `FORMER_RUN_ROOT` to each rename fixture root in `agents/test_shutdown_cli.py`.
- natedev module CPU 81.5 -> 37.8 s: the rename fixtures read 422,583 live run JSON files on the host. aws pairs 34.319 -> 34.423 CPU s, peak 224.5 -> 227.1 MiB: the aws host has no live run folders, so no gain.
- The finding is a test-isolation defect; Phase 252 owns the fix for every module.

### Phase 244 — The verify wait holder tests start fewer recorder and target helpers  · status: done
**Depends on:** none

#### As-built

- `direct/test_verify_wait_holder.py`: the recorder and admission-client observers run the real code in the child interpreter that already started (runpy), not in a second exec; `RecordedHoldWaitFixture` shares the class target seed with the hold and memory-route classes.
- aws pairs: 71.700 -> 71.039 CPU s (paired median saving 0.664 s); peak 274.4 -> 272.3 MiB. natedev showed 82.4 -> 67.3 s, mostly host state.
- 27 tests and 133 assertions unchanged; two blind reviews approve with no findings.

### Phase 245 — The crate run tests copy class seed repositories  · status: done
**Depends on:** none

#### As-built

- Profile only; no source change. `setUpClass` already builds the initial, frozen and single-file frozen seeds; each test restores one seed at the fixed root. Class setup 0.28 CPU s and all 96 `setUp` calls 0.85 s: 2% of the suite.
- Module 56.2 natedev CPU s: Git 24,125 starts (26.3 s) run inside tested crate run behavior; `module_run.py` 17.6 s. A test-only change has no budget left.
- Found: `setUp` registers its cleanup after `copytree`, the Phase 236 F001 defect class. Architecture proposal to sdlc: the crate run code starts about 250 Git commands per test.

### Phase 246 — The fast track tests copy class seed repositories  · status: done
**Depends on:** none

#### As-built

- Profile only; no source change. `MergeCheckpointFixture.setUpClass` already builds the repositories once and saves a class snapshot; per-test setup starts no Git command (`FastTrackTests.setUp` 2.6 CPU s over 50 tests).
- Module 49.1 natedev CPU s: Git 7,446 starts (17.5 s) and `fast_track.py` 22 starts (11.9 s) run inside tested `fast_track.py` behavior (restores, patches, retries, publication, recovery). A test-only change has no budget left.
- Architecture proposal to sdlc: profile `fast_track.py` itself (0.54 CPU s and about 340 Git starts per run).

### Phase 247 — The offload cleanup tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- No source change lands. The candidate built one bytecode cache per class for the `python3 -c` children of `mac_test/test_offload_cleanup.py`.
- aws pairs: 26.793 -> 27.657 CPU s (paired median saving -0.866 s); peak 98.3 -> 98.8 MiB. No gain, so the change is dropped; the diff is in the phase folder as `rejected_change.diff`.
- natedev shows 46.5 CPU s and 96 `python3 -c` starts at 0.40 CPU s each; aws shows 26.8 s for the module. The extra cost is natedev Python start-up, not the test.

### Phase 248 — The verify SSH routing tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- Profile only; no source change. The fixture already copies a class seed at fixed paths; class setup 0.09 CPU s and all per-test setup 0.29 s: 0.56% of the suite.
- Module 50.3 natedev CPU s, 4,355 processes: real `verify.sh` routing runs. `build_targets.py` 49 starts 7.8 s, `python3 -c` 40 starts 3.0 s, `verify_helper.py` 17 starts 2.6 s, `build_folders.py` 46 starts 2.5 s, `detached_runs.py` 17 starts 2.0 s.
- Top test `pinned_target_refusal_keeps_the_reason_and_never_runs_locally` 10.1 s runs four real refusals, about 2.5 CPU s each. Architecture proposal to sdlc: a verify refusal costs about 2.5 CPU s in helper starts.

### Phase 249 — The bulk run tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- `style/test_bulk_run.py`: `BulkRunFixture` builds the Cargo project, tools and style staff once per class and copies the seed to the same absolute root for each test; an existing root falls back to the full setup.
- aws pairs: 49.820 -> 36.245 CPU s (paired median saving 13.592 s); peak 272.6 -> 265.5 MiB. Base round 1 timed out; the changed variant passed all rounds.
- 108 tests and 617 assertions unchanged; director review (no-worker mode) approves with no findings. Checkpoint 0a13c9aa4.

### Phase 250 — The verify Mac-only tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- `direct/verify_mac_offload_test_support.py`: the private test environment removes every inherited `UNIT_*` variable before it sets its private values. Before, a test under a unit supervisor kept `UNIT_DETACHED_RECORD` and wrote record exits to the outer supervisor's real record.
- Correctness fix; `test_verify_mac_only.py` unchanged, no CPU gain. aws regression: 20 of 69 consumer modules pass with the same CPU; the cloud refused boxes for the rest, so the land runs the full gate. Two blind reviews approve. Checkpoint 9f570a5db.

### Phase 251 — The crate run setup removes a partial seed copy  · status: done
**Depends on:** none

#### As-built

- `setUp` in `style/test_crate_run.py` registers `shutil.rmtree(self.root, ignore_errors=True)` before `copytree`; a failed copy leaves no partial root.
- Correctness fix with no aws trial. Probes inject a failure before and after root creation; each gives one setup error, and the next test passes.
- 96 tests and 589 assertions unchanged; two blind reviews approve with no findings. Checkpoint 536f8eb74.

### Phase 252 — Tests never reach the real unit run roots  · status: done
**Depends on:** none

#### As-built

- `scripts/lib/unit_runs_test_support.py`: `bind_private_run_roots(case, root)` patches `RUN_ROOT`, `FORMER_RUN_ROOT` and `ASTRA_RUN_ROOT` to folders under `root` only while each equals its `/tmp/claude` default; cleanup registers before each start.
- The rename fixtures (`test_shutdown_cli`, `rename_unit_test_support`, `rename_test_support`, `test_rename_unit_processes`) and `AddUnitTestCase` (`add_unit_test_support`) bind through the helper.
- `scripts/test_times/module_run.py` gives each gate module a private `SCRATCH_ROOT` and `ASTRA_REVIEW_DIR`, removed at the end and before a signal exit.
- Probe: zero real-root reads in 5 modules over 3 rounds. natedev CPU `test_shutdown_cli` 37.9 -> 30.1 s; correctness fix (the aws host has no live run folders). Every test stays; one assertion in `test_both_roots_are_read_the_new_name_first` now reads `run_roots()` from a fresh interpreter's stdout, with the same expected tuple. Director reviews approve. Checkpoint 87396194c.
- Observation: a `test_shutdown_cli` child reads host `/proc/<pid>/cwd` and `fd` links (a host process scan, not a run-root read).

### Phase 253 — The shutdown CLI tests copy class-built Git repositories  · status: todo
**Depends on:** Phase 252

#### Work Order

**Goal:** `agents/test_shutdown_cli.py` uses less CPU in aws pairs, with the same tests and assertions.

**Decision:** sdlc go 2026-11-13 15:25, option (a) after Phase 252. After Phase 243 the module costs 37.8 natedev CPU s for 136 tests: Git 7,380 starts (8.3 s), git-upload-pack and git-receive-pack 976 starts (2.8 s), taplo 231 starts (1.1 s). Top tests: RetireUnitTests unowned_or_live_sessions 3.7 s, retirement_without_saved_work 3.3 s, remote_retirement_retries_failed_steps 3.2 s; UnitRename preserve identity 1.9 s; WorkerRename owner_rename 1.8 s.

**Spec:**
1. Profile first: `python3 ~/.claude/scripts/test_times/module_cost.py --tree $PWD agents/test_shutdown_cli.py --tests 10 --commands 10`, under `systemd-run --user --scope -q -p MemoryMax=2G --unit=<a new name>`. Name the top costs by test, fixture and command.
2. Build each Git repository, bare remote and checkout that `ShutdownRepositoryFixture` (`test_shutdown_cli.py:214`), `UnitRenameFixture`, `FolderRenameFixture` and `WorkerRenameTests` make in `setUp` once per class, and copy it per test, as Phases 235-238 did. Absolute origin or worktree paths need a fixed per-class root or a rewrite after the copy. A copy must hold no path into the seed. Keep tested fetches, pushes, commits, retries and recovery real; copy only the state a test reads before its tested step.
3. If the profile names a larger cost, report it to the director before you change the plan.
4. Keep every test and assertion. Map each changed fixture step to the assertions that read its result. Register each cleanup before the step that can leave a partial folder.
5. Run the module three times and basedpyright on each changed file. Give the before and after `module_cost.py` CPU.
6. The director runs the aws pairs.

**Files:**
- `scripts/agents/test_shutdown_cli.py`

**Workers:** 1 writer; one test module.
- impl: all files.

**Constraints from prior phases:**
- Phase 232: no signal handlers anywhere.
- Phase 252: every fixture binds private run roots through `bind_private_run_roots`; keep it. Phases 235-238 and 251: class seed copies; register cleanup before a copy.
- sdlc terms: test files only; every test and assertion stays; land only on a measured aws gain; report paired peak memory.

**Acceptance gate:**
- The same test count and assertions; the module passes three times.
- `module_cost.py` CPU before and after, with the top costs named.
- aws pairs (3 rounds) show a gain; peak memory reported.

### Phase 254 — The roster tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- `message/test_roster.py`: `RosterTests` runs `fake_herdr.py` commands through `invoke_cli` with the child environment `herdr.run_program` builds; three tests that check failures, unreadable sessions and the process identity fallback keep the real process (`@process_boundary`).
- `RosterTests` and `CodexHolderLabelsTests` bind private run roots (Phase 252 helper).
- aws pairs: 38.211 -> 23.541 CPU s (paired median saving 14.672 s); peak 114.8 -> 116.2 MiB. 126 tests and their assertions unchanged; director reviews approve. Checkpoint f69b7ecdf.

### Phase 255 — The send tests do less repeated work  · status: done
**Depends on:** none

#### As-built

- `message/repeat_guard_test_support.py`: `run_guard_in_process()` patches `repeat_guard.isolated` with `guard_worker_in_process` for the module; the real worker decode and storage run in process, and a fault warns once and admits delivery. Child interpreters keep the process boundary.
- `message/test_send.py`: `setUpModule` calls it; `repeat_guard.py` starts 262 -> 5.
- aws pairs: 31.409 -> 13.550 CPU s (paired median saving 17.865 s); peak 180.2 -> 180.4 MiB. 317 tests and their assertions unchanged; director reviews approve. Checkpoint 8fc1fdc55.

### Phase 256 — The stall watch tests do less repeated work  · status: done
**Depends on:** none

#### As-built

Checkpoint d7113b552. Changed `scripts/production/cli_fixture.py`, `fake_unit_host.py` and `test_stall_watch.py`; no test is removed or folded.

- `invoke_cli` swaps the environment in place through `_exact_environment`. It changes only differing keys and restores the caller's environment when the swap fails.
- `fake_unit_host` writes the children file once for each host write, not once for each process.
- The ps stub uses shell builtins. The send.py stub writes `repr(record)`; `sent()` reads it with `ast.literal_eval`.
- Local module CPU: 35.3 s before, 25.1 s after. AWS pair (c7a.8xlarge, 3 rounds): median 29.06 → 23.47 CPU s. `cli_fixture.py` is shared, so the land runs the full gate.

### Phase 257 — The verify result environment tests do less repeated work  · status: done
**Depends on:** Phase 250

#### As-built

- Profile only; no source change. Module 36.750 natedev CPU s, 4,281 processes, 14 real `verify.sh` runs; class setup 0.12 CPU s.
- Each run starts about 16 Python helpers: `build_targets.py` 30 starts 5.2 s, `verify_helper.py` 16 starts 2.5 s, `admission_client.py` 18 starts 2.4 s, `build_folders.py` 39 starts 2.1 s, `tree_watch.py` 49 starts 2.1 s. Imports are 15-20 ms of each start.
- Every run is read by an assertion, so the test-only floor is the current cost. Architecture proposal to sdlc: one helper process per `verify.sh` run; the 69 verify fixture modules are 868 of 4,763 CPU s in a full gate (18%).

### Phase 258 — The lint sweep tests use less CPU  · status: done
**Depends on:** Phase 257
**Owner:** report unit; builds gave the go 2026-11-13 (no open change to the file).

#### As-built

Checkpoint 6d2acbfb9. Only `scripts/lint/test_sweep.py` changed; no test is removed or folded.

- `write()` allocates fixture file blocks with `posix_fallocate` on Linux, not random bytes. The sweep reads only `st_size` and `st_blocks`. Other platforms keep the random-byte write. The crossing recommendation test went from 12.7 to 0.3 local CPU s.
- `skip_host_ci_targets` points `sweep_ci_targets` at a missing folder. `SweepCase.setUp` calls it, and the claim subtest calls it again after `local_remote_transport`. On natedev, floor tests had walked the real CI folders (about 730,000 entries).
- Local module CPU: 40.1 s before, 13.2–13.9 s after. AWS pair (c7a.8xlarge, 3 rounds): median 15.88 → 10.95 CPU s.

### Phase 259 — The production lifecycle tests start fewer processes  · status: done
**Depends on:** none
**Owner:** builds gave the go 2026-11-13.

#### As-built

Checkpoint 215299cb2. Changed `production_lifecycle_test_support.py` and added `session_records_test_support.py`; no test is removed or folded.

- One POSIX shell stub replaces the Python stub for the executable fixture commands, with the same `calls` lines, exit codes and board output.
- `showrunners.py` keeps a Python stub, because only an interpreter runs it; a wrong call still records its name.
- `session_records_test_support.socket_path` answers the in-process `socket_for` and serves as the `SHOWRUNNERS_SESSIONS` script for process runs.
- AWS pair (c7a.8xlarge, 3 rounds): median 29.54 → 24.55 CPU s. The rest is production `git` and `phase_table.py` starts.

### Phase 260 — The repeat guard notice fixture starts lighter supervisors  · status: done
**Depends on:** none
**Owner:** builds gave the go 2026-11-13.

#### As-built

Checkpoint 298f77624. Changed `scripts/message/test_repeat_guard.py` (`NOTICE_FIXTURE`); no test is removed or folded.

- The supervise role runs only `repeat_guard.notice_job`, imports only `repeat_guard` and exits. The drain and attempt roles keep their imports and patches.
- AWS pair (c7a.8xlarge, 3 rounds): median 14.54 → 12.03 CPU s. Most of the rest is the drain and attempt processes, which import `send` and `staff`.

### Phase 261 — The notifier tests start lighter launcher stubs  · status: done
**Depends on:** none
**Owner:** builds gave the go 2026-11-13.

#### As-built

Checkpoint 2cfdd87f1. Changed `scripts/message/test_notifier.py` (launcher stubs); no test is removed or folded.

- The fake `systemd-run` is one `/bin/sh` stub: `set -m` starts the command in its own process group, and the stub writes `run-exit-<pid>` and the launch pid marker. The Mac has no `setsid`; `/bin/sh set -m` works on both machines. The drain test's stub writes one argument per line.
- The fake `launchctl` is one `zsh -f` stub with the same submit, kickstart, loop and remove behavior. Kickstart starts the loop through `/bin/sh set -m`, because zsh cannot start a job group without a terminal.
- AWS pair (c7a.8xlarge, 3 rounds): median 7.22 → 6.59 CPU s. Most of the rest is the production helpers `sessions.py member-socket` and `update_registration.py delivery`; their import cost went to sdlc as a proposal.

### Phase 262 — The unit move tests copy a class-built Git seed and read snapshots faster  · status: done
**Depends on:** none
**Owner:** builds gave the go 2026-11-13.

#### As-built

- `FolderRenameFixture.setUpClass` builds the Git seed once per class with `build_folder_repositories`. Each `setUp` calls `copy_folder_repositories`, which copies the checkout, the bare origin and the unit worktree with symlinks kept.
- The copy rewrites the seed path in three files: the checkout config (`root` as given), the worktree `gitdir` and the worktree `.git` file (`root.resolve()`). It raises AssertionError when a file does not name the seed.
- `final_files` and `file_versions` share one `os.scandir` walker, `_files`, with the old filters. Symlinked folders are not followed; a symlink to a file is read through.
- AWS pair (c7a.8xlarge, 3 rounds): `production/test_unit_move.py` 17.30 -> 15.29 CPU s; `agents/test_shutdown_cli.py` 34.51 -> 34.01 CPU s; `production/test_rename_unit_style.py` no change.
- Commit 10c48884a. The land runs all three modules.

### Phase 263 — The statusline role tests start no counts program  · status: done
**Depends on:** none
**Owner:** builds set the order 2026-11-13.

#### As-built

- `RoleTests.command_lines` calls `seed_empty_counts` before each render. It writes a fresh empty counts cache (due 9999999999) for each staff row; a unit cache names `source=unit:<id>`.
- The shell reads the timer and the fresh cache and starts no `counts_row.py`. RoleTests checks the assignment line; CountsRowTests checks the counts row.
- The seed reads staff with `assignment.staff_record` and follows the `STAFF_FILE` and `SHOWRUNNER_STATE_DIR` marks. A damaged staff file seeds no cache.
- AWS pair (c7a.8xlarge, 3 rounds): 51.77 -> 44.62 CPU s.
- Commit fb2511020.

### Phase 264 — copies.py starts fewer git processes  · status: done
**Depends on:** none
**Owner:** sdlc gave the go through builds 2026-11-13 (production cut 1 of 4).

#### As-built

- `origin_url` runs one `git remote get-url origin`. Exit 2 (`NO_SUCH_REMOTE`) returns None; other failures raise.
- `git` raises `GitExit(CopyError)` with `returncode`; each `except CopyError` caller keeps its behavior.
- `refresh_remotes` deletes the stale `refs/remotes/<remote>/HEAD` refs in one `update-ref --no-deref --stdin` call before the fetch. It still reads two ref lists, one for each repository.
- AWS pair (c7a.8xlarge, 3 rounds): `copies/test_copies.py` 26.56 -> 24.83 CPU s; `style/test_crate_run.py` 55.97 -> 55.26; `production/test_fast_track.py` 57.56 -> 56.93.
- Commit b1c950141. Production change with the sdlc go; the land runs the full gate.

### Phase 265 — copies.py reads the main checkout with one git call  · status: done
**Depends on:** Phase 264
**Owner:** sdlc asked for this cut 2026-11-13, after phase 264 ("measure them before the lazy-import cuts").

#### As-built

- `main_checkout` adds `--show-cdup` to its first `rev-parse` call. In a work tree it returns `(source / cdup).resolve()` and runs no `--show-toplevel` call.
- With no cdup line (inside `.git` or a metadata folder), the `--show-toplevel` call stays and raises as before.
- Old and new agree on 8 layouts: top, subfolder, symlink, linked worktree, bare, separate metadata, metadata folder, `.git`.
- AWS pair (c7a.8xlarge, 3 rounds): `copies/test_copies.py` 24.75 -> 24.32 CPU s; `style/test_crate_run.py` 55.16 -> 54.26; `production/test_fast_track.py` 56.82 -> 56.75.
- Commit 5469f0791. Production change with the sdlc go; the land runs the full gate.

### Phase 266 — The offload cleanup tests run the real lint sweep only where they test the trim  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `MacTargetCleanupShellTests.setUp` writes a `py` stub that exits 0, so the shell-text tests start no lint sweep.
- `real_sweep()` writes the `exec python3` stub. The budget trim subtests and the trim success subtest call it.
- The trim failure subtest keeps its `exit 9` stub.
- AWS pair (c7a.8xlarge, 3 rounds): `mac_test/test_offload_cleanup.py` 26.76 -> 7.77 CPU s.
- Commit 6f6840546. Test-only change.

### Phase 267 — A progress state read runs git for the branch only when HEAD changes  · status: done
**Depends on:** none
**Owner:** natest (production change in `scripts/direct/plan_history.py`; sdlc gives the go).

#### As-built

- `plan_history._worktree_branch` keeps each worktree's branch name with its HEAD file text in the process. `staff_directory` calls it.
- A changed HEAD text runs git again. No readable HEAD, the reftable stub or a failed git run keeps nothing.
- The output stays the branch name or `detached@<short commit>`.
- The branch test in `test_progress_history` also switches the branch with `git symbolic-ref`.
- AWS pair (c7a, 3 rounds): `direct/test_assign_launcher.py` 33.44 -> 31.43 CPU s; four other progress modules 0.02 to 0.36 CPU s less.
- Commit 776786ce5. Production change; sdlc gave the go.

### Phase 268 — A staff read parses the staff record only when its text changes  · status: done
**Depends on:** none
**Owner:** natest (production change in `scripts/production/staff.py`; sdlc gives the go).

#### As-built

- `staff._load` keeps the last clean parse in the process. A same path and record text returns a new `StaffSnapshot` from it, so backends are found again.
- A parse that prints an anomaly (unknown kind, invalid `role` or `home`) is not kept. Each parse print has a comment that names `_clean_parse`.
- `_local_text` and `_record_fields` split `_local_fields`. The bad JSON error keeps its text.
- AWS pair (c7a.4xlarge, 3 rounds): `message/test_roster.py` 25.00 -> 19.73 CPU s; `direct/test_assign_launcher.py` 33.49 -> 32.79.
- Commit b93c54f12. Production change; sdlc gave the go.

### Phase 269 — The wait commands skip staff work they never use  · status: done
**Depends on:** none
**Owner:** natest (production change in `scripts/direct/progress_history.py` and `scripts/direct/plan_history.py`; sdlc gives the go).

#### As-built

- `finish-wait` and `wait-holder` read the state with `resolve_staff=False`; they copy a recorded wait event.
- `start-wait` reads it with the new `pass_agents=False`: `staff_directory` leaves each pass as recorded and finds no worker backend.
- The events each command writes stay the same.
- AWS pair (c7a.4xlarge, 3 rounds): `direct/test_verify_wait_holder.py` 63.94 -> 57.83 CPU s.
- Commit 0a9c37dd6. Production change; sdlc gave the go.

### Phase 270 — The test times report ranks the AWS gate hosts  · status: done
**Depends on:** none
**Owner:** natest (production change in `scripts/test_times/show.py`, `config/test_times.conf` and `commands/test_times.md`; sdlc gives the go).

#### As-built

- `show.py top --host aws` selects each host that starts with `AWS_HOST_PREFIX` (`ip-`) and counts runs from the new key `TOP_AWS_CHECKOUT`.
- Any other host value keeps one host and `TOP_CHECKOUT`. The trend view uses the same prefix constant.
- `commands/test_times.md` names the new value.
- Commit 5f1f770a6. Production change; sdlc gave the go.

### Phase 271 — The Mac-only verify tests run fewer full verify.sh calls  · status: done
**Depends on:** none
**Owner:** natest (test-only change in `scripts/direct/test_verify_mac_only.py`).

#### As-built

- `test_runner_refusals_never_fall_back_or_retry` checks all 12 reason texts through the real `mac_only_refuse` in one shell. Five full `verify.sh` calls cover each runner mode and each `placement.retry_decision` class.
- The fetch test keeps a written word and the absent word. The two environment tests forward all their names in one call each.
- AWS pair (c7a.4xlarge, 3 rounds, same box): `direct/test_verify_mac_only.py` 59.28 -> 38.39 CPU s.
- Commit f0a59896a. Test-only change.

### Phase 272 — Fixture processes read a step row without the step state test imports  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `scripts/direct/step_row_test_support.py` holds `read_step_row` and imports only `step_record` and `step_selection`.
- `test_verify_step_state` and the nine fixture imports read it from there.
- AWS pair (c7a.4xlarge, 3 rounds): sum of 7 verify modules 182.56 -> 171.38 CPU s.
- Commit a9fed9fdd. Test-only change.

### Phase 273 — The step-routes targets fixture runs inside verify_helper  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- The step-routes `targets.py` fixture has a top-level `main`, so verify_helper runs it inside the helper process.
- It loads the real `build_targets.py` once for each helper and calls its `main`. Each answer and route event stays the same.
- The four tests that edit the fixture text use the indented layout.
- AWS pair (c7a.4xlarge, 3 rounds): sum of 9 verify modules 175.06 -> 116.08 CPU s; `test_verify_lint_local_writes` 59.44 -> 31.14.
- Commit a8e5d997f. Test-only change.

### Phase 274 — The status line reads staff.json with one jq start  · status: done
**Depends on:** none
**Owner:** natest (production change; needs the sdlc go).

#### As-built

- One jq call in `statusline.sh` reads staff.json. It prints `unit <id> <session>` for the payload session's unit row, or else the showrunner ids.
- The payload goes in with `--arg` and `fromjson` in a `try`. A bad payload matches no unit row; `/dev/null` staff gives no owners.
- AWS pair (c7a.4xlarge, 3 rounds): `test_statusline` 45.11 -> 44.66 CPU s.
- Commit 9d9e95bab. Production change; sdlc go 2026-11-14.

### Phase 275 — The ssh-targets wrapper fixtures run inside verify_helper  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `verify_ssh_targets_test_support.BUILD_TARGETS_STATUS` loads the real `build_targets.py` once for each process and returns its `main` status. It replaces `RUN_BUILD_TARGETS`.
- `reserve-refusal.py` and `reserve-response-loss.py` have a top-level `main`, so verify_helper runs them inside its process. Each answer and observation stays the same.
- `interrupted-reservation.py` uses the same loader and stays a separate process.
- AWS pair (c7a.4xlarge, 3 rounds): `test_verify_ssh_targets_routing` 45.76 -> 36.50 CPU s.
- Commit 785de7dbe. Test-only change.

### Phase 276 — The Mac offload targets and record wrappers run inside verify_helper  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `TARGETS_WRAPPER` and `RECORD_WRAPPER` in `verify_mac_offload_test_support.py` have a top-level `main`, so verify_helper runs them inside its process.
- `real_targets()` and `real_record()` load the real `build_targets.py` and `record.py` once for each process and return the `main` status. They replace the runpy calls.
- `verify_hold_wait_test_support` puts its observation code before `return real_record()`.
- `test_verify_mac_fixture` replaces `real_targets` in the wrapper globals in place of the `runpy.run_path` stub.
- AWS pair (c7a.4xlarge, 3 rounds): 7 modules 166.71 -> 159.43 CPU s; `test_verify_mac_only` 37.85 -> 34.79.
- Commit 1e8b2f6fd. Test-only change.

### Phase 277 — The stopped-worker startup stub imports staff only where a child stops a worker  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `stopped_worker_module` in `staff_test_support.py` writes a `sitecustomize.py` with a `sys.meta_path` finder. When a child imports `scripts.agents.stop_resume`, the finder loads the real module and replaces `stop`. The stub `stop` imports `staff` when it runs.
- In `test_assign_claude_follow`, the delivery retry test runs its three launches in process. The catalog retry part is the `@process_boundary` test `test_failed_catalog_switch_retries_on_the_first_model`.
- AWS pair (3 rounds, median CPU s): `test_assign_claude_follow` 30.98 -> 20.51; `test_assign_claude_workers` 10.76 -> 8.33; `test_claude_worker` 9.08 -> 6.93.
- Commit dd647b551. Test-only change.

### Phase 278 — Python starts reuse the compiled dataclass method code  · status: done
**Depends on:** none
**Owner:** natest (production change; sdlc go 2026-11-14 with six conditions).

#### As-built

- `sitecustomize.start_process` inserts a `DataclassCodeFinder`. When a process imports `dataclasses`, the finder sets its global `exec` to `dataclass_exec`.
- `dataclass_code(source, folder)` reads the marshal code of each generated source from `/var/tmp/dataclass-code-<uid>/<cache tag>`, keyed by the sha1 of the compile flags, the optimize level and the source. A miss, or a truncated or corrupt entry, compiles with `<string>`, flags 0 and `dont_inherit=True`, and replaces the file.
- A root that is not a 0700 folder of the user turns the cache off with no error.
- A read refreshes an entry once a day. `tmp_sweep.prune_dataclass_code` removes the entries that no process read in lint.conf `dataclass_code_days` days, and each emptied cache tag folder. Only the live `/tmp` roots add the cache root.
- `lib/test_dataclass_code.py` fails when the startup hook does not give `dataclasses` the cached exec on the current Python.
- AWS pair (3 rounds, median CPU s): 8 modules 290.41 -> 255.76; `test_statusline` 45.05 -> 34.42; `test_offload` 46.90 -> 40.08.
- Live CLI start CPU on natedev: `direct.assign` 335 -> 199 ms; `admission_protocol` 144 -> 85 ms; `progress_history` 118 -> 83 ms.
- Commit 3f52df2c3. Production change (sdlc go 2026-11-14).

### Phase 279 — One cheap perl start for each shell file lock  · status: done
**Depends on:** none
**Owner:** natest (production change; sdlc go 2026-11-15).

#### As-built

- `scripts/direct/file_lock.sh` finds perl once, when a script sources it, and keeps it in `FILE_LOCK_PERL`. The lookup is `command -v perl`, then `/run/current-system/sw/bin/perl`, then `/usr/bin/perl`.
- The perl text uses 2 (LOCK_EX) and 4 (LOCK_NB) and loads no Fcntl. It saves the errno and loads Errno only after a refusal: exit 0 lock, 75 busy, 2 error.
- Each lock costs 0.9 ms CPU, not 5.8 ms. One perl path stays for Linux and the Mac.
- AWS pair (3 rounds, median CPU s): 9 modules 228.02 -> 213.42; `test_verify_mac_only` 31.38 -> 27.88; `test_verify_ssh_targets_routing` 28.63 -> 25.83.
- Commit 55ba55287. Production change (sdlc go 2026-11-15).

### Phase 280 — The group signal source scan parses only files that name kill  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `unguarded_group_signals` in `scripts/lib/test_process_group.py` skips a file whose text, with line continuations joined, has no "kill". Each finding needs that word.
- One `ast.walk` for each file; the `Name` nodes match the `killpg` import names after the walk. The shell and `killpg` checks run only on a string constant or shell line that has "kill".
- AWS pair (3 rounds, median CPU s): `lib/test_process_group_sources` 16.41 -> 5.21.
- Commit f7d26d4c5. Test-only change.

### Phase 281 — Six repository scans parse only files that name their finding words  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- Six repository scans skip a file whose text lacks the words that every finding needs (the phase 280 pattern): `message/test_session_send_sources`, `notify/test_push_texts_sources`, `accounts/test_launch_accounts_sources` (`EXCEPTIONS` files always scanned), `astra/test_design_roles_sources`, `unguarded_launches` in `lib/test_claude_launch_scan.py` (Python files only), and `forbidden_launches` in `direct/test_one_launch_path.py`.
- `lib/test_py_floor_sources` keeps its full parse: it must parse each file at the floor version.
- AWS pair (3 rounds, median CPU s): 46.0 -> 15.5 in total; `session_send_sources` 7.23 -> 0.33, `launch_accounts_sources` 9.86 -> 3.23, `push_texts_sources` 8.64 -> 2.77.
- Commit bddca5e1e. Test-only change.

### Phase 282 — A full gate time limit counts only runs that ran test modules  · status: done
**Depends on:** none
**Owner:** natest (production change; nightly red e986a7389d0cf7a911935fe5).

#### As-built

- `history_time_limit` in `scripts/test_times/gate_record.py` counts a full run only when `modules_run > 0`. A run of the type check alone does not set the limit.
- Cause of nightly red e986a7389d0cf7a911935fe5: five passing admin-console `--full` runs of the type check alone (104-135 s) gave a 175.09 s limit. The 11-15 nightly stopped with 747 of 788 modules not started.
- Until a natedev full run with tests passes, a natedev full run has no time limit.
- The queue_place tests wait on their own fixture queue, not the live queue.
- Commit a92140f44. Production change (needs the sdlc go).

### Phase 283 — The queue_place fixture waits no start spacing or stop grace  · status: done
**Depends on:** none
**Owner:** natest (test-only change; builds asked 11-15).

#### As-built

- `QueuePlaceFixture` in `scripts/build_queue/test_queue_place.py` opens `AdmissionFixture` with `skip_idle_spacing=True`. Its config sets `program_stop_seconds=0.2` and `program_sample_seconds=0.1`; a test that rewrites the config keeps its own values.
- Cause: the fixture queue waited 5 s of start spacing between starts, and `cleanup_program_starts` waited a 5 s stop grace on a TERM-resistant program.
- AWS pair (3 rounds): CPU 15.65 -> 15.21 s, wall 127.7 -> 24.8 s; all pass, same tests.
- Commit ce8c5dc7c. Test-only change.

### Phase 284 — The branch page reads the history of main in one git call  · status: done
**Depends on:** none
**Owner:** natest (production change; sdlc go 11-15).

#### As-built

- `main_history` in `scripts/review_links/branch_page.py` reads `git log --format=%H %cI %P main` once. `list_branches` takes the merged check, the commit date, the merge commit and the merge date from it.
- The walk starts at the oldest mainline commit, so each commit gets the oldest mainline commit that holds it. `is_ancestor` and `mainline_merge` are gone.
- Live ~/.claude repo: 104 heads, 42 merged; old and new rows agree; 0.11 s against 0.93 s.
- AWS pair (3 rounds): `review_links/test_branch_page` 16.67 -> 9.29 CPU s, wall 16.9 -> 9.7 s; all pass, same tests.
- Commit b4b5396bb. Production change (sdlc go 11-15).

### Phase 285 — The report speed test builds the full index once  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_report_cli_work_grows_near_linearly_at_the_live_index_size` in `scripts/buildlog/test_report.py` measures the CLI on the full rows after the first `index.update`. Then it writes the quarter rows, reindexes and measures them.
- Cause: the test built the index of the full rows two times.
- AWS pair (3 rounds): 24.09 -> 19.98 CPU s, wall 29.5 -> 25.3 s; all pass, same tests.
- Commit f36c878c1. Test-only change.

### Phase 286 — A test run keeps its build log in its run folder  · status: done
**Depends on:** none
**Owner:** natest (production change; sdlc land go 11-15).

#### As-built

- `start_test_run` in `scripts/lib/testing_folders.py` sets `BUILDLOG_DIR` to `<run folder>/buildlog` when it is unset, and restores it after the run. A set value is kept.
  This phase put it in `test_run_folder`. The `--affected` gate also holds that folder, so the targeted gate read an empty module read index and lost its gate record. The code moved to `start_test_run`.
- Every direct test run of every module keeps its build log in its run folder. The gate already sets `BUILDLOG_DIR` for each module (`merge_gate.py:1129`).
- `scripts/buildlog/test_log_isolation.py` is removed: it re-ran 5 modules under a new HOME and guarded only those 5. `test_testing_folders` checks the two cases and the restore.
- `BUILDLOG_TRANSCRIPTS` is not set: it is a read root.
- AWS pair (3 rounds): the changed and guarded modules do not change; the removed module cost 16.0 CPU s.
- Commit 8e5756b00. Production change (sdlc trial go and land go 11-15).

### Phase 287 — The verify Mac argument test checks argument shapes by a direct call  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_decline_runs_same_nextest_words_locally_after_runner` in `scripts/direct/test_verify_mac_arguments.py` keeps 2 complete `verify.sh` runs: a filter run with a package, and an ignored-only run with no package and no filter. They cover `FILTER_RUN` from `--filter` and from `--run-ignored`.
- `NextestArgumentTests.test_each_argument_shape_gives_its_ignored_and_package_words` runs `parse_command_arguments` and `compose_nextest_args` for all 5 argument shapes. It checks the `--run-ignored`, `--no-tests=warn`, `--workspace` and `package(sample)` assertions. `compose_script` shares the function and metadata setup with the existing direct test.
- A `verify.sh` mutation for each moved assertion fails the new test.
- AWS pair (3 rounds): 14.19 -> 8.33 CPU s, all pass.
- Commit fef7152f0. Test-only change.

### Phase 288 — The ssh-targets routing tests drop repeated complete runs  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_pinned_target_refusal_keeps_the_reason_and_never_runs_locally` in `scripts/direct/test_verify_ssh_targets_routing.py` keeps 3 complete `verify.sh` runs: `completed-decline` (a one-word reason after the run), `runtime-version-mismatch` (a long reason with spaces) and `probe-leftovers` (a busy reason from the probe). All pinned modes go to the same `pinned_target_refuse` branch. The offload tests check the dropped disk and probe nextest-mismatch reasons.
- `test_saved_reservation_survives_a_lost_reserve_response` keeps the 0-read and 3-read cases. The 3-read case covers the recovery retry loop and its poll spacing.
- AWS pair (3 rounds): 25.67 -> 22.61 CPU s, all pass.
- Commit 78f9a3130. Test-only change.

### Phase 289 — The lint key test checks each lint script by a direct call  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_a_lint_script_edit_invalidates_a_previously_reused_pass` in `scripts/direct/test_verify_token_renew.py` keeps one complete lint run after a `verify.sh` edit. It was `test_each_lint_script_edit_invalidates_a_previously_reused_pass`.
- `LintKeyInputTests.test_the_lint_tree_key_reads_verify_invoke_and_the_lint_config` runs `tree_key` with a `verify_helper` that prints its words. It checks that the key call names `verify.sh`, `invoke.sh` and the lint config.
- A `tree_key` mutation that drops each path fails the new test.
- AWS pair (3 rounds): 19.27 -> 16.76 CPU s, all pass.
- Commit 85116f891. Test-only change.

### Phase 290 — The result environment tests drop repeated complete runs  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_mac_routes_carry_result_values_and_fixed_terminal_values` in `scripts/direct/test_verify_result_environment.py` keeps the auto route. `verify.sh` sets the forwarded values before it picks a route, and each Mac route starts the runner in `try_mac_test`. `test_changed_forwarded_value_reaches_the_mac_and_runs_again` keeps a value check on the `--mac` route.
- `test_result_values_distinguish_unset_empty_and_changed_values_in_saved_passes` checks the empty and unset values for `NO_COLOR` only.
- AWS pair (3 rounds): 17.60 -> 13.12 CPU s, all pass.
- Commit feb588554. Test-only change.

### Phase 291 — The launch settings test checks fewer interchangeable keys  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `test_launch_settings_match_shell_role_resolution_and_tier_precedence` in `scripts/lib/test_models_registry.py` checks `direct` (`impl`, `review`), `design_roles` (`designer`), `producers` (`morty`) and `producer_only`, for both families and all five tiers. Neither resolver has a branch for one key name.
- AWS pair (3 rounds): 11.20 -> 6.09 CPU s, all pass.
- Commit 3a8806fd6. Test-only change.

### Phase 292 — The agent launcher and copy import tests drop repeated launches  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `scripts/agents/test_agent_exec.sh` runs one failed-extraction case and one print-error event for each Claude task. The codex readonly dry run carries the extra arguments, and the simplify readonly dry run carries the session id.
- `test_copy_imports_stay_in_the_copy` in `scripts/lib/test_py_root.py` uses a regular decoy copy only. Eleven `sitecustomize.py` mutations found no break that only a namespace copy catches.
- AWS pairs (3 rounds): agent_exec 16.41 -> 14.46 CPU s, py_root 9.17 -> 6.73 CPU s, all pass.
- Commit cbfbce6aa. Test-only change.

### Phase 293 — The token handoff hold waits use a short pass interval  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `VerifyTokenWaitFixture.hold_environment` in `scripts/direct/verify_token_wait_test_support.py` sets `BUILD_TARGETS_POLL_S=0.5`. The fixture provider ends the hold at the next host probe, which comes with the next routing pass; the default pass is 15 seconds.
- A 0.05-second interval used more CPU (more passes while the peer held the token).
- AWS pair (3 rounds): 21.90 -> 14.47 CPU s, all pass.
- Commit 272d392b0. Test-only change.

### Phase 294 — The token-wait fixture stops a board.sh wait from spinning  · status: done
**Depends on:** none
**Owner:** natest (test-only change).

#### As-built

- `VerifyTokenWaitFixture.write_wait_sleep` in `scripts/direct/verify_token_wait_test_support.py` makes the `sleep 3` stub pause a real 0.1 seconds; the memory poll sleep stays faked. A faked `sleep 3` let a `board.sh acquire --wait` loop spin at full CPU while a peer held the token.
- AWS pair (3 rounds, 9 modules): token_reservation 15.55 -> 9.27 CPU s, about 9.2 CPU s less in total, all pass.
- Commit 99927dcf3. Test-only change.
### Phase 295 — The style ledger reads each repository tip once a process  · status: done
**Depends on:** none
**Owner:** natest (production change; sdlc gave no objection on 11-15).

#### As-built

- `scripts/style/style_ledger.py`: `_read_tip` (lru_cache 16) serves `Ledger._tip` and `GitReadCache.tip`, so one process builds each tip once; `_check_ref_format` keeps valid ref names. A production command is one process, so its git reads do not change.
- `LedgerTestCase.forget_tips()` and `tip_builds()` clear the cache for the tip spies and the hidden-object test.
- AWS pair (3 rounds, 8 modules): about 12.6 CPU s less, all pass. sdlc gave no objection.
- Commit 232d9f01e. Production change.

### Phase 296 — A paired trial box keeps its full lifetime after a queue wait  · status: done
**Depends on:** none
**Owner:** natest (builds assigned the crate_run trial timeout; builds gave the go on 11-15; sdlc has no objection).

#### As-built

- Cause of the crate_run trial 124: `gate_trial.py` set the box expiry before the slot queue wait, and `gate_box.py` splits the time left into run budgets.
- `coordinate_trial` sets each pending request expiry to launch time + `lifetime_minutes` after every slot is held; `paired_module` reads request.json after `launch`. Branch names keep their start stamp.
- Test `test_paired_queue_wait_does_not_shorten_the_box_lifetime` in `test_cloud_gate.py`.
- AWS pair (3 rounds): test_cloud_gate and test_gate_trial pass, same CPU. builds gave the go; sdlc has no objection.
- Commit abe4afc09. Production change.

### Phase 297 — The verify helper reads each request in large reads  · status: done
**Depends on:** none
**Owner:** natest (production change; the diff goes to sdlc).

#### As-built

- `FieldReader` in `scripts/direct/verify_helper.py` reads stdin in 64 KiB `os.read` chunks and splits on NUL; the main loop skips `select` while buffered bytes remain. Formats do not change.
- Cause: `read_field` read one byte a call; a request carries the whole environment (about 31 KB on natedev), 2.54 of the helper's 6.2 natedev CPU s in ssh_targets_routing.
- Test `test_two_requests_in_one_write_each_get_a_reply` in `test_verify_helper.py`.
- AWS pair (3 rounds, 9 verify modules): all pass, about 1.3 CPU s less; the AWS environment is small. sdlc: no branch touches the files.
- Commit e60fb3344. Production change.

### Phase 298 — A build folder lock removed after its open is not current  · status: done
**Depends on:** none
**Owner:** natest (builds assigned the test_queue_card flake on 11-15; queue owns the queue card; the diff goes to sdlc).

#### As-built

- Cause of the test_queue_card flake (devtools gate on 7b1ecd3fd, AWS): `AdmissionFixture` sweeps the shared socket parent; the sweep opened another module's free folder lock, the owner unlinked it, and `_open_lock` raised on `st_nlink == 0`.
- `_open_lock` in `scripts/lib/build_folders.py` refuses only a non-regular file and `st_nlink > 1`. Every caller checks `_lock_current`, which refuses a removed lock.
- Test `test_a_lock_removed_after_its_open_is_not_current` (sweep and create) in `test_build_folders.py`.
- builds accepted the cause; queue and sdlc have the diff.
- Commit eb9561c7d. Production change.

### Phase 299 — The assign stop test waits for the kernel exit of each stopped process  · status: done
**Depends on:** none
**Owner:** natest (builds assigned the test_assign_claude_claim_follow flake on 11-15; test-only change).

#### As-built

- Cause of the test_assign_claude_claim_follow SIGHUP flake: `stop_assignment` read the stopped child's state after its socket end of file and the launcher exit; the kernel closes files before it makes the task a zombie.
- `exit_watch(pid)` in `scripts/direct/test_assign_claude.py` opens a pidfd (kqueue `NOTE_EXIT` on the Mac) before the stop signal; `stop_assignment` waits for each exit event before the state check.
- Commit e6348babb. Test-only change.

### Phase 300 — A build folder lease replaced after its lookup is not a fault  · status: done
**Depends on:** Phase 298
**Owner:** natest (the 298 AWS pair failed on this race on 11-15; the diff goes to sdlc).

#### As-built

- Cause of the 298 AWS pair red (test_stable_owner_reuses_contents_and_existing_permissions): threads that share a stable folder lock each write the lease; one `os.replace` unlinked the old lease after another thread's lookup, and `_write_lease` raised on `st_nlink == 0`. Base had the same check.
- `_write_lease` in `scripts/lib/build_folders.py` refuses only a non-regular file and `st_nlink > 1`.
- Test `test_a_lease_replaced_after_its_lookup_is_not_a_fault` in `test_build_folders.py`.
- Commit e564852f9. Production change.

### Phase 301 — A test that kills a gate owner keeps its gate copy inside the test folder  · status: done
**Depends on:** none
**Owner:** natest (builds assigned the gate copy leak on 11-15; test-only change).

#### As-built

- Cause of the gate copy leak (builds, 11-15; 278 folders, oldest 11-09): two tests SIGKILL a gate owner by design, and their children used the outer TMPDIR, so the dead owner's fresh copy survived the test folder.
- The `StandingTests` fixture (`test_copies.py`) and the `StyleSyncTests` fixture (`test_style_sync.py`) give their children a TMPDIR inside the test folder. The two kill tests assert that the killed owner's checkout is inside the test folder.
- The free leftovers are deleted.
- Commit 0a92e8ed5. Test-only change.

### Phase 302 — verify.sh records waits and activity inside its helper process  · status: done
**Depends on:** Phase 297
**Owner:** natest (production change; the diff goes to sdlc).

#### As-built

- Each progress_history recorder call from verify.sh was a new Python start, about 150 ms, for about 19 ms of work.
- verify.sh sends its 7 recorder calls (start-wait, wait-holder, 3 finish-wait, start-activity, finish-activity) through `verify_helper`, which runs progress_history main in its process. With no helper, `verify_helper` falls back to `"$PY"`.
- The test_verify_wait_holder drivers that extract the wait functions also extract `verify_helper`; they start no helper, so their recorder observers see each call.
- AWS pair, 9 wait-recording modules: about 9.7 CPU s less (wait_holder 6.65).
- Commit 966a0f225. Production change; the diff went to sdlc.

### Phase 303 — The verify holder lookup runs inside the helper process  · status: done
**Depends on:** Phase 302
**Owner:** natest (builds gave the go on 11-15; production change, the diff goes to sdlc).

#### As-built

- `phase_wait_holder_flags` in verify.sh ran a 115-line python heredoc, a new Python start for each holder lookup.
- The lookup is `scripts/direct/phase_wait_holder.py` with a typed `main` (5 arguments). `verify_helper` runs it in its process; with no helper, it falls back to `"$PY"`. Output lines are unchanged.
- The script path comes from the recorder folder, so function extracts in tests keep working. The script finds its package root from its own place.
- Tests that extract the function without a helper still start a separate Python (26 of 59 lookups in wait_holder).
- AWS pair, 9 verify and recorder modules: about 1.5 CPU s less (wait_holder 1.04).
- Commit 6fd02cc51. Production change; the diff went to sdlc.

### Phase 304 — A cloud gate result keeps one copy and only what natedev reads  · status: done
**Depends on:** none
**Owner:** natest (builds approved on 11-15; production change, the diff goes to sdlc).

#### As-built

- Each gate copy kept outcome.json and remote-result.json, 20.2 MB each; the outcome held the full result again.
- `gate_box.encode_run` omits executions when it equals jobs; `decode_run` reads a missing list as jobs. Job times keep only counts and seconds (`tests` is []); the gate run record keeps the slow tests and read lists.
- outcome.json names `cloud_gate.RESULT_FILE` (remote-result.json); `cloud_gate.outcome_result` reads it, or an older outcome's inline result. A missing or broken file is a local fallback. A validated paired result and a time-limit result are written to that file.
- Gate f7bd8f16: two 20.2 MB files become one 5.7 MB file (gate 0.8 MB, record 4.8 MB).
- Commit a04d00a10. Production change; the diff went to sdlc.

### Phase 305 — A cloud gate result moves out of the checkout, beside its gate run record  · status: done
**Depends on:** Phase 304
**Owner:** natest (builds asked on 11-15: gate copies become reused slots; production change, the diff goes to sdlc).

#### As-built

- Gate copies become reused slots; the largest copy held 11.2 GB of gate results in 472 folders of .git/cloud-gates.
- `record.keep_result` keeps a result gzipped at `<place>/results/<YYYY-MM>/<record id>.json.gz` in the buildlog store (`store.RESULTS_DIR`). A cloud gate result goes under `aws`, beside its gate run record. `keep_log` and `keep_result` share `_keep_compressed`.
- `cloud_gate_run.import_record` keeps the imported row without its `record` field after the record append, deletes `remote-result.json` from the gate folder and names the stored file in imported.json `result`. A store write failure is reported with `report_not_written` and leaves the folder file.
- Commit ce1875a45. Production change.

### Phase 306 — verify.sh reads a runner result in its helper, and tests check the reading in process  · status: done
**Depends on:** Phase 305
**Owner:** natest (builds gave a go on 11-15 if small: one module and a few test moves; holds, routing and waits are dropped).

#### As-built

- New `scripts/direct/runner_result.py` reads the Mac runner result file: `read_result(path, status, selected_is_mac)` returns a usable or unusable result; `main` prints 7 lines (word, reason, seconds, holder, fetch, fix, build target folder), exits 1 when unusable and 2 on bad arguments.
- `try_mac_test` in verify.sh calls it through `verify_helper`. A helper status other than 0 or 1 prints `verify.sh: runner_result.py failed (status N); the Mac result is not used`. An unusable result no longer sets MAC_FIX_RESULT or REMOTE_BUILD_TARGET_DIR.
- `test_runner_result.py` checks the reading in process; three result modules were removed; test_verify_mac_malformed keeps one flow. About 16 natedev CPU s less.
- Commit a3d9484e2. verify-unit reviewed the diff.

### Phase 307 — A verify_helper call starts no env process  · status: done
**Depends on:** Phase 306
**Owner:** natest (builds gave a go on 11-15: fix 2 of the flow cost plan, with the git_identity cache folded in; verify-unit reviews the verify.sh diff).

#### As-built

- `verify_helper` in verify.sh runs `compgen -V names -e` before the lock and the request write, so a failure sends no request and the local fallback runs. The write is a `( ... )` subshell with no trap: a dead helper kills only that subshell, and the call reaches the fallback. `printf '%s=%s\0'` sends the exported variables in place of `env -0`; array exports and `BASH_FUNC_*` entries are not sent. The perl lock and the `--stdin` capture are unchanged. (Phase 308 made the subshell and compgen changes after builds held the first form.)
- natedev, the Mac and the AWS gate run bash 5.3.9 (the gate takes bash from natedev's locked nixpkgs rev), so there is one path.
- `step_estimator.git_identity` caches by `(git directory, cwd)` for the life of the process; `clear_git_identity_cache` clears it for tests.
- Tests: new `scripts/build_queue/test_step_estimator.py` (2 cache tests); `test_verify_helper` checks environment equality, the same-shell write and the compgen fallback in one bash program.
- Paired A/B on 4 verify modules, 3 rounds: about 11% fewer process starts; env starts on the 8 sample modules 1,128 to 102; the natedev CPU change is below load noise. The AWS pair measures it.
- Builds dropped the windowed lock (spec item 3) on 11-15: a mode tracked by hand, and a missed set is silent and unsafe.
- Commit effcb3c11. verify-unit reviewed the diff.

### Phase 308 — A Mac clippy failure in verify.sh lint starts no local mend fix  · status: done
**Depends on:** Phase 307
**Owner:** natest (builds assigned it on 11-15; verify-unit reviews the diff, because the code is from its phase maclintfix, e07d86209).

#### As-built

- `run_lint_held_sequence` sets `LINT_HELD_CLIPPY_FAILED` when Mac mend passed (or is off) and Mac clippy failed. `run_lint_sequence` then removes `MEND_LOG` and the `lint-held` mark and exits with the clippy failure, only on the Mac path (`force_mac=1`). A failed Mac mend and the memory-judgment path keep their behavior; `step_writes_tree` is unchanged.
- Tests: `test_verify_lint_judgment` checks the Mac clippy exit (held calls, exit 1, no second mend). `test_verify_helper`'s bash program checks the compgen fallback and that the next call reads its own reply. `test_verify_lint_local_writes` holds natedev before the clippy fix in its clippy cases.
- Commit ffd2432f2. verify-unit reviews the diff.

### Phase 309 — A clippy failure on the lint memory-judgment path starts no local mend fix  · status: done
**Depends on:** Phase 308
**Owner:** natest (builds gave a go on 11-15 from verify-unit's phase 308 review note; verify-unit reviews the diff).

#### As-built

- `run_lint_sequence` takes the `LINT_HELD_CLIPPY_FAILED` exit for `force_mac` 0 and 1, so the memory-judgment path also exits with the clippy failure and starts no local `mend --fix`. The memory-judgment early return keeps its behavior.
- `test_verify_lint_judgment` runs the phase 308 check for both paths as subTests.
- Commit a70e06a87. verify-unit reviews the diff.
### Phase 310 — The dataclasses the gate imports most carry a one-line docstring  · status: done
**Depends on:** Phase 309
**Owner:** natest (builds gave a go on 11-15 after it held the `_process_class` wrap; base a7cdf31b5; queue owns the build_queue files and has no open edits in them).

#### As-built

- Each of the 371 dataclasses with no docstring in the 26 files of the `mac_test`, `admission_protocol`, `offload`, `eligibility` and `buildlog.sync` import closure has a one-line docstring, so `dataclasses` builds no default `__doc__` with `inspect.signature`. A class whose body was only `pass` holds only its docstring. No code changed.
- Import A/B, 30 paired rounds on natedev: `mac_test` + `admission_protocol` import CPU 93.2 -> 78.3 ms (16% less).
- Commit 304e400f5. The fieldless shared base stays in the backlog.
### Phase 311 — test_offload checks each verb's remote words in process, with one end-to-end run per test  · status: done
**Depends on:** Phase 310
**Owner:** natest (builds gave a go on 11-15 at 19:00 EST; base a4db0246f; no open unit branch touches the phase file).

#### As-built

- Five tests in `mac_test/test_offload.py` keep one full `self.command` run each. Their other cases call `remote_test_command`, `claim_arguments`, `claimed_run` with `write_result`, `ssh_prefix`, `request_mirror` and `remote_rsync` directly.
- The settings test keeps real settings parsing and placement; only `run_offload` is replaced. The byte-count cases keep the real `capture_copy` parsing and `persist_attempt`, with mocked child processes.
- Paired module_cost in one copy, 3 rounds after a warm-up (natedev, loaded): 31.4 / 40.2 / 34.9 CPU s before, 21.0 / 19.3 / 18.8 after; about 300 fewer processes per run.
- Commit abc3df056.

### Phase 312 — verify.sh lint fails on every misformatted TOML file that CI's taplo step checks  · status: done
**Depends on:** Phase 311
**Owner:** natest (builds assigned it on 11-15 at 23:47 EST; a small fix, off the critical path).

#### As-built

- `workspace_taplo` runs from the repository top level, as CI's `taplo fmt --check` does. It lists tracked TOML files, so a file in a dot folder outside the crates is checked.
- The held lint path formats TOML into the copy, returns the copy, then runs `workspace_taplo --check` on the worktree. A withheld or still-misformatted file fails lint and is named.
- The ordinary lint path checks only, as before.
- `test_verify_lint_taplo` checks each lint path with a misformatted `.claude/config/release.toml`.
- Commit 27e978424.

### Phase 313 — test_mac_run checks the task-end and scratch-clone cases with one full run each  · status: done
**Depends on:** Phase 312
**Owner:** natest (builds gave a go on 11-16 at 06:15 EST).

#### As-built

- `test_task_end_requires_confirmed_exit_and_failed_stops_keep_the_checkout` keeps one full `mac_run.sh` run for the success case. The two kept-checkout cases call `cleanup_mac_run` through `shell_functions` with `on_mac` stubbed.
- The scratch-clone loop stays: no function exposes its purpose and owner words.
- Paired natedev CPU: 35.5/32.0/33.6 to 29.5/34.0/28.1 s (median saving 5.5 s). Commit c8599345f.

### Phase 314 — A queued program starts through a small wrapper that loads only what it uses  · status: done
**Depends on:** Phase 313
**Owner:** natest (builds gave a standing go on 11-16 at 06:15 EST: the next worst work by AWS CPU, no floor).

#### As-built

- The wrapper that starts each queued program (`--program-start`, `--scope-start`) is `scripts/build_queue/program_start.py`. It loads the standard library, `atomic_file`, `lib.process_start` and `admission_wire` only: 42.9 ms against about 200 ms.
- `cleanup_program_starts` and the tests parse `program_start.ProgramStart`; `queue_place.py` keeps no alias. `queue_place.main` sends the two old actions to `program_start.main` for runs that loaded the old file before the merge.
- The private scope wrapper child imports `program_start_test_support.py`, not the test module.
- Paired natedev CPU (test_queue_place plus test_bulk_run): 44.6/43.4/40.7 to 37.1/33.0/29.2 s (median saving 10.5 s). Base: queue probebackoff 687230599. Commit 9c4b9fb93.

### Phase 315 — The launcher's three recorder commands load only what they use  · status: done
**Depends on:** Phase 314
**Owner:** natest (builds go 11-16 12:4x EST: scripts/direct is natest's to change for this; no other unit owns it).

#### As-built

- `check-launch`, `start-pass` and `finish-pass` run from `scripts/direct/pass_record.py`. It holds the state core (state path, read, write, events, slot and pass records, launch check) and the six `plan_history` helpers the path calls. It does not load `session_staff`, `worker_lifecycle`, `plan_history` or `progress_history`.
- `progress_history.py` and `plan_history.py` import the core from `pass_record`; no re-export. `review.sh`, the launchers, fixtures, tests and docs call `pass_record.py`.
- Deploy window: `progress_history.main` sends the three old commands to `pass_record.main`. Remove it on 2026-11-23. The phase 314 `queue_place.main` delegation has the same removal date.
- Import: `pass_record` 46 ms quiet; at load 25-32, 59 ms median against 146 ms for `progress_history` in the same rounds. The 50 ms target holds only on a quiet host; the per-start CPU is the measure that counts.
- natedev: 186.0 to 100.5 ms CPU per recorder start over 90 starts. Paired CPU (test_review_launcher plus test_review_launcher_style): 44.6/42.5/44.8 to 36.3/37.7/42.8 s (median saving 4.8 s).
- The main merge at the hash brought `drop-phase`; it calls the moved helpers through `pass_recorder`. Trial merge against the stale `origin/builds-queue` conflicts, as the base does; builds ruled that branch out 11-14. Commit 8219edf2a.

### Phase 316 — gate.py replaces merge_gate.py, with a targeted mode; the old names stay as small entry points  · status: done
**Depends on:** Phase 315
**Owner:** natest writes; sdlc owns scripts/production (gate rename plan chunk 1; user go via morty and builds 11-16 13:50 EST). builds gave natest the matcher edits in build_queue and build_hold (11-16 ~13:55 EST).

#### As-built

- `scripts/production/gate.py` is the gate (git mv from `merge_gate.py`). `gate.py --targeted` runs `run_tests_only(args, SuiteMode.TARGETED)` in a test run folder.
- `merge_gate.py` is a small entry point: as a script it calls `gate.main()`; imported, it puts `gate` in `sys.modules` under its own name. `targeted_test.py` calls `gate.main(["--targeted", *argv])`. Chunk 6 removes both.
- `gate.py` run as a script puts itself in `sys.modules["scripts.production.gate"]` before its imports, so `cloud_gate` keeps the targeted selection (review F001).
- `SuiteMode.GATE` and `SuiteMode.TARGETED`; `MERGE_GATE` and `TARGETED_TEST` stay as Enum aliases for callers outside `scripts/production` until chunk 6. Stored values unchanged until chunk 4.
- The two support files and 14 test modules moved to gate names; `test_targeted_test.py` is `test_gate_targeted.py`.
- The five matchers know `gate.py` by its exact base name; `ADMISSION_CODE_PATHS` gained `production/gate.py`, so the admission code version changes at merge. `checkpoint_gate.runs_gate` accepts both names.
- `config/fast_track.conf` `refused_paths` lists `gate.py` beside `merge_gate.py` (/tune on main 935154e9c). The sensitive-path test requires the `refused path:` text (review F002).
- Config keys, helper and test method names that hold `merge_gate` are chunk 3 work. Checkpoint 0e19e746f; main merged at 935154e9c.

### Phase 317 — the gate's environment variables and config file take the gate name  · status: done
**Depends on:** Phase 316
**Owner:** natest writes; sdlc owns (gate rename plan chunk 3; user go via morty and builds 11-16 13:50 EST, including the config file rename).

#### As-built

- The 16 `MERGE_GATE_<NAME>` environment variables are `GATE_<NAME>`; no name collided with the AWS box names.
- `sitecustomize.gate_parent_pid(consume=False)` reads `GATE_PARENT_PID`, then `MERGE_GATE_PARENT_PID`. The startup hook and `module_run.py` use it; `module_run.py` clears both names before tests start (review F001). Chunk 6 removes the old read.
- The gate's own `SUITE_BOOTSTRAP` reads only `GATE_PARENT_PID`: the gate always sets it, and an old gate runs the bootstrap it loaded (review F003).
- `config/merge_gate.conf` moved to `config/gate.conf`. `merge_gate.conf` stays a symlink to it for `live_state_refusal` reads after a push; `config/README.md` says chunk 6 removes it.
- `live_state_refusal` reads a target tree's `config/gate.conf`, else its `config/merge_gate.conf`, until chunk 6 (review F002).
- Prose "merge gate", the state folder and stored step names are unchanged (chunks 4 and 5). Checkpoint 7d9698e43; main merged at af5bd9283.

### Phase 318 — the gate state folder moves to ~/.local/state/gate once, at deploy  · status: done
**Depends on:** Phase 317
**Owner:** natest writes; sdlc owns (gate rename plan chunk 4 items 1, 2 and 5; decision 7; sdlc agreed the move under the land queue lock and the gate locks, 11-16 through builds). The stored step names (chunk 4 item 3) are the next phase: they need report and queue to agree the record migration and the user go for config key renames.

#### As-built

- `land_runs.DEFAULT_STATE_DIR` is `~/.local/state/gate`. `land_runs.state_dir()`, `PassedTreeLedger.path` and `push_record_path` use it as the default; `GATE_PASSED_DIR` and the state-folder variable still override it.
- The as-built doc names `~/.local/state/gate`.
- `scripts/production/gate_rename_deploy/move_gate_state.py` moves the live folder during deployment.
  It requires a natedev drain hold. It waits for each process that holds a file or working directory in the old folder.
  This includes processes that wait for a lock (review F001). It prints one line for each process with unreadable descriptors.
  It refuses when a record contains the old path (review F002). It removes `typecheck-venv` before it calls `os.rename`.
- Set a natedev drain hold after the merge to main. Run the move and release the hold.
  Chunk 6 deletes the deploy folder. A tests-only run in an old worktree can create a stray `merge-gate` folder.
  Chunk 6 also deletes that stray folder.
- Checkpoint acb4ca780; main merged at eb427e1e1.

### Phase 319 — the gate state readers refuse until the folder move has run  · status: done
**Depends on:** Phase 318
**Owner:** natest writes; builds asked for it (11-16, ~17:30): after the merge promotes main and before the deploy move runs, `land_queue.py` must not read an empty `~/.local/state/gate` and drop the line.

#### As-built

- `land_runs.default_state_dir()` returns `~/.local/state/gate`. It raises `GateStateMoveRequired(Exception)` while `~/.local/state/merge-gate` exists and the new folder does not; the message names `/build:hold drain natedev` and the move program. Chunk 6 removes the guard.
- `land_runs.state_dir()`, `PassedTreeLedger.path` and `push_record_path` call it only when `GATE_STATE_DIR` or `GATE_PASSED_DIR` is not set.
- No caller turns the error into an empty queue, empty results or no record; broad handlers raise again or keep the message in `GateRefused`. `land_queue.py list` and `next` exit 1 with the message.
- The move program uses explicit paths and imports no guarded reader.
- Reviews found nothing. Checkpoint 9871162ed; main merged at 8416aab51.

### Phase 320 — the gate step names are gate and test-affected, and the gate mode is --affected  · status: done
**Depends on:** Phase 319
**Owner:** natest writes; sdlc owns (gate rename plan chunk 4 item 3). The user chose the names 11-16 17:23 ("Name 1 D Name 2 gate-box"), relayed by morty and builds. The one-off rewrite of the stored records is the next phase.

#### As-built

- The stored step names are `gate` (full run) and `test-affected` (affected-modules run). Every writer and reader uses them: the gate run record, the admission and memory readers, the buildlog index query, `memory_feed.py` `GATE_STEPS`, the `memory_admit.py` progress-profile keys, and the AWS mode values that `cloud_gate.py` writes and `run_cost.py` groups.
- `gate.py --affected` replaces `--targeted`, with no alias.
- Ten config keys take the new names, one key per name: `names.*`, `prose.gate`, `owned.*` in `build_steps.conf`, and `program_first_peak_gib.*` and `peak_hold_seconds.*` in `build_admission.conf`. Values stay, except the shown name of an affected-modules run with no owner, which reads `test affected`.
- No dual read of the old names. Phase 321's program converts the stored records once at deploy. The kept old-name hits (folder paths, the AWS box user, script file names, prose "merge gate") belong to other chunks of the rename plan.
- An AWS launch reads the tested commit's `SuiteMode` values with `git show` and `ast`, without running its code. A commit that lacks the requested mode gets a local fallback before launch (review F001).
- Checkpoint cf4ac06c4.

### Phase 321 — the stored step names move to gate and test-affected once, at deploy  · status: done
**Depends on:** Phase 320
**Owner:** natest writes; sdlc owns (gate rename plan chunk 4 item 3). Builds ships 320 and 321 as one item and takes the user's go for the service stops (11-16 ~17:30).

#### As-built

- `scripts/production/gate_rename_deploy/rename_step_names.py` converts the stored step names during deployment.
  Chunk 6 deletes the deploy folder.
- It changes exact structured fields only: admission records, buildlog month records, pending steps, assignment wait files, AWS ledgers, cloud attempt `request.json`, `current.json`, `remote-result.json` and outcome records, and compressed results. Each file is rewritten through a temporary file and `os.replace`. It renames `merge-gate` progress profile folders to the `gate` key hash and updates the index rows in one transaction. It converts `queue.json` and deletes `memory.json` and `report.json`, which the feed writes again. Affected-test profile folders stay; the profile sweep removes them.
- It refuses before any write without a natedev drain hold, with an admission or feed service or the buildlog service running, with a process holding an admission file, with a live hold or queue caller (review F001), or with an unfinished old AWS attempt.
- A copy of the live records converted with 15,237 changes in 169 seconds; a second run changed nothing. The readers kept the same counts under the new names.
- An old unit worktree can write an old name until it merges main. A later run under the same conditions converts it.
- Checkpoint 419ef8cad.

### Phase 322 — one deploy command runs the gate folder move and the step-name conversion  · status: done
**Depends on:** Phase 321
**Owner:** natest writes; builds asked for it 11-16 18:45 before it asks the user for the go. The user runs one command, not a list of steps.

#### As-built

- Run `bash ~/.claude/scripts/production/gate_rename_deploy/deploy_gate_rename.sh`.
  The command runs the phase 318 folder move and the phase 321 step-name conversion.
  Chunk 6 deletes the deploy folder and `config/gate_rename_deploy.conf`.
- Order: check the new code by content, wait for old AWS attempts, set a natedev drain hold unless one is in force, wait for the kept builds, stop `buildlog.timer` and the admission socket, admission and memory feed services, require the buildlog service inactive, run `move_gate_state.py` when needed, convert, convert again and require `changed=0`, start the services, release its own hold. Each step prints its name, its done time and a heartbeat.
- It finds the assignment and cloud folders again just before each conversion (review F003).
- A state file in the Git directory keeps the direction and the next step for an interrupted run.
  Each child that can change the deployment inherits the deployment lock.
  A separate process holds the lock while each privileged service command runs.
  The state file records the identity or absence of both gate folders before the first step.
  Recovery checks the original state before it starts services.
  It repeats the check after startup, before it releases the owned hold.
  If that check fails, recovery stops the services again and keeps the hold.
  The command removes the type-check environment only after both conversion passes succeed.
  The converter saves the original content digest before it writes.
  For a profile move, it saves the source identity and the destination state.
  Recovery clears a pending write when the recorded state still matches.
  When recovery cannot verify the original state, it keeps the services stopped and the hold in force.
  The command prints how to continue from the saved step.
  The command starts each Python child in isolated mode.
  It resumes release when the holder file or a matching release record exists.
  An unpublished hold needs no release (F001).
- Both checks open regular records without following links or waiting on FIFOs.
  The early check reads the JSON records as UTF-8, including the contents of gzip files.
- A 16.6 GB copy of the live records: full run passed with a stop time of 187 seconds; a stop after each step resumed; refusal recovery, a completed rerun and an existing hold passed. The two folder searches add about 1 minute of stop time.
- To reverse the deployment, install the old gate code. Keep the deploy folder and its configuration in the live checkout.
  Run the same command with `--reverse`. It uses the same hold, service stops and two conversion passes.
  Reverse converts all matching step names to names the old code can read.
  It includes values that new code wrote before the forward deployment.
  Both directions refuse if both profile keys exist.
- Checkpoint 403ec6239.

#### Recovery regression

A service start creates the destination folder. Run this example with `python3 -m doctest docs/plans/builds-natest.md` from the checkout.

```pycon
>>> from contextlib import redirect_stdout
>>> from io import StringIO
>>> from pathlib import Path
>>> from tempfile import TemporaryDirectory
>>> from unittest.mock import patch
>>> from zoneinfo import ZoneInfo
>>> from scripts.production.gate_rename_deploy import deploy_gate_rename as deploy
>>> output = StringIO()
>>> calls = []
>>> with TemporaryDirectory() as folder:
...     home = Path(folder)
...     settings = deploy.DeploymentSettings(0, 0, 0, ZoneInfo("UTC"), 0)
...     roots = deploy.rename.RecordRoots(home, home, home, ())
...     paths = deploy.DeploymentPaths(home, home, home / "journal.json", roots, settings, -1)
...     old, new = deploy.move_paths(paths)
...     old.mkdir(parents=True)
...     failure = deploy.RecoveryRequired(deploy.STOP_STEP + 1, 2, "Buildlog still runs.")
...     state = deploy.DeploymentState(next_step=failure.step, owns_hold=True, stopped_at=1,
...                                   gate_folders=deploy.GateFolders.read(old, new), recovery=failure)
...     deploy.save(paths, state)
...     def service(_paths, action, unit, *, user):
...         calls.append((action, unit))
...         if action == "start" and unit == "buildlog.timer":
...             new.mkdir()
...     with (patch.object(deploy, "service", side_effect=service),
...           patch.object(deploy, "release_owned") as release, redirect_stdout(output)):
...         status = deploy.recover(paths, state, failure)
...     saved = deploy.load(paths.journal, reverse=False)
...     destination_exists = new.is_dir()
>>> status
2
>>> calls[-4:]
[('stop', 'buildlog.timer'), ('stop', 'build-memory-feed.service'), ('stop', 'build-admission.socket'), ('stop', 'build-admission.service')]
>>> release.assert_not_called()
>>> destination_exists and saved.owns_hold and saved.recovery == failure
True
>>> "After correcting the cause, continue with:" in output.getvalue()
True

```

### Phase 381 — fast_track builds the selected tree once  · status: done (no change)

**As built:** no code change. Using the first private index tree removed 2 of 13 Git starts per selection, but two reviews found that this tree differs from `HEAD` plus `apply --cached` of the patch: selected submodules, `apply.whitespace=fix`, `diff.context` (the recovery digest changes) and diff drivers. Recovery then fails or removes a local edit. The `apply --cached` step is the check that keeps the recovery tree equal to the published patch. Branch natest-selectpatch381 keeps the attempt.

### Phase 382 — the offload cleanup test halves its AWS CPU  · status: todo
**Depends on:** none

Parked 2026-11-20: at most 19 AWS s; reopen from the top list.

#### Work Order

**Goal:** `mac_test/test_offload_cleanup.py` uses half its AWS gate CPU (37.5 s median, 38.8 s wall, 21 tests on 2026-11-19).

**Spec:**
- AWS rank 13 on 2026-11-19 03:47 EST. Every higher rank has a phase or a floor result. Slowest kept test: `MacTargetCleanupShellTests.test_remote_text_removes_only_old_abandoned_sessions_before_building` 15.2 s.
- Phase 266 limited the real lint sweep to the tests of the trim. Look for the cost that remains.
1. Measure with `module_cost.py --tests 20 --commands 20` like the gate: fresh TMPDIR on /tmp, bytecode on. Name the top commands and fixtures and their CPU share.
2. Cut the cost at its cause: repeated shell or Python starts, Git setup, fixed waits or polling. Share setup per class where the tests stay independent.
3. Name any cause in `offload.py` or the remote cleanup text; fix it there when it also costs production runs.
- Every assertion remains. Tests read no /tune-changeable value. No lazy imports, no copies, no signal handlers.
- Phase 358 (not on main) changes `test_offload.py`, a sibling module. Change shared support only where this module needs it.

**Files:** scripts/mac_test/test_offload_cleanup.py; scripts/mac_test/offload_cleanup_test_support.py; scripts/mac_test/offload.py only when the cost lives there.

**Workers:** 1 writer. One module and its support.
- impl: the test module, its support and any production cause.

**Acceptance gate:** an AWS pair (3 rounds) shows the median CPU at half or less, or a floor result with its cause; the module and the modules that import its support pass 20 times under load in a 2 GB scope; the full suite is green.

### Phase 383 — gate recovery accepts a full token pool  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** A new merge gate recovers a dead gate's record when the jobserver pool is already full, and then runs its modules.
- **Spec:**
  1. Defect (found by sdlc with strace, reported by builds): a gate killed by the claude5 move left its record under `~/.local/state/merge-gate/active-runs/<repo id>/`. The jobserver (`/dev/steve`) took the dead pid's tokens back. `GateRecovery.recover` (`scripts/production/merge_gate.py`, the token loop near line 743) writes each recorded token back. The pool is full, so `os.write` raises `OSError(ENOSPC)`. The error becomes `REFUSED: [Errno 28] No space left on device`, no module runs, and the record stays. Every later gate on that copies key refuses.
  2. Fix in `recover`: an `OSError` with `errno.ENOSPC` from the token write means the token is already back. Pop the token, save the record and continue. Any other `OSError` keeps the current behavior.
  3. Then the existing folder cleanup runs on the record's folders, including a `/dev/shm/merge-gate-*` folder. Confirm that path is cleaned by the existing folder step; if it is refused, fix the cause in the same phase and say why.
  4. Smallest fix: no new layer, no retry loop, no signal handler, no lazy import.
- **Files:** `scripts/production/merge_gate.py` (recover token loop); `scripts/production/test_merge_gate_suites_signals.py` (new row).
- **Workers:** 1 writer. The fix and its test row are one small change.
  - impl: merge_gate.py and the test row.
- **Constraints from prior phases:** Phase 222 built GateRecovery. Tests read no /tune-changeable value. Fixture Git commands use `git_test_support.fixture_git_environment`.
- **Acceptance gate:**
  1. A test row: a recorded token whose write raises ENOSPC (a full pool) leaves no token in the record, removes the record file, and refuses nothing.
  2. Existing recovery rows in test_merge_gate_suites_signals.py pass.
  3. basedpyright on both files: zero errors and zero warnings.
  4. `TMPDIR=/tmp ~/.claude/scripts/lib/py -m unittest scripts.production.test_merge_gate_suites_signals` passes 20 loaded runs.

### Phase 384 — the stall watch test halves its AWS CPU  · status: todo
**Depends on:** none

Parked 2026-11-20: at most 14 AWS s; reopen from the top list.

#### Work Order
- **Goal:** production/test_stall_watch.py uses half its AWS gate CPU (AWS rank 22: 28.4 CPU s, 125 tests, 55.5 s wall; slowest test 10.3 s) with every assertion kept.
- **Spec:**
  1. Measure like the gate with module_cost.py (`--tests 20 --commands 20`), fresh TMPDIR on /tmp, bytecode on.
  2. Cut the cost at its cause: fixed waits become events the test drives; repeated process starts and Git calls become one shared fixture where tests only read it.
  3. Change stall_watch.py only when the same cost also hits production runs, and keep its safety order unchanged.
  4. Tests read no /tune-changeable value; pin each config value the fixture reads. Fixture Git commands use `git_test_support.fixture_git_environment`.
  5. If the floor is above half, report the floor and an architecture proposal.
- **Files:** `scripts/production/test_stall_watch.py`; `scripts/production/stall_watch.py` only for a production cause.
- **Workers:** 1 writer. One test module.
  - impl: test_stall_watch.py (and stall_watch.py if needed).
- **Constraints from prior phases:** AWS account blocked: measure locally until builds says AWS works. When a production change brings new safety gaps in review, restore the parent production file and keep the test savings.
- **Acceptance gate:**
  1. Local module_cost.py CPU at most half of the base.
  2. 20 loaded runs pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (review_links reds that also occur on base do not count).

### Phase 385 — the gate ledger test halves its AWS CPU  · status: todo
**Depends on:** none

Parked 2026-11-20: at most 14 AWS s; reopen from the top list.

#### Work Order
- **Goal:** production/test_merge_gate_ledger.py (AWS name test_gate_ledger.py, rank 22: 28.4 CPU s, 19 tests) uses half its AWS gate CPU with every assertion kept.
- **Spec:**
  1. Measure like the gate with module_cost.py (`--tests 20 --commands 20`), fresh TMPDIR on /tmp, bytecode on.
  2. Cut the cost at its cause: repeated repository builds, Git calls and process starts become one shared fixture where tests only read it; fixed waits become events the test drives.
  3. Change test files only. merge_gate.py is under phase 383; report a production cause as an architecture proposal.
  4. Tests read no /tune-changeable value; pin each config value the fixture reads. Fixture Git commands use `git_test_support.fixture_git_environment`.
  5. If the floor is above half, report the floor and an architecture proposal.
- **Files:** `scripts/production/test_merge_gate_ledger.py`; `scripts/production/merge_gate_test_support.py` when its callers keep passing.
- **Workers:** 1 writer. One test module and its support file.
  - impl: both files.
- **Constraints from prior phases:** AWS account blocked: measure locally until builds says AWS works. Every module that imports merge_gate_test_support.py must pass.
- **Acceptance gate:**
  1. Local module_cost.py CPU at most half of the base.
  2. 20 loaded runs of the module and the support callers pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 386 — the Mac fixture reachability probe has no time limit to lose  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** Mac offload fixture tests pick the same target under any machine load; test_verify_mac_result_paths passes in the full gate.
- **Spec:**
  1. Defect (builds, reproduced by verify on main fb9e72058 with a forced timeout): `verify_mac_offload_test_support.py` `provider()` (near line 1075) runs the fake `ssh` stub with `timeout=1`. Under load the stub start passes 1 s, `TimeoutExpired` marks the Mac unreachable, natedev is selected, and `self.runner_events()[0]` raises IndexError.
  2. Fix at the cause: the fixture decides reachability from fixture state that the test controls, not from a timed process start. The fake `ssh` stub stays for verify.sh's own calls.
  3. A test that wants an unreachable Mac sets that state explicitly. Keep every existing row's meaning.
  4. Add a test row: the reachability answer is the same when the stub would be slow (for example, a stub that sleeps past the old limit), and the Mac is selected.
  5. Every module that imports verify_mac_offload_test_support.py keeps passing. The probe no longer starts a process, so report the CPU change of the family.
- **Files:** `scripts/direct/verify_mac_offload_test_support.py`; the test row in `scripts/direct/test_verify_mac_fixture.py` or `test_verify_mac_result_paths.py`.
- **Workers:** 1 writer. One fixture and one row.
  - impl: both files.
- **Constraints from prior phases:** Tests read no /tune-changeable value. Phase 375 (verify family) waits on the verify 43h merge; do not touch its files.
- **Acceptance gate:**
  1. The new row fails on base with the slow stub and passes on the fix.
  2. 20 loaded runs of every module that imports the support file pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 387 — the worktree test halves its AWS CPU  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** worktree/test_worktrees.py uses half its AWS gate CPU (AWS rank 27: 27.6 CPU s, 11 tests, 28.1 s wall; slowest test 10.9 s) with every assertion kept.
- **Spec:**
  1. Measure like the gate with module_cost.py (`--tests 20 --commands 20`), fresh TMPDIR on /tmp, bytecode on.
  2. Cut the cost at its cause: repeated repository builds, Git calls and process starts become one shared fixture where tests only read it; fixed waits become events the test drives.
  3. Change worktrees.py or make_worktree.sh only when the same cost also hits production runs, and keep their safety order unchanged.
  4. Tests read no /tune-changeable value; pin each config value the fixture reads. Fixture Git commands use `git_test_support.fixture_git_environment`.
  5. If the floor is above half, report the floor and an architecture proposal.
- **Files:** `scripts/worktree/test_worktrees.py`; `scripts/worktree/worktrees.py` and `scripts/worktree/make_worktree.sh` only for a production cause.
- **Workers:** 1 writer. One test module.
  - impl: test_worktrees.py (and the production files if needed).
- **Constraints from prior phases:** AWS account blocked: measure locally until builds says AWS works. No test or profile makes load on purpose. When a production change brings new safety gaps in review, restore the parent production file and keep the test savings.
- **Acceptance gate:**
  1. Local module_cost.py CPU at most half of the base.
  2. 20 repeated runs pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 388 — each gate test module starts with a clean environment  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** the merge gate and targeted_test.py start each test module with an environment allow list, so no module inherits caller BASH_ENV, GIT_INDEX_FILE or another caller variable (builds ask: 333 of 864 modules inherit them; inventory /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/43s/impl_report_5.md, Audit inventory).
- **Spec:**
  1. Fix it in one place: `test_module_environment` in merge_gate.py (about line 1108), which both the gate and targeted_test.py use. Build the child environment from an allow list, not from the caller's whole environment.
  2. The allow list keeps what the runner and the modules need (PATH, HOME, LANG, TMPDIR and the gate's own variables). Name each kept variable and why. A module that needs a caller variable gets it from the runner, not from the caller.
  3. verify's helper `verify_test_environment` (43s) is not on origin/main. Do not take code from it. Keep one allow list in merge_gate.py; the later of the two to land switches to the other, so one helper remains.
  4. Failing first: one test row sets BASH_ENV and GIT_INDEX_FILE to traps and runs a module through the runner. It fails on the base and passes on the fix.
  5. Type check jobs keep their current environment unless the same leak reaches them.
- **Files:** `scripts/production/merge_gate.py`; one test module of the gate (`test_merge_gate_suites*.py` or `test_targeted_test.py`) for the new row; `merge_gate_test_support.py` only if the row needs it.
- **Workers:** 1 writer. One function and one test row.
  - impl: all files.
- **Constraints from prior phases:** 383 (gate recovery) changes merge_gate.py GateRecovery; 355 takes this change at its next merge of main. No test or profile makes load on purpose.
- **Acceptance gate:**
  1. The new row fails on ece29778b and passes on the fix.
  2. 20 repeated runs of the gate test modules pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 389 — a plan so no test can write to live folders  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** a measured plan, reviewed by bob before any code, that makes every test run unable to write to live folders (user order 13:01 EST 11-19 via bob and builds, after a queue sweep test deleted 11 live /tmp/claude/unit entries at 12:46).
- **Spec:**
  1. Layer 1: the one place that starts a test step makes live roots read-only for that run and gives it its own temp folder; a wrong default fails with a write error. Candidate: a private mount view at step start (unshare); the scope at lint/invoke.sh:177 has no file rules today. Name a better form if one exists (for example systemd-run ReadOnlyPaths, Landlock).
  2. Layer 2: no delete function has a live default root; the caller gives the root. List each delete function with a default root today.
  3. Layer 3 (queue's sweep guard) is queue's; the plan names how it fits.
  4. Measured, not estimated: (a) the list of live roots (/tmp/claude, /session, ~/session, /build, ~/.claude, ~/.local/state, ~/rust/hanadocs, others found); (b) the tests that write outside their own folders today, from a full suite run under the read-only view or a write trace; (c) the form for the Mac and for AWS boxes; (d) every path where a test runs outside the step start (worker shells, merge_gate module runs, nextest, direct python -m), each as a gap; (e) the cost in worker hours and an ETA.
  5. Plan only. No production or test code until bob reviews the plan.
- **Files:** `docs/plans/test-live-folder-guard.md` (new) in the phase worktree.
- **Workers:** 1 writer (research and plan).
  - impl: the plan doc and the measurement runs.
- **Constraints from prior phases:** 388 (runner allow list) and 383 (gate recovery) change the same runner; the plan builds on them. Builds load hold: the full measured run (4b) starts only when builds says the hold ended. No run makes load on purpose.
- **Acceptance gate:**
  1. Each of 4a–4e has a measured answer with its evidence path.
  2. The plan names one form for natedev, the Mac and AWS, and each gap with its fix.
  3. bob reviews the plan before any code phase opens.

### Phase 390 — the Mac lint result survives trailing output  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** a Mac-only lint run through verify.sh and offload.py reports the real lint status, not `mac=lost`, when the lint output ends with no newline or cleanup prints after it (builds ask; run 20261119T092359-117945-51e8 lost its result).
- **Spec:**
  1. Triage: /tmp/claude/unit/c48c71f4-70c9-4f7b-b4bb-ce60eed7f1f4/phases/triage_maclint/triage_report.md (result path, evidence, proposed rows).
  2. Failing first, in `scripts/mac_test/test_offload_cleanup.py`: (a) a stub lint exits 0 after output with no final newline; expect `ReportedMacStatus(0)`. (b) cleanup prints a diagnostic after the lint marker; expect the lint status and the cleanup outcome to reach the reader.
  3. Fix at the cause in `scripts/mac_test/offload.py`: the remote wrapper saves the lint status and prints one framed result after command output drains and cleanup ends. The reader takes only the framed result. A missing frame stays a refusal (`mac=lost`).
  4. Command output never sets the status; only the frame from the trusted wrapper does.
  5. `scripts/direct/test_verify_mac_only.py` covers success, failure and incomplete result.
  6. Tests read no /tune value; pin each config value the fixture reads. No signal handlers.
- **Files:** `scripts/mac_test/offload.py`; `scripts/mac_test/test_offload_cleanup.py`; `scripts/direct/test_verify_mac_only.py`.
- **Workers:** 1 writer. One protocol and its tests.
  - impl: all files.
- **Constraints from prior phases:** user test hold (13:20 11-19): write code and tests, run no test until natemerge ends the hold. Mac runs only through verify.sh and the build queue.
- **Acceptance gate:**
  1. Both new rows fail on the base and pass on the fix.
  2. 20 repeated runs of the two test modules pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 391 — the gate wakes on child exit and reads job memory from its cgroup  · status: dropped (2026-11-21)

**Dropped:** Phase 398 measured all gate work outside the module rows at a mean of 214 CPU s for each full natedev gate (3%). The gate polls are only a part of it. The work costs about 8 worker hours in gate.py. Sent to builds with item 80 on 11-21.
**Depends on:** Phase 392, Phase 383

Phase 392 changes the gate job start and stop. The queue item 44df is dropped (bob, List item 140): job memory comes from each module's own scope, with no gate scope.

#### Work Order
- **Goal:** merge_gate.py stops timed polls of its jobs: it wakes on child exit (pidfd) and reads each job's memory from the job cgroup, so the gate supervisor uses less CPU on every gate run (proposal from 385: child runners were 45.3% of the base trace CPU; builds accepted 11-19).
- **Spec:**
  1. Step 1, design only: measure nothing; read merge_gate.py and name each timed poll, each per-process memory sample, and the exact lines and files to change. Send builds the file list before any code (builds orders merge_gate.py work).
  2. Wake on child exit: one select.poll (or selectors) loop over the job pidfds plus the deadline; no fixed sleep.
  3. Memory: read memory.current / memory.peak of the job scope cgroup; no walk over /proc per process.
  4. Keep the gate's stop, timeout and memory-stop order unchanged; keep 383 recovery records.
  5. Failing first: a test row shows the gate makes no wake while jobs run and nothing exits (count wakes), and one shows memory comes from the cgroup file.
  6. Tests read no /tune value; no signal handlers.
- **Files:** `scripts/production/merge_gate.py` (or gate.py if 355 is on main); one gate test module for the rows.
- **Workers:** 1 writer.
  - impl: design note, then the code and rows.
- **Constraints from prior phases:** 383 recovery and 388 allow list change merge_gate.py; 355 renames it to gate.py. User test hold: no test runs until natemerge ends it.
- **Acceptance gate:**
  1. Gate supervisor CPU on a paired local gate run drops, with the number.
  2. The new rows fail on the base and pass on the fix.
  3. 20 repeated runs of the gate test modules pass, TMPDIR=/tmp, 2 GB scope.
  4. basedpyright zero errors and warnings on changed files.
  5. Full natedev gate passes (reds that also occur on base do not count).

### Phase 392 — bubble-wrapped tests on natedev for each start path  · status: todo
**Depends on:** Phase 389, Phase 383

It uses the Phase 389 plan (commit 6994708e9) and bob's review.

#### Work Order
- **Goal:** every claude_commands test on natedev runs inside one Bubblewrap launch that limits files, processes and network, or is refused (List item 141, delivery 1 of bob's reviewed route).
- **Spec:** bob's review is the spec: /home/natepiano/rust/hanadocs/bob/designs/test-container/review.md ("Recommended route", "Start paths", "Safety and the proof checks", "Detail with file:line"). Pilot: /session/natest-impl5/guard-walls/probe_walls.py:89-130 (argument list), :347-398 (proof checks).
  1. `scripts/lib/bubble_wrapped_tests.py`: `command(argv, job_folder) -> list[str]`, `guarded() -> bool` (kernel facts only: home read-only or absent, /proc/1/comm is bwrap, /proc/net/dev has only lo), `enter(argv)` (exec inside Bubblewrap or raise; refuse if still unguarded after enter). Empty root; read-only binds for /nix/store, /bin, /usr/bin, the checkout at its own path, the gate checkout, /var/tmp/dataclass-code-<uid>; private /proc, /dev, /tmp, /dev/shm, home; job folder writable; --clearenv with kept_environment; --unshare-pid --die-with-parent; --remount-ro /; MERGE_GATE_PARENT_PID=1 inside; no jobserver FIFO, no /dev/steve, no user bus.
  2. `config/bubble_wrapped_tests.conf`: keys bubblewrap, protected_folders, kept_environment (from phase 388's allow list). nate approved these names (List item 141); a further name needs nate again. `scripts/lib/direct_test_starts.py` identifies test starts for the shell hook and Python startup.
  3. No variable or flag turns the guard off. Absent Bubblewrap or a failed launch is a refusal.
  4. Gate: wrap both argument lists at merge_gate.py:1726-1729 with command(); the systemd scope prefix stays outside; SUITE_BOOTSTRAP starts with the gate interpreter and -I at :1094.
  5. module_run.py:684 and sitecustomize.py:220 call enter() (move the check before the return at :222; add test_*.py targets). coverage_overlap.py main calls enter().
  6. Proof module `scripts/lib/test_bubble_wrapped_tests.py`: the rows in bob's "Safety and the proof checks", plus phase 388's 7 leak checks and the COPIES_RUN_PID check.
  7. Hook rule in hooks/pre-tool-use-build-hold-guard.py (with build_hold/hold_enforcer.py if the parser lives there): deny a raw test start (python3 -m unittest, pytest, bash test_*.sh, node *proof*.mjs) that does not go through scripts/lib/py or bubble_wrapped_tests.py, and a test start in a checkout with no scripts/lib/bubble_wrapped_tests.py.
  8. No signal handlers, masks or dispositions; no lazy imports; tests read no /tune value.
- **Files:** worker 1: scripts/lib/bubble_wrapped_tests.py, scripts/lib/direct_test_starts.py, config/bubble_wrapped_tests.conf, scripts/production/merge_gate.py, scripts/test_times/module_run.py, scripts/lib/python_startup/sitecustomize.py, scripts/test_times/coverage_overlap.py and their test rows. Worker 2: scripts/lib/test_bubble_wrapped_tests.py, scripts/hooks/pre-tool-use-build-hold-guard.py, scripts/build_hold/hold_enforcer.py and their hook tests.
- **Workers:** 2 writers, no common file. Worker 2 codes against the bubble_wrapped_tests.py API in Spec 1.
- **Constraints from prior phases:** 383 is merged first; 355 renames merge_gate.py to gate.py (merge main before checkpoint). 388 merges no code (folded here). User test hold: write and review now; run tests only after natemerge releases units. NixOS entry for bubblewrap is asked of natedev; until then the config names the store path.
- **Acceptance gate:**
  1. The proof module passes behind the guard and fails with the guard removed (refusal row).
  2. One full natedev gate inside Bubblewrap; a failing module is fixed or reported with its reason; record the gate time with and without the guard and the cold bytecode cost (compileall pass if any loss).
  3. 20 repeated runs of the changed modules pass, TMPDIR=/tmp, 2 GB scope.
  4. basedpyright zero errors and warnings on changed files.

### Phase 393 — TERM stops a gate in a known time (no cleanup signal mask)  · status: todo

**Depends on:** none

Ordered after the red main repair and the guard repair (builds). It does not move the queue item 44dg.

#### Work Order

**Goal:** TERM always stops a merge gate and a queue place in a known time. No code blocks HUP, INT or TERM around cleanup.

**Why:** pid 101053 (merge_gate.py --tests-only) blocked TERM for 37 hours; nate needed kill -KILL. SigBlk 0x4003 is the set that `scripts/lib/cancellation.py` `defer_cleanup_signals()` blocks. The gate hung inside one such section. Candidates (not proved): `queue_place.py` `finish()` loops "while members" with no end bound; an admission call in `release` has no deadline.

**Spec:**
1. Delete `defer_cleanup_signals()` and `start_masked_thread()` from `scripts/lib/cancellation.py`. Remove every call. Callers on main a2d0e6eb6: merge_gate.py (SharedCPUSlot.release, SharedCPUPool.acquire), queue_place.py (:215, :378, :393, :495, :586), ci_cargo_front.py (:182), aws_trial.py (:292, :324, :435, :444, :516, :571), cloud_gate.py (:1014, :1446), gate_box.py (:306), admission_test_support.py (:446), test_merge_gate_suites_resources.py (:258), test_cancellation.py.
2. Each cleanup that the mask guarded is safe to run again after an interrupt at any line. Use the existing record-first pattern: write the durable record of the step before the step, and make each step a no-op when already done (a token already returned, a folder already removed, a record already gone). Recovery finishes a half-done cleanup.
3. Each wait in these paths has a deadline from existing config (reuse `config/build_admission.conf` `program_stop_seconds` or the gate deadline; add a key only if none fits, and name it in the reply). This covers `queue_place.py` `finish()` "while members" and the admission call in `release`. A deadline that passes returns an UNRESOLVED result that keeps the lease and the recovery record, as phase 392 does.
4. `CANCELLATION_SIGNALS` stays if detached_runs.py still needs it to reset dispositions in a child. The explicit UNBLOCK calls before exec (queue_place.py:207, merge_gate.py:131) stay only while an inherited mask can still reach them; say which.
5. Do not add a signal handler, mask or disposition anywhere. Do not touch staff.py, style_sync.py, cli_fixture.py. List every other mask on the gate path (module_run.py :600-680 included) in the reply with file:line and whether a wait inside it has a limit. Do not change them in this phase.
6. Tests: one test per changed path proves a hung cleanup ends on TERM in a known time. The test starts a real child process that hangs in the cleanup (a fixture wait that never ends), sends TERM, and asserts the child exits within the deadline plus a margin. Fixtures write their own config; no test reads a /tune value. Update tests that asserted the mask (test_cancellation.py, test_aws_trial.py:737, test_cloud_gate.py:2108, test_queue_place.py:1111-1123, :1607, test_merge_gate_suites_resources.py:141) to assert that no cancellation signal is blocked.

**Files:** scripts/lib/cancellation.py, scripts/lib/test_cancellation.py, scripts/production/merge_gate.py, scripts/production/test_merge_gate*.py, scripts/build_queue/queue_place.py (owner queue; claimed), scripts/build_queue/test_queue_place.py, scripts/build_queue/ci_cargo_front.py, scripts/build_queue/admission_test_support.py, scripts/aws_target/aws_trial.py, cloud_gate.py, gate_box.py and their tests.

**Workers:** 2 writers. impl8: lib, production and build_queue files (hub: cancellation.py). impl5: aws_target files and their tests, after impl8 removes the helpers (same branch; impl5 starts from impl8's first commit).

**Acceptance gate:** basedpyright zero errors and zero warnings on each changed file; git diff --check. After the test hold lifts: each changed module 20 times under load, then the full merge gate.

### Phase 394 — the review page test halves its AWS CPU  · status: done (main 2249fd1b98, tip 5e4ebf02c9)
**Depends on:** none

#### Work Order
- **Goal:** review_links/test_review_page.py uses half its gate CPU (rank 2: 97.1 CPU s median, 130 tests, 107.9 s wall; slowest test 18.7 s, a Firefox check) with every assertion kept.
- **Spec:**
  1. Test hold: read the code and write the change now. Measure after natemerge releases units: module_cost.py (`--tests 20 --commands 20`) on base f5eb6c184 and on the result, fresh TMPDIR, bytecode on.
  2. Cut the cost at its cause: repeated Firefox starts, page renders, server starts, Git calls and process starts become one shared fixture where tests only read it; fixed waits become events the test drives.
  3. Change review page production code only when the same cost also hits production runs.
  4. Tests read no /tune-changeable value; pin each config value the fixture reads. The shared Firefox window minimum (500 px) stays.
  5. If the floor is above half, report the floor and an architecture proposal.
- **Files:** `scripts/review_links/test_review_page.py` and its test support; review page production files only for a production cause.
- **Workers:** 1 writer. One test module.
  - impl: test_review_page.py and its support.
- **Constraints from prior phases:** AWS account blocked: measure locally. No test or profile makes load on purpose. Phase 350 pinned List and status fixture settings in review_links tests; keep its pins.
- **Acceptance gate:**
  1. Local module_cost.py CPU at most half of the base.
  2. 20 repeated runs pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 395 — the failed probe mark test halves its AWS CPU  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** mac_test/test_failed_probe_mark.py uses half its gate CPU (rank 21: 26.6 CPU s median, 21 tests, 26.3 s wall; slowest tests 4.9, 4.7 and 3.3 s) with every assertion kept.
- **Spec:**
  1. Test hold: read the code and write the change now. Measure after natemerge releases units: module_cost.py (`--tests 20 --commands 20`) on the base and on the result, fresh TMPDIR, bytecode on.
  2. Cut the cost at its cause: repeated mirror copies, shell probes, Git calls and process starts become one shared fixture where tests only read it; fixed waits become events the test drives.
  3. Change mac_test or build_targets production code only when the same cost also hits production runs.
  4. Tests read no /tune-changeable value; pin each config value the fixture reads. The test runs on the Mac too; no Linux-only entry or Mac skip.
  5. If the floor is above half, report the floor and an architecture proposal.
- **Files:** `scripts/mac_test/test_failed_probe_mark.py` and its test support; production files only for a production cause.
- **Workers:** 1 writer. One test module.
  - impl: test_failed_probe_mark.py and its support.
- **Constraints from prior phases:** AWS account blocked: measure locally. No test or profile makes load on purpose. Phase 382 changed the mac_test cleanup shim; keep its savings.
- **Acceptance gate:**
  1. Local module_cost.py CPU at most half of the base.
  2. 20 repeated runs pass, TMPDIR=/tmp, 2 GB scope.
  3. basedpyright zero errors and warnings on changed files.
  4. Full natedev gate passes (reds that also occur on base do not count).

### Phase 396 — the wait holder tests pass under load  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** scripts/direct/test_verify_wait_holder.py (VerifyTargetWaitHolderTests) passes under gate load. bb6 went red at 2e7145b7b: the holder list had only the first session (the NEXT_SESSION NamedHolder was missing), and VerifyHoldTools.runTest hit "synchronous fixture hang guard expired" in selectors.select. Runs took 640-1225 s against 58 s alone.
- **Spec:**
  1. Find each place where the test or its fixture (scripts/direct/verify_hold_wait_test_support.py) depends on time: a hang guard, a deadline, a poll, or an order of events that load can change.
  2. Make each wait end on the event the code gives (the second claim's record, a pipe, a FIFO, a reap). A hang guard stays only as a last limit far above any healthy run.
  3. Fix it in the test or fixture. Change verify code only when production has the same race.
  4. Tests read no /tune value. No signal handler, mask or disposition.
- **Files:** `scripts/direct/test_verify_wait_holder.py`, `scripts/direct/verify_hold_wait_test_support.py`; verify production files only for a production race.
- **Workers:** 1 writer.
- **Constraints from prior phases:** test hold until natemerge lifts it (about 23:55 EST): static work first. Builds ranks it after 355.
- **Acceptance gate:**
  1. 20 repeated runs pass under a load like the gate's, TMPDIR=/tmp, 2 GB scope.
  2. basedpyright zero errors and warnings on changed files.
  3. Full natedev gate passes (reds that also occur on base do not count).

### Phase 397 — the step-wait interrupt test passes under load  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** scripts/direct/test_verify_hold_signals.py test_interrupt_during_a_step_wait_records_seconds_and_removes_the_call passes under gate load. It hit its fixture hang guard in the sdlc restorepass gate. It passes alone on that tip and on main 10fd385ee. Phase 353 last changed it.
- **Spec:**
  1. Find each place where the test or its fixture depends on time: a hang guard, a deadline, a poll, or an order of events that load can change. Look first at `wait_for_call`, the step hold, and the TERM sent while the step waits.
  2. Make each wait end on the event the code gives (a record, a pipe, a FIFO, a reap). A hang guard stays only as a last limit far above any healthy run.
  3. Fix it in the test or fixture. Change verify code only when production has the same race; then report it before you edit.
  4. Tests read no /tune value. No new signal handler, mask or disposition.
- **Files:** `scripts/direct/test_verify_hold_signals.py` and its fixture support module; verify production files only for a production race.
- **Workers:** 1 writer.
- **Constraints from prior phases:** phase 396 made the wait holder tests wait on the new holder record; use the same event method. Builds ranks it after 355.
- **Acceptance gate:**
  1. 20 repeated runs pass under a load like the gate's, TMPDIR=/tmp, 2 GB scope.
  2. basedpyright zero errors and warnings on changed files.
  3. Full natedev gate passes (reds that also occur on base do not count).

### Phase 398 — the fixed cost of each gate module and the gate work outside the modules are measured  · status: done (no change; measure)

**As built:** no code change. Work outside the module rows: mean 214 CPU s for each full natedev gate (7 gates of 11-20 with a matched scope; range 146 to 325), not 750. Fixed cost of one module job: 0.17 CPU s (one empty module, 11-21); 840 launches are about 143 CPU s (estimate). Together about 357 CPU s, 5.5% of the 6,452 CPU s gate mean. Decision: no work on the fixed job cost; Phase 391 dropped. Result and proposal sent to builds with item 80 on 11-21.
**Depends on:** none

#### Work Order
- **Goal:** one architecture proposal with numbers: the CPU that each gate module pays before and after its tests (fixed cost), and the CPU that a full gate uses outside the module rows (about 750 CPU s of the 6,452 CPU s mean on 11-20). bob and builds accepted it under List item 80 (11-20 08:52); the module-by-module steps stop after 387, 394 and 395.
- **Spec:**
  1. Records first, no run: for each full natedev gate on 11-20, read the gate record. Give the total gate CPU, the sum of the module CPU, and the difference. Name each part of the difference that a record shows (supervisor, scopes, bytecode, setup, cleanup).
  2. Fixed cost: one module with one empty test, run the way the gate runs a module (module_run.py, the gate interpreter, sitecustomize, the scope). Then module_cost.py `--commands 20` on it and on 10 of the smallest real modules. Split the CPU by program: interpreter start, sitecustomize, imports, fixture setup, cleanup, supervisor.
  3. Outside the modules: one task_cpu.py trace of one full gate, or the 385 base trace if it is still on disk. Give the CPU of the gate supervisor, its polls (the 391 target) and each other program outside the module rows.
  4. Proposal: each change that removes a part of the fixed cost or of the outside work, with its CPU saved per gate run (measured or estimated, say which) and its cost in worker hours. Say whether 391 stays.
  5. Runs need natemerge's go and use the natest build-queue item. Fresh TMPDIR, bytecode on. No test or profile makes load on purpose. Change no repository file.
- **Files:** none (a report in the session folder).
- **Workers:** 1 writer (impl7): records step now; run steps after natemerge's go.
- **Constraints from prior phases:** 387, 394 and 395 are the last module-by-module steps. 391 waits for this result.
- **Acceptance gate:**
  1. Each number names its source run or record.
  2. The fixed cost times 840 modules plus the outside work, compared with the 6,452 CPU s gate mean.

### Phase 399 — each riser of the 11-16 to 11-19 rise has a cause  · status: done (no change)

**As built:** no code change. The report is `/session/natest/testcount/rise_report_399.md`. Mean CPU of a green AWS full gate rose 1,409 s (4,192 on 11-16 to 5,602 on 11-19). New modules: `copies/test_slot_order.py` (155.6 s, commits 2e49fd46c5 and bddbd51cf1), `review_links/test_list_page.py` (97.2, 9b2b208a45), `direct/test_verify_lint_repair_grant.py` (28.1, 891fa52702). Test file causes: `direct/test_verify_doc_checkout.py` (7.7 to 59.2, 0eeaf8919e and bddbd51cf1), `lib/test_models_registry.py` (8.1 to 26.1, 5bd2d6b09a), `worktree/test_worktrees.py` (11.2 to 27.6, 7f9f08a714). Source of another unit: statusline (2b7e107c94; one AWS gate after the Phase 365 repair gave 53.9 s), offload cleanup (aa09eeedf2), copies (bddbd51cf1). The broad rise has no cause: 798 common modules rose from 4,149 to 5,166 s, median ratio 1.135 on AWS and 1.407 on natedev. Module start explains about 19 s. No two AWS runs shared a box. A rise on both hosts points to code; Phase 407 measures it.

### Phase 400 — the List page test halves its AWS CPU  · status: todo
**Depends on:** none

#### Work Order

**Goal:** `review_links/test_list_page.py` uses half its AWS gate CPU with each main-path List behavior still checked, or has a floor result with its cause. Baseline: 97.2 CPU s median on 11-19 (measured, AWS; new on 11-17, commit 9b2b208a45). Predicted saving: about 49 CPU s per gate (computed, AWS).

**Spec:**
1. Measure first: `module_cost.py --tree <tree> --tests 20 --commands 20 review_links/test_list_page.py`, fresh TMPDIR on /tmp, bytecode on. Name the top commands and fixtures with their CPU share. The test rows are in `/session/natest/testcount/rise_report_399.md`.
2. Share one server and one browser for the module where the cases allow it (sdlc term 2). State each case that needs its own start, and why.
3. Keep one test for each main-path List behavior. Remove a browser case only when another case already proves the same behavior, for example the same check in Firefox and in Chrome (sdlc term 1).
4. Replace each fixed wait with the event that the page or the server gives.
5. Never copy a production decision into a fixture. Change no production file.
6. Write a map in the summary: each behavior, and the test that checks it after the phase. For each removed case, name the kept case that proves the same behavior.
7. If the floor is above half, report the floor, the operation that sets it and the measure conditions. Write the Floors row for the next file.

**Files:**
- `scripts/review_links/test_list_page.py` — shared starts and the removed duplicate cases

**Workers:** 1 writer. One module and its support; nothing splits.
- `impl` — all files.

**Constraints from prior phases:** sdlc gave the go on 2026-11-20 (owner: admin-console; it does not do the cut). admin-console has open edits in this file (keepplace and listadd, run B): the row merges after run B is on main, so merge main and resolve before the hash. Phase 350 pinned List and status fixture settings in review_links tests; keep them. Tests read no tunable config value. Tests run on the Mac too. One module run inside the writer pass is allowed; any other test run needs natemerge's go.

**Acceptance gate:** `module_cost.py` before and after shows CPU at half or less, labeled with its host, or the report gives a floor result; 20 repeated runs of the changed module and of each importer of changed support pass, TMPDIR=/tmp, under `systemd-run --user --scope -p MemoryMax=2G`, after natemerge's go; basedpyright gives zero errors and zero warnings on changed files; one blind review; the gate route that builds names for the merge passes. After the phase is merged to main, the director writes the AWS median in the next file when AWS has a full gate in the last 2 days.

### Phase 401 — the start cost of one verify.sh test is measured  · status: done (measure)

**As built:** measurement only, no code change (natedev, main `6401c0f801`, run `20261121T191825-1684979-25d4`). Result: "none does; the verify lane closes". The largest caller pair, `test_verify_mac_only.py` and `test_verify_mac_local.py`, makes 32 full `verify.sh` starts at about 4.9 CPU s per gate. All 54 tests in the ten modules passed. The floor row is in the next file.
**Depends on:** none

#### Work Order

**Goal:** one report splits the CPU of a verify.sh test into start cost and test work, and states whether one caller pair shows more than 10 CPU s per gate. Predicted saving: 0 CPU (measure). The result sets the target of Phase 402 or closes the verify lane.

**Spec:**
1. Read the Floors and Declined sections of `docs/plans/builds-natest-next.md` first. Do not propose startup reuse or a fork server.
2. Records first, no run. From `show.py module <folder>/<file>` for 10 verify modules, give module CPU, tests, and CPU for each test. Take the 3 one-test final-pass modules, 3 mac modules, 2 lint modules and 2 token modules.
3. After natemerge's go, run `module_cost.py --tree <tree> --tests 20 --commands 20` on the same 10 modules. Split the CPU of each test: Python fixture setup, each fake tool start, `bash verify.sh` up to its first step decision, the step, cleanup.
4. Measure the smallest start alone: one `verify.sh` call that stops at an argument refusal, 20 times, with the same fixture environment.
5. Count the full-script starts for each test in the mac, lint and token themes.
6. For each theme, name the starts that a direct call of the real function through `shell_test_support.shell_functions` can replace. Name the starts that only a real process path can prove.
7. The report must show more than 10 CPU s per gate in one caller pair, or the verify lane closes. State the pair, the two numbers and the host.
8. When the lane closes, write one line for the next file, and the director drops Phase 402 with that line.
9. When the lane stays open, give the target for the mac theme in CPU s, with the measure behind it.
10. Change no repository file.

**Files:**
- `docs/plans/builds-natest-next.md`, `scripts/direct/verify.sh`, `scripts/direct/test_verify*.py`, `scripts/lib/shell_test_support.py` — read only; no file changes, and the report goes in the session folder of this phase

**Workers:** 1 writer. Records step at once; run steps after natemerge's go.
- `impl` — the report.

**State:** none.

**Constraints from prior phases:** Verify tests on AWS: 1,452 CPU s in 147 modules. Recorded floors: "The tested verify harness changes are at a practical floor" (Phase 190). Phase 179 measured 496 full-script launches in 338 of 414 slow verify tests; at least 32 tests need the real process path. Phase 157 floor for `test_verify_mac_only.py`: 36 to 38 CPU s in AWS pairs. Past verify phases saved 0.4 to 11 s each; Phases 181 and 183 saved 1.37 s and 0.71 s, because the full entries held most of the cost. Declined: startup reuse (builds, 2026-11-12; reopen only above 10 CPU s per gate in a measured caller pair) and a preloaded Python fork server (builds, 2026-11-16). Use Phase 398's split of one module start if its report exists. The verify unit owns the verify files.

**Acceptance gate:** each number names its run or its record, with host; the report states one of two results: "one caller pair shows more than 10 CPU s per gate" with the pair, or "none does; the verify lane closes"; `git status` shows no changed file.

### Phase 402 — the verify mac theme reaches the target of Phase 401  · status: dropped

**As built:** dropped. Phase 401 found no caller pair above 10 CPU s per gate, so the verify lane closes (Floors row in the next file).
**Depends on:** Phase 401, Phase 386, Phase 390

#### Work Order

**Goal:** the mac theme of the verify.sh tests uses the AWS gate CPU that Phase 401 sets as target, with every assertion kept. Baseline: 323 s AWS (37 modules, 102 tests; measured medians, 11-19). Predicted saving: target set by Phase 401; no number before that measure.

**Spec:**
1. Take the route that the Phase 401 report names. Write its target into Goal before dispatch.
2. Route 1, start cost holds the CPU: a test of one decision calls the real verify function through `shell_test_support.shell_functions`. Each module keeps its full-entry tests for dispatch and argument wiring.
3. Route 2, test work holds the CPU: share one fixture start for each class where the tests only read it. Replace each timed wait with the event that the code gives.
4. Keep a full-entry test where the decision exists only in the dispatch branch. Never copy the decision into a fixture.
5. A missing callable boundary in `verify.sh` is a proposal to the verify unit through builds. Do not edit `verify.sh` in this phase.
6. Add no test function. Map each assertion to the test that checks it after the phase; put the map in the summary.
7. Measure with `module_cost.py` before and after, like the gate.

**Files:**
- `scripts/direct/test_verify_mac_*.py` — the cheaper start
- `scripts/direct/verify_mac_offload_test_support.py` — shared fixture start

**Workers:** 2 writers, split by module list: the first 19 mac modules by name, and the other 18.
- `impl` — the first 19 modules; hub: `scripts/direct/verify_mac_offload_test_support.py` (each mac module imports it)
- `test` — opens as impl; the other 18 modules

**Constraints from prior phases:** The verify unit owns these files: get its go through builds for each file before the edit. Phase 386 changes `provider()` in `verify_mac_offload_test_support.py`, and Phase 390 changes `test_verify_mac_only.py`; start from a tip that holds both. Floor for `test_verify_mac_only.py`: 36 to 38 CPU s (Phase 157). Do not propose startup reuse or a fork server. Tests run on the Mac too. No test run starts without natemerge's go.

**Acceptance gate:** the `module_cost.py` sum of the 37 modules is at the Phase 401 target or less, labeled with its host, or the report gives a floor result with its cause; 20 repeated runs of each changed module and of each importer of the support file pass, TMPDIR=/tmp, under `systemd-run --user --scope -p MemoryMax=2G`; basedpyright gives zero errors and zero warnings on changed files; one blind review; the gate route that builds names passes. After the phase is merged to main, the director writes the AWS sum in the next file when AWS has a full gate in the last 2 days.

### Phase 403 — sibling tests that share one costly start fold into one test  · status: done (no change)

**As built:** no code change (main 9f3459ec1b, 2026-11-21). A source read of the four groups found no read-only shared start, so Spec step 3 stops each fold. Gate cleanup: each signal case needs a fresh failed-gate process. Lint cache: each tool case changes its version and reads new cache results. SSH refusal: each case is a separate verify call that writes claim and attempt records. Unit status: each scenario uses its own registry or pane sequence, and the status command writes decisions to the fixture. No measurement ran. A later fold needs a group whose rows only read one costly start.
**Depends on:** none

#### Work Order

**Goal:** each named group of sibling tests is one parametrized test that pays its costly start one time, with every assertion kept. Predicted saving (computed, AWS): at most 18 CPU s per gate for `test_unit_status_decisions.py` (7 of 8 starts of 2.6 s). The other three groups have no number before step 1.

**Spec:**
1. Fold only groups that share one costly start. First groups:
   - `scripts/production/test_merge_gate_suites_signals.py:291-300` — four tests call `assert_gate_folder_removed` with "failure", "SIGTERM", "SIGHUP", "SIGINT" (module: 23.9 AWS s).
   - `scripts/direct/test_verify_lint_cache_versions.py:122-175` — one test for each tool: mend, rustfmt, clippy, taplo (module: 14.9 AWS s).
   - `scripts/direct/test_verify_ssh_targets.py:34-40` — three tests for a refusal at three points (module: 18.8 AWS s).
   - `scripts/production/test_unit_status_decisions.py` — 8 tests, 20.9 AWS s through one fixture.
2. Before each fold, measure the group with `module_cost.py --tests 20 --commands 20`. Name the start that the rows share.
3. Fold a group only when its rows read one start and do not change it. When each row needs its own start, leave the group and say so in the summary.
4. Use one test with a `subTest` table. The old test name is the row label. Build the shared start one time for the table.
5. Keep every assertion of every old test. Delete no case.
6. Write no new tool and no new test function.
7. Check 3 folded rows: break one line of the code under each row on a temporary copy, and see that row fail.

**Files:**
- `scripts/production/test_merge_gate_suites_signals.py`, `scripts/production/test_unit_status_decisions.py` — folds
- `scripts/direct/test_verify_lint_cache_versions.py`, `scripts/direct/test_verify_ssh_targets.py` — folds

**Workers:** 1 writer. Four small groups; nothing splits.
- `impl` — all files.

**Constraints from prior phases:** Each file's owner gives its go through builds before the edit: the verify unit for the two `direct` files, the owner that builds names for the two `production` files. A fold keeps every assertion. A fold saves CPU only when the rows share one start (value report). Tests read no tunable config value. No test run starts without natemerge's go.

**Acceptance gate:** each old test name is a row label in the new tables (compare the names before and after); the 3 broken-code checks of step 7 fail as stated; `module_cost.py` CPU of each changed module is not above its base, with both numbers and the host; 20 repeated runs of each changed module pass, TMPDIR=/tmp, under `systemd-run --user --scope -p MemoryMax=2G`; basedpyright gives zero errors and zero warnings on changed files; one blind review.

### Phase 404 — each dead-code candidate has its owner's answer  · status: done (no code change)

**As built:** 30 candidates on main 9f3459ec1b; every owner answered on 2026-11-21 (section "Dead-code answers" in `docs/plans/builds-natest-next.md`). Delete: 21 files in 9 owner groups. Keep: 8 (`roles_audit.py`, `worker_usage.py`, `phase_process.py`, `install_codex_agents.py`, `coverage_overlap.py`, and three style reader tools that the cargo-liner repository runs). The audit missed the cargo-liner callers; later audits read `~/rust/cargo-liner` as a root. Evidence: the session folder of this phase (`phases/404/evidence.md`).
**Depends on:** none

#### Work Order

**Goal:** each dead-code candidate has an evidence row and a recorded answer from its owner: delete, keep, or not yet. Predicted saving: 0 CPU (proposal and tracking). The answers set the list of Phase 405.

**Spec:**
1. This phase changes no code. Build the evidence table on present origin/main with an AST import graph and a text search of each file name.
2. Roots of the graph: `commands/`, `config/`, `settings.json`, shell scripts, `/etc/nixos`, `~/.config/systemd/user`, `~/.codex/hooks.json`, and other repositories that run `scripts.*` modules (`~/rust/cargo-liner`: its tests and generated files call three style tools; cargo-liner, 2026-11-21). `docs/plans` and `docs/as-built` are not roots.
3. Group 1 (folders report: 164 tests, 60.6 CPU s): `style/selection_capture.py`, `style/refill_measure.py`, `direct/demo_refusals.sh`, `production/unit_run.py`, `style/order_waste.py`, `style/style_reader_tables.py`, `style/style_reader_oracle.py`, `style/style_reader_parity.py`, `direct/phase_process.py`, `production/roles_audit.py`.
4. Group 2 (size report tier A, 5,337 lines): `lib/session_move.py` (changed 2026-11-19; ask first), `whoami/profile_notes_pass.py`, `whoami/worker_usage.py`, `usage/compaction_replay.py`, `lint/gate_folders_delete.py`, `agents/pane_restore.py` with `hooks/session-end-pane-record.py`, `mac_test/loopback_proof.py`, `lint/package_imports.py`, `statusline/statusline_rows.py`, `aws_target/terminal_table.py`.
5. Group 2, tier B (2,957 lines, low to medium confidence): `mac_test/mac_gate.py`, `nix_env/heal.py`, `berth/work_order.py`, `test_times/coverage_overlap.py`, `accounts/pane_moves.py`, `message/repeats.py`, `history/routed.py`, `message/install_codex_agents.py`.
6. Group 3, trials and one-time tools: `aws_target/gpu_size_trial.py`, `gpu_trial_wrapper.py`, `aws_trial.py`, `gate_probe.py`, `measurement.py` (`deploy.py` imports three of them), `buildlog/width_trial.py` (`lint/invoke.sh` calls it), `model_study/`, `issue_score/experiment.py`.
7. Group 4, the style bulk batch path: `style/crate_run.py`, `style/bulk_run.py`, `style/bulk_constants.py`, most of `style/bulk_rename.py`. Keep `bulk_rename.cargo_output`; `style_plan.py` uses it. The style owner must answer.
8. For each row give: lines, test files, tests, the median CPU of its test modules with host, the evidence, and one question.
9. Send the rows to builds for routing to each owner. Record only the owner's own answer, with its date and who gave it.
10. `test_times/coverage_overlap.py` is natest's file. Decide it in this phase and state the reason.

**Files:**
- `docs/plans/builds-natest-next.md` — new section "Dead-code answers"; the evidence table goes in the session folder of this phase

**Workers:** 1 writer. One graph, one table, one set of questions.
- `impl` — the table, the question texts and the new section.

**State:** the section "Dead-code answers" in `docs/plans/builds-natest-next.md`.

**Constraints from prior phases:** The pilot scripts `size_graph.py`, `size_reach.py` and `folders_dead.py` are in the evidence folder of instantiation step 5; read them, do not copy them into the repository. Totals from the reports (size report rows 3, 4, 7, 8): about 19,700 source lines, 24,000 test lines and 1,005 tests.

**Acceptance gate:** each candidate has a row with evidence and one question; each sent question has its send result line; each answer in the next file names who gave it and the date; no code file changed.

### Phase 405 — dead code with a "delete" answer is deleted with its tests  · status: todo
**Depends on:** Phase 404

#### Work Order

**Goal:** each file that its owner answered "delete" in Phase 404 is gone from main with its tests, test support and config keys. Predicted saving: at most 60.6 CPU s per gate for group 1 (measured medians, folders report, natedev). At most 83.0 AWS CPU s more if the style owner answers "delete" for `style/test_crate_run.py` (49.3) and `style/test_bulk_run.py` (33.7) (measured medians, AWS, 11-19).

**Spec:**
1. Take only the rows with a recorded "delete" answer in the section "Dead-code answers". Make one commit for each owner group.
2. Delete the source file, its `test_*.py` files, and each support file that has no other importer.
3. Delete its config keys and their `config/README.md` lines. Before each key delete, grep every reader of the key and show that none remains.
4. Correct each as-built doc line that names a deleted file, in the same commit.
5. Where a kept file imports a deleted one (`deploy.py` imports `aws_trial` and `gate_probe`; `lint/invoke.sh` calls `width_trial.py`), remove the call only with that owner's answer. Without the answer, keep the file and say so.
6. Delete a test only together with the dead code it tests.
7. Summary: each deleted test file with the reason "code deleted".

**Files:**
- `scripts/` — the files of the "delete" rows; the director writes the list here at dispatch
- `config/*.conf`, `config/README.md`, `docs/as-built/*.md` — the lines that name them

**Workers:** 2 writers, split by folder group so that no file is common.
- `impl` — the style, direct and production rows; hub: `config/README.md` (each key delete edits it)
- `test` — opens as impl; the rows of the other folders

**State:** file deletes; config key deletes.

**Constraints from prior phases:** Phase 404 holds the answers; an answer of "keep" or "not yet" is final for this phase. For a merge that deletes code, ask builds for a full gate (rule 10): a delete on 11-12 with touched tests only broke 10 modules on main. A deleted config key goes to builds for the showrunner's go first. No test run starts without natemerge's go.

**Acceptance gate:** a grep of each deleted name on the tree finds no reader; the full gate that builds runs for the merge passes on the tip; basedpyright gives zero errors and zero warnings on changed files; one blind review. After the phase is merged to main, the director writes the CPU of the removed modules, with host, in the next file.

### Phase 406 — an AWS merge gate runs the affected modules, and one full gate runs each night  · status: dropped (user 2026-11-21: "i want merge to do a test all"; the merge gate keeps the full suite; branch natest-affected406 is not merged)
**Depends on:** none

#### Work Order

**Goal:** an AWS merge gate runs only the modules that the change affects, and one full gate runs each night. Predicted saving (AWS launch log, 11-13 to 11-19): 0.9 to 1.3 wall minutes of a 7.3 minute box run for each AWS gate, and about 10 USD each month.

**Spec:**
1. Start from a tip that holds Phase 355 (the gate code is `scripts/production/gate.py` there). Find each current line with `git grep`.
2. Today a not-shared machine sets `FullSuite("whole machine")`, `scripts/aws_target/gate_box.py` records 'cloud gate', and the box has no certified base (`affected_modules.py`, "no certified base").
3. natedev selects the affected modules against its certified base with `affected_modules.py`. Use the selection that the shared path already uses; write no second selector.
4. The gate request to the box carries the module list. The box runs that list and records the selection reason and the module count in its `gate_run` record.
5. When natedev has no certified base, or the selector returns the full suite, the box runs the full suite as today.
6. One full gate runs each night on the tip of main. First find the nightly job that exists (`git grep -n nightly scripts config`); add the full gate to it and write no second scheduler.
7. A red nightly full gate uses the existing nightly red route, so that it gets an assignee. The summary states how the nightly gate starts and where its red goes; the director sends this to builds before the hash.
8. A nightly red in a module that no merge gate of that day selected is written to the record with the list of merges of that day.
9. Each new tunable (the nightly time, any limit) is a key in config, read at use. Tests write a fixture config.
10. Tests: one test that a request with a module list runs only that list on the box; one that no certified base gives the full suite; one that the nightly job starts a full gate; one that a nightly red reaches the red route. Use the gate's fixture; start no real box.

**Files:**
- `scripts/production/gate.py`, `scripts/production/affected_modules.py` — selection for a not-shared machine
- `scripts/aws_target/gate_box.py`, `scripts/aws_target/cloud_gate.py` — the request field and the box run (aws reviews this side)
- `scripts/production/`, `config/` — the nightly job file that step 6 finds, its config, and the test files
- `docs/as-built/` — the lines that say each merge gate is full

**Workers:** 2 writers, split by folder.
- `impl` — `scripts/production` and the nightly job; hub: the request record type
- `test` — opens as impl; `scripts/aws_target`

**Constraints from prior phases:** builds made natest the owner on 2026-11-20, because Phase 355 renames the gate code and one owner keeps the order. The user approved the change and its risk on 2026-11-20: a defect outside the selected modules reaches main, and the nightly gate finds it. The change is merged to main only after Phase 355 is on main. The box result reader merges before the writer: natedev reads with main and the box writes with candidate code, so keep the record readable by both. aws reviews the `gate_box.py` and `cloud_gate.py` side before the hash. No test run starts without natemerge's go.

**Acceptance gate:** the four tests pass in 20 repeated runs with each importer of changed code, TMPDIR=/tmp, under `systemd-run --user --scope -p MemoryMax=2G`; basedpyright gives zero errors and zero warnings on changed files; one blind review and the aws review have no open finding; the full gate that builds runs for the merge passes. After the phase is merged to main, the director writes in the next file the mean modules for each AWS merge gate and the count of nightly reds that no merge gate selected.

### Phase 407 — the broad CPU rise in unchanged modules has a measured cause  · status: done (no change; measure)

**As built:** no code change. Six unchanged modules, tree e7670cf8d7 to b576bf26b5 on natedev: 15.9 to 19.3 CPU s (+21%), with the same process starts and execs. The rise is in Python programs: module_run.py 0.08 to 0.12 for each module; update_registration.py 0.96 to 2.33 and 0.24 to 0.73; python3 -c 3.09 to 3.97. The run does not isolate one commit. Candidates: 70e6c54344 (changed python_startup/sitecustomize.py and module_run.py), 51a28f5e8c (module_run.py), 6fc8f9c49c (Review imports in update_registration.py). Phase 412 measures the Python start cost.
**Depends on:** none

#### Work Order

**Goal:** one report names the code change that made unchanged modules use more CPU from 11-16 to 11-19, or shows that none did. Predicted saving: 0 CPU in this phase (measure). The broad rise is about 1,018 CPU s for each AWS full gate (measured, AWS: 798 common modules, 4,149 to 5,166 s).

**Spec:**
1. Read `/session/natest/testcount/rise_report_399.md`, sections 3 and 7. Section 7 holds the run commands.
2. Take 6 modules whose test files and source did not change in the window and whose AWS median rose more than 20%: 3 that start many shell processes and 3 that start none.
3. Run each with `module_cost.py --tests 20 --commands 20` on the tree of the last 11-16 gate and on the tree of the last 11-19 gate, in private clones, fresh TMPDIR on /tmp, bytecode on.
4. Compare for each module: CPU, process starts, execs, and CPU for each command group. Name the command group that holds the rise.
5. When a group holds the rise, find the commit with `git log` between the two trees on the files that the group runs. Candidates from Phase 399: 51a28f5e8c and 70e6c54344 (runner folders from the leased allocator), and shell start files.
6. When natedev shows no rise between the two trees, state that the cause is outside the tree (box image, kernel, load) and list what the records can and cannot show.
7. Change no repository file.

**Files:**
- `scripts/test_times/module_cost.py`, `scripts/test_times/module_run.py` — read and run only; no file changes, and the report goes in the session folder of this phase

**Workers:** 1 writer. One measure; nothing splits.
- `impl` — the runs and the report.

**State:** none.

**Constraints from prior phases:** Phase 399 ruled out a fixed module start cost (about 19 s of the rise) and shared boxes on AWS. The runs need natemerge's go, the unit's one build-queue item, and `systemd-run --user --scope -p MemoryMax=2G`. Never give a natedev number as an AWS number.

**Acceptance gate:** the report gives both numbers for each of the 6 modules with host and tree; it names one commit with the command group that holds the rise, or states "no rise between the trees on natedev" with the numbers; `git status` shows no changed file.

### Phase 408 — the lint repair grant test halves its AWS CPU  · status: done (no change; floor)

**As built:** no code change. The module is at its floor: 29.1 CPU s on natedev (base e332b0e70b). The trial (commit 558f820cd2, not merged) moved three grant rejection cases to direct lint function calls and saved 2.2 CPU s (7.7%). The blind review found that the direct call skips rustfmt and the Taplo check, so the exit status assertion proved less. The trial also named 19 internal functions of `verify.sh` in the fixture. Ruling: 2.2 s does not pay for less coverage and that coupling; the trial is dropped. The Floors row is in the next file. The cost is in production starts: the verify helper and the admission clients (13.9 CPU s) and the module runner (6.6).

**Depends on:** none

#### Work Order

**Goal:** `direct/test_verify_lint_repair_grant.py` uses half its AWS gate CPU with every assertion kept, or has a floor result with its cause. Baseline: 28.1 CPU s median on 11-19 (measured, AWS; new module, commit 891fa52702). Predicted saving: about 14 CPU s per gate (computed, AWS).

**Spec:**
1. Measure first with `module_cost.py --tree <tree> --tests 20 --commands 20 direct/test_verify_lint_repair_grant.py`. Name the top commands and fixtures with their CPU share.
2. Cut the cost at its cause: repeated full-script starts, Git setup, fixed waits. Call the real verify function through `shell_test_support.shell_functions` where the decision is in a function.
3. Keep every assertion. Keep a full-entry test where the decision exists only in the dispatch branch. Never copy a production decision into a fixture.
4. Add no test function. Map each assertion to the test that checks it after the phase; put the map in the summary.
5. If the floor is above half, report the floor and its cause, and write the Floors row for the next file.

**Files:**
- `scripts/direct/test_verify_lint_repair_grant.py` — the cheaper start

**Workers:** 1 writer. One module; nothing splits.
- `impl` — the file.

**Constraints from prior phases:** builds routed this cut to natest on 2026-11-20 (the file came from the queue item 44bk; builds tells queue). The Lane B limits apply: read the Floors and Declined sections of the next file first; do not propose startup reuse or a fork server. Tests run on the Mac too. One module run inside the writer pass is allowed; any other test run needs natemerge's go.

**Acceptance gate:** `module_cost.py` before and after shows CPU at half or less, labeled with its host, or the report gives a floor result; 20 repeated runs of the changed module pass, TMPDIR=/tmp, under `systemd-run --user --scope -p MemoryMax=2G`, after natemerge's go; basedpyright gives zero errors and zero warnings on the changed file; one blind review.


### Phase 409 — a rerun or bisect step stops a hanging module after a short limit  · status: todo
**Depends on:** none

#### Work Order

**Goal:** a rerun step or a bisect step of the merge gate stops a module that hangs after a limit made from that module's measured time, not after 1800 s. On 2026-11-20 one hanging test cost 30 minutes in each bisect step of batch bb13 (natemerge's finding, assigned by builds). The slowest measured module takes 387 s.

**Spec:**
1. Find each path where a rerun step or a bisect step runs named gate modules: `run_named_modules` in `scripts/production/merge_gate.py`, the memory-stop rerun in `run_suites`, and the red-step rerun and `bisect_red_batch` calls in `scripts/production/merge_checkpoint.py` through `checkpoint_gate.narrowed` and `checkpoint_gate.run_test_steps`. State each path in the summary.
2. For these paths, each module gets its own limit: `max(rerun.module_time_floor_seconds, rerun.module_time_factor × median wall time of the passing runs of that module on the same vCPU count)`. Read the medians with the query that `gate_record.history_time_limit` already uses; share that code, do not copy it.
3. A module with no passing record keeps `DEFAULT_MODULE_TIME_LIMIT_S`. A full gate run and a nightly run keep `DEFAULT_MODULE_TIME_LIMIT_S`. An explicit `--module-time-limit-s` argument still sets the limit for every module.
4. Add two keys to `config/merge_gate.conf` with their range comments: `rerun.module_time_factor=3.0` (number, range 1..) and `rerun.module_time_floor_seconds=120` (whole, 1..). Read them through `conf.read("merge_gate")`. No number of the two is in code.
5. The kill text names the limit and its source: the factor and the median, or the floor.
6. Model the limit as a type: a per-module limit that is one of measured, floor or default. Do not pass a bare optional float.
7. Tests: table rows in the existing merge gate suite tests. Rows: a module with history gets factor × median; a short module gets the floor; a module with no history gets the default; a full run keeps the default; a hanging module in a named-module run is stopped at its limit (use a fixture config with a small floor and a fixture module that sleeps; the test reads no live config value). Each test fails without the change.

**Files:**
- `scripts/production/merge_gate.py` — the per-module limit for named-module runs
- `scripts/production/merge_checkpoint.py` — the rerun and bisect calls, only if they need a change
- `scripts/production/checkpoint_gate.py` — the narrowed step, only if it needs a change
- `scripts/test_times/gate_record.py` — the shared module median read
- `config/merge_gate.conf` — the two keys
- `scripts/production/test_merge_gate_suites_reruns.py` — the table rows
- `scripts/test_times/test_gate_record.py` — rows for the shared read, if it moves

**Workers:** 1 writer. The files depend on one another; nothing splits.
- `impl` — all files.

**State:** none. The change reads the gate index and writes no record.

**Constraints from prior phases:** the base is main. Phase 355 renames `merge_gate.py` to `gate.py`; it follows this change by rename at its next merge of main. The report unit's branch `builds-report-jobnames` changes one line in the merge gate test files; keep edits away from the first lines of those files. Tests read no tunable config value. Tests run on the Mac too. Focused modules inside the writer pass are allowed; any other test run needs natemerge's go.

**Acceptance gate:** basedpyright gives zero errors and zero warnings on changed files; the changed test modules pass; 20 repeated runs of each changed test module pass after natemerge's go; one blind review; the gate route that builds names for the merge passes.

### Phase 410 — a named module run on the AWS box or the Mac gets the short limit  · status: todo
**Depends on:** Phase 409

#### Work Order

**Goal:** a rerun step or a bisect step that the cloud route or the Mac route runs stops a hanging module after the Phase 409 limit, not after 1800 s. Phase 409 gives the limit only to runs on natedev.

**Spec:**
1. State where a named module run goes when the cloud route is on: `merge_gate.py` near the `cloud.route` call, `scripts/aws_target/gate_box.py` and `scripts/mac_test/mac_gate.py`.
2. The box and the Mac have no gate index. natedev makes the per-module limits with `read_rerun_module_time_limits` and sends them in the request. The key is the vCPU count of the machine that runs the modules.
3. The box and the Mac read the limits when the request has them. A request without them keeps `module_time_limit_s`. The reader merges to main before the writer, because the box runs the candidate code and natedev runs main.
4. A module with no limit in the request keeps `module_time_limit_s`. A full gate run sends no per-module limits.
5. Tests: table rows in the existing request and box tests. Rows: a request with limits stops a hanging fixture module at its limit; a request without limits keeps the old limit; an old reader accepts a new request.

**Files:**
- `scripts/production/merge_gate.py` — the request for the cloud route
- `scripts/aws_target/cloud_gate.py` — the request field
- `scripts/aws_target/gate_box.py` — the reader on the box
- `scripts/mac_test/mac_gate.py` — the reader on the Mac
- `scripts/aws_target/test_gate_box.py` — the reader rows; the other test modules of these files as the writer finds them

**Workers:** 2 writers. The split is reader and writer.
- `impl` — `gate_box.py`, `mac_gate.py` and their tests (the reader commit).
- `test` opens as impl — `merge_gate.py`, `cloud_gate.py` and their tests (the writer commit). hub: `cloud_gate.py`.

**State:** one new optional request field. No stored record changes.

**Constraints from prior phases:** Phase 409 made `ModuleTimeLimit`, `read_rerun_module_time_limits` and the two keys `rerun.module_time_factor` and `rerun.module_time_floor_seconds`. Phase 355 renames `merge_gate.py` to `gate.py`. Phase 406 is held and also adds request fields; merge-tree against `natest-affected406` before the hash.

**Acceptance gate:** basedpyright gives zero errors and zero warnings on changed files; the changed test modules pass; one blind review; the reader hash goes to builds before the writer hash.

### Phase 411 — a merge batch runs the tests its rows affect before the full run  · status: todo
**Depends on:** Phase 409

#### Work Order

**Goal:** a merge batch finds a red row in minutes. On 2026-11-20 four red rows (44dz, 178, 45e, 45g) each cost about 1 h of full run. Order from builds (proposal of bob, with the support of natemerge).

**Spec:**
1. Design note first (read only): the step list in `scripts/production/checkpoint_gate.py`, the batch flow in `scripts/production/merge_checkpoint.py`, and the affected-module map (`select_affected` and `select_targeted_modules` in `scripts/production/merge_gate.py`, `scan_roots` in `config/merge_gate.conf`). The note states where the new step goes, how a red row leaves, and each gap of the map.
2. Before the full test step of a batch, a new step runs the test modules that the rows of the batch affect. It uses the existing map; it copies no selection code.
3. A row that is red in this step leaves the batch through the existing red-row path. The full test step then runs once on the tree that passed.
4. The map gives the tests for doc rows and staff rows. On 2026-11-20 it missed `test_staff_accessors` for a staff row. A row with no mapped test adds no module; the full step still covers it.
5. The new step is a filter, not a proof. The full step stays the only step that lets a batch merge. Nothing weakens it.
6. Modules in the new step use the Phase 409 module limits for named runs.
7. Tests: table rows in the existing checkpoint tests. Rows: a red row leaves before the full step and the full step runs once; a batch with all rows green runs the new step and then the full step; a batch with no affected module skips the new step; a staff row and a doc row select their tests.

**Files:**
- `scripts/production/checkpoint_gate.py` — the step list and the new step
- `scripts/production/merge_checkpoint.py` — the batch flow
- `scripts/production/merge_gate.py` — the map, only where it has a gap
- `config/merge_gate.conf` — map rows, only where the map has a gap
- `scripts/production/test_merge_checkpoint_rerun.py` — table rows; the other checkpoint test modules as the design note names them

**Workers:** 2 writers after the design note. The split is the step and the map.
- `impl` — `checkpoint_gate.py`, `merge_checkpoint.py` and their tests. hub: `checkpoint_gate.py`.
- `test` opens as impl — the map gaps in `merge_gate.py`, `config/merge_gate.conf` and their tests.

**State:** none new, unless the design note shows that the batch record must name the new step.

**Constraints from prior phases:** Phase 409 changed `only_tests` and the module limits; the base is main after 409. Phase 355 renames `merge_gate.py` to `gate.py`; merge-tree against the 355 tip before the hash. Phase 406 (held) sends an affected selection to the AWS gate; this phase does not depend on it and changes no AWS request. natest changes no process doc. Tests read no tunable config value.

**Acceptance gate:** basedpyright gives zero errors and zero warnings on changed files; the changed test modules pass; one blind review; 20 repeated runs of each changed test module after natemerge's go; the gate route that builds names for the merge passes.

### Phase 412 — the CPU cost of one Python start in a gate has a measured cause  · status: done (no change; measure)

**As built:** no code change. One Python start costs 19.7, 19.7 and 19.6 CPU ms on e7670cf8d7, b576bf26b5 and main 262952c406 (natedev, 200 starts): the start is not the cause of the rise. An empty gate job rose from 120 to 151 CPU ms: 51a28f5e8c adds 11 ms and 70e6c54344 adds 24 ms (leased folders in module_run.py), about 29 CPU s for each gate. One gate starts about 33,800 Python processes (estimate from 20 module traces): about 660 CPU s of bare starts. The repository start hook costs 5 CPU ms for each start. Sent to builds on 11-21 with the proposal: trace the started programs of one gate; Phase 413.
**Depends on:** none

#### Work Order
- **Goal:** one report gives the CPU of one Python process start with the gate environment on tree e7670cf8d7 and on current main, and names the code that added cost. Predicted saving: 0 CPU in this phase (measure). The target is the broad rise of about 1,018 CPU s for each AWS full gate (measured, AWS, Phase 399).
- **Spec:**
  1. In private clones of the two trees, start `python3 -c pass` 200 times with the gate interpreter and the gate environment (sitecustomize from `scripts/lib/python_startup`). Record user plus system CPU for each tree. Fresh TMPDIR on /tmp, bytecode on.
  2. Repeat with `python3 -I -c pass` to give the cost without sitecustomize.
  3. When the tip costs more, use `python3 -X importtime` and a bisect over the commits that changed `scripts/lib/python_startup/` to name the commit and the lines.
  4. Count the Python starts of one full gate from one task_cpu.py trace or from the per-module process counts of module_cost.py on 20 modules. Give the cost times the count.
  5. Proposal to builds: the repair, its CPU saved for each gate, its owner (devtools if 70e6c54344 is the cause). Change no repository file.
- **Files:** none (a report in the session folder).
- **Workers:** 1 writer.
  - impl: all steps; nothing splits.
- **Constraints from prior phases:** Phase 407 found the rise in Python programs with no change in process starts. Runs of test modules need natemerge's go; step 1 to 3 run no test module.
- **Acceptance gate:**
  1. Each number names its tree and its command.
  2. The report says which part of the 407 rise the start cost explains.

### Phase 413 — the repository Python start hook has a measured cost for each part  · status: done (no change; measure)

**As built:** no code change. The hook adds 4.42 CPU ms for each Python start (natedev, main 262952c406, 200 starts). `from typing import cast` at its two call sites is 2.85 ms; the chained hook lookup is 1.08 ms; the rest is under 0.5 ms each. Phase 415 removes the runtime casts. A separate start entry for confirmed checkouts reaches 0.37 ms but can break external hooks, coverage and Mac Python: not planned.
**Depends on:** none

#### Work Order
- **Goal:** one report gives the CPU of each part of `scripts/lib/python_startup/sitecustomize.py` at one Python start, and a repair that brings the hook under 1 CPU ms. Baseline: about 5 CPU ms for each start, about 165 CPU s for each full gate (estimate: 33,800 starts, Phase 412). Predicted saving: 0 CPU in this phase (measure and proposal).
- **Spec:**
  1. Read the hook and each module it imports. Name each part: imports, the fixture file tuple, the dataclass code cache, environment reads, file reads.
  2. Measure each part: 200 starts of `python3 -c pass` with the gate environment, with the full hook and with each part removed in a private clone of main. Use `-X importtime` for the imports. Fresh TMPDIR on /tmp, bytecode on, 2 GiB scope.
  3. Say which parts each Python start needs and which only a test runner or a named program needs.
  4. Proposal: the repair with its CPU for each start after it, its owner, and its risk. Change no repository file. Run no test module.
- **Files:** none (a report in the session folder).
- **Workers:** 1 writer.
  - impl: all steps; nothing splits.
- **Constraints from prior phases:** Phase 412: the start cost is equal on old and new trees; the Nix interpreter keeps its own installed hook under `-I`.
- **Acceptance gate:**
  1. Each number names its command and tree.
  2. The parts add up to the measured hook cost within 0.5 ms.

### Phase 414 — the programs that the tests of one gate start are ranked by CPU  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** one list of each program that the tests of a full gate start, with its starts and its CPU, from one normal gate run. Baseline: about 33,800 Python starts and 660 CPU s of bare starts for each gate (estimate, Phase 412). Predicted saving: 0 CPU in this phase (measure); the list selects the repairs.
- **Spec:**
  1. Step 1, design only, no gate: find a method that reads process exit records from outside the gate processes and does not attach to them (for example kernel process accounting, taskstats exit records, an eBPF exit probe, or the cgroup of each job plus /proc reads). `task_cpu.py` uses ptrace and is not allowed on a merge gate. Say what each method needs (root, a kernel option, a package) and whether natedev has it.
  2. Measure the method's cost on `python3 -c pass` loops and on the Phase 412 empty runner: CPU of the reader, and the change in CPU and wall time of the measured commands. Run no test module.
  3. Give the exact command for a full gate, what it can cost the run, and how it fails safe (the reader stops; the gate continues).
  4. natemerge picks the gate run. bob's condition: no extra run; natemerge decides after it reads the cost.
  5. From the records: a table of program (script or module name), starts, CPU s, and the test modules that start it most. Proposal for the top programs: the test calls the function in the test process, or the program imports only what its command needs. No lazy imports.
- **Files:** none in steps 1 to 4 (a report in the session folder).
- **Workers:** 1 writer.
  - impl: all steps; nothing splits.
- **Constraints from prior phases:** Phase 412: the Python start cost is equal on old and new trees; the rise is in what started programs import. B (update_registration.py imports, owner sdlc) waits for this list.
- **Acceptance gate:**
  1. The reader's measured cost is stated before any gate carries it.
  2. The table's CPU total is compared with the gate record's module CPU.

### Phase 415 — the Python start hook does not import typing  · status: done (main 3cd7ff76e3)
**Depends on:** Phase 355

#### Work Order
- **Goal:** `scripts/lib/python_startup/sitecustomize.py` imports no `typing` at run time, so each Python start in the repository uses about 2.85 CPU ms less. Predicted saving: about 96 CPU s for each full gate (computed: 2.85 ms times 33,800 starts, natedev estimate), and the same cut for each Python start outside the gate.
- **Spec:**
  1. Remove the two `from typing import cast` imports (lines 264 and 283 on main 262952c406) and their `cast` calls. Give the two values their types without a run-time import: an annotated local with an `isinstance` or `callable` narrowing that is already true for the value, or a `TYPE_CHECKING` block at module scope. Add no line-level type ignore unless no typed form exists; then give the cause.
  2. Change no hook behavior and remove no check (condition from bob, 11-21). If the saving needs either, stop and report.
  3. Proof row, failing first: a test starts `python3 -c "import sys; print('typing' in sys.modules)"` with the repository hook and expects `False`. Put it in the existing test module for the hook.
  4. Measure 200 starts before and after with the Phase 413 probe; give CPU ms for each.
- **Files:** `scripts/lib/python_startup/sitecustomize.py`; the hook's existing test module.
- **Workers:** 1 writer.
  - impl: all; nothing splits.
- **Constraints from prior phases:** Phase 355 changes this file: the branch starts at the 355 tip a85f760649 and its hash goes to builds after 355 is on main. Phase 413 holds the probe in /tmp/tmp.g47POH4T8s.
- **Acceptance gate:**
  1. The proof row fails on the base and passes on the fix.
  2. The hook's test module passes; basedpyright zero errors and warnings on changed files.
  3. Measured CPU ms for each start before and after.

### Phase 416 — the gate has no integrate form  · status: todo
**Depends on:** Phase 355

#### Work Order
- **Goal:** The gate code has no integrate entry point. The user approved the removal on 11-21 through bob: "remove integrate form". No check goes away.
- **Spec:**
  1. Remove the old merge entry point of `scripts/production/gate.py` (the Phase 355 name of `merge_gate.py`) and each private helper that only it calls. Ask devtools for its note first; it names the lines.
  2. Remove the classifier at `scripts/production/build_steps.py:297` (line on main before 355) and the three text keys `names.integrate`, `about.integrate` and `changes.integrate` in `config/build_steps.conf`. The user go covers these key deletions.
  3. Remove the merge cases in the `test_gate*.py` modules, the case at `scripts/build_queue/test_memory_feed.py:647` and the case at `memory_page_proof.mjs:2709`.
  4. Keep `--promote-only`, test all and the recovery of existing records. A saved record with the integrate step stays readable.
  5. Correct `docs/as-built/merge-gate-and-test-speed.md:313` in the same commit.
  6. Before the removal, prove with a search that no caller starts the integrate form: scripts, commands, config, units and timers.
- **Files:** `scripts/production/gate.py`; `scripts/production/build_steps.py`; `config/build_steps.conf`; the `scripts/production/test_gate*.py` modules; `scripts/build_queue/test_memory_feed.py`; `memory_page_proof.mjs`; `docs/as-built/merge-gate-and-test-speed.md`.
- **Workers:** 1 writer + 1 tester.
  - impl: `gate.py`, `build_steps.py`, `config/build_steps.conf`, the as-built doc.
  - test: the test modules and `memory_page_proof.mjs`.
- **Constraints from prior phases:** Phase 355 renames the gate files; the branch starts at main after 355 is there. Phase 355 keeps `merge_gate.py` as a compatibility entry point; this phase does not remove it.
- **Acceptance gate:**
  1. The search of item 6 finds no caller.
  2. Each changed test module passes; a test proves a saved integrate record stays readable.
  3. basedpyright zero errors and warnings on changed files.
  4. A deletion change runs the full gate at the merge.

### Phase 417 — a failed merge batch has one path: each row goes back to its requester  · status: done (main fe0ddb5f46)
**Depends on:** Phase 355

#### Work Order
- **Goal:** `merge_checkpoint.py` has one failure path. User rule, 11-21 through bob: "if a merge fails - it gets sent back to the requester to fix and the next thing in line should proceed". This phase runs before Phase 416.
- **Spec:**
  1. The first stop ends the batch: a red full gate, or a merge conflict with main. No probe, no retry and no single-match case.
  2. Each row goes back to its requester with its report: the red steps, and whether the tests of that row include a red step.
  3. The next item in the line proceeds.
  4. Remove `bisect_red_batch`, the row-matching block in `retest`, the retry loop in `run_recorded_batch`, and `later_item_stop` if no caller remains.
  5. In `test_merge_checkpoint_batch.py` remove the bisect tests and the retry tests. Keep one test: a red batch stops every row and reports each one.
  6. Remove the `BATCH_GATE_TRIES` key and its readers. The user rule covers this deletion.
  7. Correct each doc that names the removed paths in the same commit.
- **Files:** `scripts/production/merge_checkpoint.py`; `scripts/production/test_merge_checkpoint_batch.py`; the config file that holds `BATCH_GATE_TRIES`; the docs that name the removed paths.
- **Workers:** 1 writer.
  - impl: all; the code and its one test module do not split.
- **Constraints from prior phases:** Phase 355 changes `merge_checkpoint.py`; the branch starts at the 355 preparation tip and its hash goes to builds after 355 is on main. Phase 409 loses its bisect part and Phase 411 merges on top of this phase.
- **Acceptance gate:**
  1. A search finds no `bisect_red_batch`, no `BATCH_GATE_TRIES` and no retry loop.
  2. The kept test fails without the report of each row and passes with it.
  3. Each `test_merge_checkpoint*.py` module passes; basedpyright zero errors and warnings on changed files.
  4. A deletion change runs the full gate at the merge.

### Phase 418 — each merge batch runs in its own temporary worktree  · status: todo
**Depends on:** Phase 417
**Blocked by:** tonight's Mac work (builds, 2026-11-21 17:46)

#### Work Order
- **Goal:** a merge batch rollback never changes operator state. builds approved this on 2026-11-21 at 17:46 after a design check (`/tmp/claude/astra/20261121T223908Z-990209/review.md`) listed operator state that the rollback in the shared checkout can change, on main as well.
- **Spec:**
  1. `merge_checkpoint.py` runs each batch (merges, gate, publication, rollback) in a new temporary worktree at the batch start tip. Make that worktree through the build-folder maker of resources item 143. No operator works in it.
  2. Rollback and conflict cleanup act only in that worktree. Remove the ownership checks that only protect a shared checkout (open-operation checks, index and HEAD checks for operator edits) when the temporary worktree makes them dead.
  3. Records stay outside the worktree, where they are now. Recovery of an interrupted batch reads them and makes a new temporary worktree; it never reuses a leftover one.
  4. The worktree goes away at batch end on every path (pass, red, conflict, crash recovery). A leftover from a crash is removed at the next batch start.
  5. Cost per batch, measured on natedev 2026-11-21: about 0.8 s wall and 0.2 CPU s to add and remove one worktree; about 64 MB disk while the batch runs.
- **Files:** `scripts/production/merge_checkpoint.py`; `scripts/production/checkpoint_gate.py`; `scripts/production/test_merge_checkpoint*.py`; the item 143 build-folder maker (caller only); `docs/as-built/merge-gate-and-test-speed.md`.
- **Workers:** 1 writer.
  - impl: all; the batch code and its tests do not split.
- **Constraints from prior phases:** Phase 417 gives one shared stop path with a fixed cleanup order and ownership checks for the shared checkout; this phase replaces those checks where the temporary worktree makes them dead.
- **Acceptance gate:**
  1. A test opens an operator merge, a staged file and a paused rebase in the main checkout during a failing batch; all stay unchanged.
  2. No temporary worktree remains after pass, red, conflict and recovery tests.
  3. Each `test_merge_checkpoint*.py` module passes; basedpyright zero errors and warnings on changed files.
  4. The full gate runs at the merge.

### Phase 419 — a killed page test leaves no browser behind  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** when a page test process dies without its cleanup (time limit, SIGKILL, a stopped shell), its headless Firefox and Chrome stop too. On 2026-11-21 nate found a headless Firefox from `scripts.review_links.test_list_page` alive for two days (13 processes, 0.42 GiB) after its test shell ended.
- **Spec:**
  1. `test_list_page.py:121-127` and `:250-253` start Chrome and Firefox with `start_new_session=True`. Cleanup (`_stop_browser`, class cleanups) runs only when the test process lives to run it, and a group kill of the test does not reach the new session.
  2. Make each browser stop when the test process that started it dies, on every exit path, with one shared helper for all page tests that start a browser (`test_list_page.py`, `test_review_page.py`, `test_accounts_page.py`, `test_serve.py`; check each). Add no signal handler, mask or disposition in the test process (builds rule, 2026-11-15).
  3. Keep `_stop_browser` group stops for the normal path.
- **Files:** `scripts/review_links/test_list_page.py`; the other page test modules that start a browser; one shared test helper module in `scripts/review_links/`.
- **Workers:** 1 writer.
  - impl: all; one shared helper and its callers.
- **Constraints from prior phases:** none.
- **Acceptance gate:**
  1. A test starts the helper's browser stand-in from a child process, SIGKILLs that child, and proves the browser process ends within 10 s.
  2. Each changed page test module passes; basedpyright zero errors and warnings on changed files.

### Phase 420 — the drain never counts a test fixture as a waiting gate  · status: done (main f2f03fb1e7)
**Depends on:** none

#### Work Order
- **Goal:** a hold drain stops only real waiting gates. On 2026-11-21 at 18:25 the gate rename deploy failed at step 4: it read a `verify.sh` test fixture (`/dev/shm/tr-*/.../verify.sh test sample`, inside `unshare --pid` under `module_run.py`) as a waiting gate, and the fixture did not exit in 120 s. builds approved this fix at 18:28.
- **Spec:**
  1. `hold_enforcer.is_waiting_gate` (`scripts/build_hold/hold_enforcer.py:715-732`) counts every process whose script is named `verify.sh`.
  2. Skip a process whose pid namespace (`/proc/<pid>/ns/pid`) differs from the enforcer's own. Test fixtures run under `unshare --pid`; real gates never do. Read the namespace with the other audit fields in `build_hold.read_audit_processes`, so classification stays a pure function of the audit record.
  3. An unreadable namespace keeps today's rule (count the process), so a real gate is never missed.
- **Files:** `scripts/build_hold/hold_enforcer.py`; `scripts/build_hold/build_hold.py` (audit record); `scripts/build_hold/test_hold_enforcer.py`.
- **Workers:** 1 writer.
  - impl: all.
- **Constraints from prior phases:** none.
- **Acceptance gate:**
  1. A table row: a `verify.sh` process in another pid namespace is not a waiting gate; the same process in the enforcer's namespace is; an unreadable namespace is.
  2. `test_hold_enforcer` and the `build_hold` tests pass; basedpyright zero errors and warnings on changed files.

### Phase 421 — a gate reads its time limit from a small recent-times file  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** a gate never updates, rebuilds or locks the buildlog index to get its time limit. It reads a small recent-times file. On 2026-11-21 a merge gate spent more than 60 min with no tests in `index.update()` after the gate rename deploy rewrote the history files. nate approved (List item 190, via bob and builds, 19:31): "1. a small file for the time limit - yes - of course - duh".
- **Spec:**
  1. `gate.read_time_limit` (`scripts/production/gate.py:1028`) calls `index.update()` and then `gate_record.history_time_limit` (`scripts/test_times/gate_record.py:425`), which reads only the newest `TOP_RUNS` (5) passing walls: full runs keyed by vCPU count and job count, and per-module walls keyed by vCPU count and module.
  2. One small file keeps exactly those values: for each full-run key and each module key, the newest `TOP_RUNS` passing walls with their start times. Each passing gate record adds its walls at the place where natedev writes or imports a gate record (local `write_gate_run`, the cloud gate result, the Mac gate result; find every writer). One shared update function; atomic replace under a lock.
  3. `read_time_limit` reads only this file. With no entry for the key, the result is `NoGateTimeLimit` (today's no-history rule). The selection rules stay the same (status, aborted, selection, step, modules_run, restart, attempt).
  4. One seed command fills the file once from the committed index (read-only SQL, no `index.update()`).
  5. No config key changes; no check goes away (builds limit). If one must, stop and tell builds.
- **Files:** `scripts/test_times/gate_record.py`; `scripts/production/gate.py`; one new module in `scripts/test_times/` for the file; the cloud and Mac record importers; their tests.
- **Workers:** 1 writer.
  - impl: all; one shared file reader and writer.
- **Constraints from prior phases:** Phase 409 (in the merge line) adds a per-module rerun limit that shares the per-module median read; when 409 is on main, merge main and move that read to the file too.
- **Acceptance gate:**
  1. Table rows: the full-run limit and the per-module limit from the file equal the index result for the same records; no entry gives `NoGateTimeLimit`; a failed, aborted or restarted run adds nothing; the file keeps only `TOP_RUNS` walls per key.
  2. A test proves `read_time_limit` opens no index file and takes no index lock.
  3. The changed test modules pass; basedpyright zero errors and warnings on changed files.

### Phase 422 — affected-test choice reads a small latest-reads file  · status: todo
**Depends on:** Phase 421

#### Work Order
- **Goal:** a gate run record keeps times, results and memory peaks and no file-read lists. The config reads, folder scans and content reads of the newest full gate that has each go into one small latest-reads file, and `affected_modules` reads that file, not the index. nate approved (List item 190 point 2, via bob, 19:37): "you can ask for the affected test data source and read to change".
- **Spec:**
  1. `affected_modules.latest_module_reads` (`scripts/production/affected_modules.py:723`) calls `index.update()` and selects, for each of the three fields, the newest full non-aborted gate that has it. Keep that selection rule exactly.
  2. Each gate that would write the lists writes them to the latest-reads file instead (atomic replace under a lock), per field, only for a full non-aborted run. The gate run record no longer holds `config_reads`, `folder_scans` or `content_reads`.
  3. `latest_module_reads` reads only the file. A missing or corrupt file gives the same result as today's empty history.
  4. The method of the affected-test choice does not change; no check goes away. If one must, stop and tell bob.
- **Files:** `scripts/production/affected_modules.py`; the gate record writers (`scripts/test_times/gate_record.py`, the cloud and Mac importers); the Phase 421 module folder; their tests.
- **Workers:** 1 writer.
  - impl: all; the same writer as Phase 421, on top of its branch.
- **Constraints from prior phases:** Phase 421 adds the recent-times file and its writers; use the same writer hook.
- **Acceptance gate:**
  1. Table rows: `latest_module_reads` from the file equals the index result for the same records; a non-full or aborted run does not replace the file; a new gate record has no read lists.
  2. A test proves `latest_module_reads` opens no index file and takes no index lock.
  3. The changed test modules pass; basedpyright zero errors and warnings on changed files.

### Phase 423 — old gate records lose their read lists once  · status: todo
**Depends on:** Phase 421, Phase 422

#### Work Order
- **Goal:** the history files shrink from 9.5 GiB to a small part of that. Each gate record holds about 10 MB of read lists (content_reads 7.45 MB, folder_scans 2.16 MB in one natedev record). nate approved (via bob and builds, 19:31): "3. yes". Phase 422 moves the newest lists to the latest-reads file first, so this is the only rewrite.
- **Spec:**
  1. A one-time deploy step first seeds the Phase 422 latest-reads file from the newest full, non-aborted gate record that has each field (the rows `affected_modules.py:723` selects), then rewrites the month files without `content_reads`, `folder_scans` and `config_reads` in any gate record.
  2. The same step updates the index rows in place and writes the new file marks for each rewritten file, so the index reads no file again.
  3. It runs under a drain hold with the buildlog timer stopped, like the gate rename deploy, at a time natemerge picks after the Part 1 gate. No reader changes.
  - **Files:** one deploy module under `scripts/production/`; its tests.
- **Workers:** 1 writer.
  - impl: all.
- **Constraints from prior phases:** Phase 421: gates no longer read the index for the time limit.
- **Acceptance gate:**
  1. Table rows on a fixture history: lists removed from every record; the latest-reads file holds the newest lists; `latest_module_reads` returns the same result before and after; the index reads no file again after the step.
  2. A dry run on natedev states the bytes before and after.

### Phase 424 — a test run folder leaves room for a 108-byte socket path  · status: done (main d3a477bfcb)
**Depends on:** none

#### Work Order
- **Goal:** every test module that a gate or a targeted run starts gets a folder path short enough that its Unix sockets fit the 108-byte AF_UNIX limit. builds 20:12 (from sdlc): admin-console's targeted run (repofix, 18:47-20:03) exited 1 with about 340 errors: "OSError: AF_UNIX path too long" (test_add_unit*, test_crate_run, test_unit_move, test_disk) and Chrome "Socket path too long" (test_list_page, 88 errors in each part). The Mac part fell back to natedev and met the same errors.
- **Spec:**
  1. Find the cause first. The gate folder is `<tmpfs>/<tool>-N` (`gate_temporary`, `scripts/production/gate.py:888`; tool `targeted-test` or `merge-gate`, `gate.py:1576`). Each module gets `build_folders.tool_folder(f"{suite}-{path.stem}", temporary)` (`gate.py:1734`). `testing_folders.test_run_folder` (`scripts/lib/testing_folders.py:20`) adds `test-runs/test-run-<id>`. Tests then add tempfile folders and socket names. Print the real deepest socket path of each failing module and its byte count. Say why the targeted form fails and the merge gate does not (if it does not), and whether a recent change (for example `7cd713d141` build folders track A) made a name longer.
  2. Repair where the path is made, not in each test, and the same for the gate and targeted forms. Prefer a short module folder name (for example a short index or hash in place of `<suite>-<stem>`) and a short test-run name. Keep each folder unique and keep the owner and lease files the sweepers read.
  3. If a folder name changes, change every reader of that name in the same commit: sweepers, recovery, retained-folder reports, docs. grep for each old prefix.
  4. One test asserts the budget: the deepest folder that the gate and `test_run_folder` make, plus a fixed socket-name budget, fits in 108 bytes. Take the budget from the longest socket name in the failing tests.
  5. No config key changes; no check goes away.
- **Files:** `scripts/production/gate.py`; `scripts/lib/testing_folders.py`; `scripts/lib/build_folders.py` (only if the name is made there); their tests; the as-built doc that names the folder layout.
- **Workers:** 1 writer.
- **Acceptance gate:** the failing modules named above pass in one tests-only gate; the budget test passes; basedpyright zero errors and warnings on changed files; one blind review.

### Phase 425 — a failed recovery of another checkout's gate record does not stop every gate  · status: done (main d3a477bfcb)
**Depends on:** none

#### Work Order
- **Goal:** one bad dead-gate record no longer refuses every gate on the host. builds approved at 21:20: "A failed recovery of another repo's record reports and continues; only the gate's own repo refuses."
- **Spec:**
  1. Every gate start recovers the records of all checkouts (`recover_gate_runs`, `scripts/production/gate.py:774-783`, called at `:839` and `:1437`). A recovery that raises `GateRefused` (`:666`, `:702`, `:741`, `:799`) now stops every gate on the host.
  2. For a record in another checkout's directory, catch `GateRefused`, print one stderr line with the record path and reason, keep the record, and continue with the next record and directory.
  3. For the gate's own checkout directory, keep the current refusal.
  4. Change no other recovery step; no config key changes; no check goes away.
- **Files:** `scripts/production/gate.py`; `scripts/production/test_gate.py` (or the test module that holds the recovery tests); `docs/as-built/merge-gate-and-test-speed.md` if it describes recovery.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures: a refusing record in another checkout is reported and kept while the gate runs; a refusing record in the own checkout still refuses; the recovery test module passes in one tests-only gate; basedpyright zero on changed files; one blind review.

### Phase 426 — an ended Mac gate attempt with a receipt clears its journal  · status: done (main d3a477bfcb)
**Depends on:** none
**Blocked by:** nate's 22:35 session restart (builds 22:13: start after the restart)

#### Work Order
- **Goal:** a Mac gate attempt that ended with a receipt and a kept checkout no longer leaves process groups in its journal. builds 22:13 (anomaly from sdlc and devtools): the nosiggate run that stopped on EPERM at about 21:45 EST still lists four process groups; the gate folder is gone.
- **Spec:**
  1. `scripts/mac_test/mac_gate.py:234` reads `cleanup_paths = cloud_gate.read(receipt)` and calls `stop_guest(folder, deadline)` only when the receipt is missing (`FileNotFoundError`). An attempt with a receipt never clears its journal rows.
  2. For an ended attempt with a receipt, also check each journal process group (pid plus start), stop the live ones as `stop_guest` does, then remove the journal row. Reuse `stop_guest`'s group step; copy no code.
  3. The same when the gate folder is already absent (`folder.exists()` false at `:227`): the journal rows of that attempt are still cleared.
  4. No config key changes; no check goes away.
- **Files:** `scripts/mac_test/mac_gate.py`; its test module; the as-built doc that describes Mac gate cleanup.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures: an attempt with a receipt and a kept checkout clears its journal and stops a live recorded group; an attempt whose folder is gone clears its journal; the Mac gate test module passes in one tests-only gate (Mac part through the queue); basedpyright zero on changed files; one blind review.

### Phase 427 — a Mac run under a block it does not hold waits for the block end  · status: done (main d3a477bfcb)
**Depends on:** none

#### Work Order
- **Goal:** `scripts/mac_test/mac_queue_run.py --kind run` honors the mac_test block. builds 23:02: two devtools Mac runs (idlepanes2 at 22:57, verifytoken at 23:00) started under the builds block for item 191 run 2; the file has no block read.
- **Spec:**
  1. Before a `--kind run` starts its remote command, read the Mac block with the reader that `mac_test.py` and the gate use (`read_block` / `blocking_claim_block` / `free_now` in `scripts/mac_test/mac_test.py`). Copy no block logic.
  2. A run under a block that its session does not hold follows the behavior `mac_test.py` claims and the gate already use for the same case: wait for the block end with one wait line, or end with one clear refusal that names the holder and reason. Pick the one those callers use; state the choice in the commit.
  3. A run by the block holder starts as before. Other kinds (`shot`, `install`, `probe`) keep their current behavior unless the same callers treat them the same way.
  4. No config key changes.
- **Files:** `scripts/mac_test/mac_queue_run.py`; its test module; the as-built doc that describes Mac queue runs.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures: a run under another holder's block waits (or refuses) with one line and starts no remote command; a holder's run starts; no block starts as before; the changed test modules pass in one tests-only gate (Mac part through the queue); basedpyright zero on changed files; one blind review.

### Phase 428 — a stopped test run leaves no active-runs record  · status: done (main d3a477bfcb)
**Depends on:** Phase 425

#### Work Order
- **Goal:** a test run stopped by SIGTERM closes or removes its record in `~/.local/state/gate/active-runs/<repo>/`, and a later run drops a record whose pid is dead. builds 23:10: three records from stopped efficiency phase 46 test runs (pids 3022152 about 21:18, 3306214 at 22:56, 646641 at 23:10 with finished false), all exit 143; a dead record makes the next gate fail. builds 23:18: a fourth, pid 3400386 (resources 143v run, stopped 23:13, repo /build/claude/resources/3) has finished true; the fix also covers a finished record that stays behind (`GateRecovery.finish` keeps a record that names folders).
- **Spec:**
  1. Find why a SIGTERM stop skips the record close (`scripts/production/gate.py`; `GateRecovery.finish` :748-754 keeps a record that names folders; `recover_gate_directory` :786-819 skips finished records at :794 and checks pid plus start at :796-800). Name the path with file:line, and why a dead record fails the next gate after 425.
  2. On SIGTERM, the test run closes or removes its record through the existing finish path. Copy no code.
  3. A later run drops a record whose pid plus start is dead, and recovers its named folders, as `recover_gate_directory` does for other records. A failure stays isolated to that record (425).
  4. No config key changes; no check goes away.
- **Files:** `scripts/production/gate.py`; its test module; the as-built doc that describes gate recovery.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures: a SIGTERM stop leaves no open record; a dead-pid record with finished false is dropped by the next run and that run passes; the changed test modules pass in one tests-only gate; basedpyright zero on changed files; one blind review.

### Phase 429 — cleanup releases a legacy Mac claim only for a verified repository  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 00:39 (queue unit item 28, macclaim-legacy, moved to natest): a cleanup releases a legacy `run.json` Mac claim only when the claim names a verified repository. A relative worktree path with no repository metadata matches nothing.
- **Spec:**
  1. `scripts/mac_test/claim_state.py:444-450` (`target_claim_scope`) gives a worktree with no repository name or common dir the whole Mac scope; `:490` (`read_claims`) gives a relative legacy worktree the whole Mac scope. Find each cleanup caller that releases a claim by scope match, with file:line.
  2. A cleanup releases a legacy `run.json` claim only when its repository is verified (repository name and key from the claim's absolute worktree). A legacy claim with a relative path and no repository metadata matches no cleanup; it stays until its owner releases it or the existing expiry ends it.
  3. Claim reading and admission keep their current scope (a legacy claim with no repository still blocks the whole Mac). Copy no scope logic.
  4. No config key changes; no check goes away.
- **Files:** `scripts/mac_test/claim_state.py`; its test module. verify owns `claim_state.py` and reviews the change.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures: a cleanup for a verified repository releases its own legacy claim; a cleanup never releases a relative-path legacy claim with no repository metadata; claim reading keeps the whole-Mac scope for that claim; the changed test module passes in one tests-only gate after the builds go; basedpyright zero on changed files; review by verify.

### Phase 430 — the ledger watch test checks the day edges, not every 5 seconds  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** `aws_target/test_ledger.py` drops from 56.1 median CPU s (rank 2, `show.py top` 00:39) to under 5. One test is the whole cost: `SettledChargeWatchTests.test_wider_watch_keeps_the_daily_query_interval_after_nine_days_of_reads` (57.3 s), which calls `refresh_charges` 51,840 times (`range(5, 3 * day + 1, 5)`, test_ledger.py:2021).
- **Spec:**
  1. Keep the same claim with the same assertions: after the watch widens to 45 days, the fetch runs once each day and never between. Check the times that can break that claim: the first step, 5 s before and at each day edge, and the last step, for each of the three days. Keep the final `call_args_list` assertion unchanged.
  2. Change no product code. Check that no other test in the module repeats a dense time sweep; report any with its cost.
  3. No config key changes; no assertion goes away.
- **Files:** `scripts/aws_target/test_ledger.py` (aws owns it; aws gets the diff before the hash).
- **Workers:** 1 writer.
- **Acceptance gate:** the module passes in one tests-only gate after the builds go; module CPU from the gate record under 5 s; basedpyright zero on the changed file; one blind review.

### Phase 431 — no test or product code makes a folder in /tmp outside the model  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** nate 00:49 via builds 00:53: "there is NOTHING that should live outside the model". No file under `scripts/` makes a folder or file at a literal `/tmp` path (`dir="/tmp"`, `tempfile` with `/tmp`, `Path("/tmp...")`, `"/tmp/..."`). A grep of origin/main 0e4ea6e563 finds 91 candidate files (sdlc listed 14, for example `production/gate_test_support.py:344`, `lib/test_socket_test_support.py`, `agents/test_worker_lifecycle.py`, `production/test_stall_watch.py`, `message/send.py`).
- **Spec:**
  1. List each real case with file:line; drop matches that only read or name `/tmp` (docs, refusals, assertions about other paths). Leave cases that devtools moves on its own branch (ask builds for that list).
  2. Move each test folder to the test folder model (`testing_folders` / `build_folders.tool_folder`); move product code to the model root it belongs to. One shared helper; copy no code.
  3. A test asserts that no file under `scripts/` (except an allowlist with a reason per line) holds a literal `/tmp` folder path.
  4. No config key changes; no check goes away.
- **Files:** the listed files; `scripts/lib/testing_folders.py` only if a helper is missing.
- **Workers:** 2 writers by folder group if the list is long.
- **Acceptance gate:** the changed modules pass in tests-only gates after the builds go; the guard test passes; basedpyright zero on changed files; one blind review.

### Phase 432 — the disk snapshot test reads no live sccache folder  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 01:17 (sdlc; devtools saw it at 01:00 and 01:14): `buildlog/test_disk.py:730` `test_snapshot_reads_the_file_it_will_replace` fails at random. `disk.py:407-409` adds the live `SCCACHE_DIR` as a scanned folder; the sort at `disk.py:213` can put its zero-growth row first, so `assertGreater(outside_build_caches[0]["growth_bytes"], 0)` sees 0.
- **Spec:**
  1. The test sets its own fixture: `SCCACHE_DIR` is unset, or points at a fixture folder, for every snapshot in the test. Prefer the fixture class, so no test in the module reads the live cache.
  2. Keep every assertion. Change no product code.
  3. No config key changes.
  4. Added builds 01:20 (sdlc): the reservation test in `production/test_gate_suites_admission.py` reads the live `/proc/pressure/memory`; it failed once and passed on rerun. Give it a fixture pressure read.
  5. Note: the `setUp` pop of `SCCACHE_DIR` is on main since 9b98021e11 (11-21 21:55); a branch without it still fails.
- **Files:** `scripts/buildlog/test_disk.py`; `scripts/production/test_gate_suites_admission.py`.
- **Workers:** 1 writer.
- **Acceptance gate:** the test passes with a live `SCCACHE_DIR` set; the reservation test reads no live pressure file; the module passes in one tests-only gate after the builds go; basedpyright zero on the changed file; one blind review.

### Phase 433 — two test fixtures name hanallc/hana  · status: done (main b3d4297a16)
**Depends on:** none (builds 01:24: start after 431 and 432)

#### Work Order
- **Goal:** builds 01:24 (sdlc admin-console review): `config/hana_aws.conf:8` names `hanallc/hana`, but `scripts/aws_target/fixtures/cloud_gate.conf:30` and `scripts/mac_test/test_hana_offload.py:69` still name `natepiano/hana`. Both fixtures name `hanallc/hana`.
- **Spec:** change the two fixture values; keep every assertion; no product code or config key changes.
- **Files:** `scripts/aws_target/fixtures/cloud_gate.conf`; `scripts/mac_test/test_hana_offload.py`.
- **Workers:** 1 writer.
- **Acceptance gate:** the modules that read the two fixtures pass in tests-only gates after the builds go; one blind review.

### Phase 434 — mac_run.sh exits 9 for a busy Mac or a damaged claim  · status: done (main d3a477bfcb)
**Depends on:** Phase 424, Phase 427 (builds 03:03: start after both rows are sent)

#### Work Order
- **Goal:** builds 03:03 (review2 finding on the 427 fix): `scripts/production/mac_run.sh` documents exit 9 for "Mac blocked, busy with a test, or coordination state unreadable". Two cases wait instead: a busy Mac (the production queue returns status 78, and `scripts/mac_test/mac_queue_run.py:325` retries it), and a damaged `run.json` (`scripts/build_queue/admission_service.py:3210` turns it into a wait). Both end with exit 9 and one clear line.
- **Spec:**
  1. A `--lifecycle-script` run (mac_run.sh) ends with exit 9 and the existing busy message when the queue returns the busy status. Other runs keep their wait.
  2. A damaged claim file ends a mac_run.sh run with exit 9 and `state unreadable: <path>` before any retry. Reuse the mac_test.py readers and messages; copy no logic.
  3. The test proves the production queue response (status 78), not only the claim stub status 11.
  4. No config key changes. verify's B5 also changes mac_run.sh (by 14:30): tell verify-unit the lines this phase touches.
- **Files:** `scripts/mac_test/mac_queue_run.py`; `scripts/production/mac_run.sh` only if needed; `scripts/production/test_mac_run.py`; `scripts/mac_test/test_mac_queue_run.py`; the as-built doc for Mac queue runs.
- **Workers:** 1 writer.
- **Acceptance gate:** fixtures for busy and damaged run.json exit 9 and start no remote command; the changed modules pass in tests-only gates after the builds go; basedpyright zero on changed files; one blind review.

### Phase 435 — module_cost.py imports the gate module by its real name  · status: done (main d3a477bfcb)
**Depends on:** none

#### Work Order
- **Goal:** gate 03:47: the nightly type check is red on `scripts/test_times/module_cost.py:34`. It imports `test_module_environment` from `scripts.production.merge_gate`, a shim that replaces itself with `scripts.production.gate` at run time, so basedpyright cannot see the name.
- **Spec:** import from `scripts.production.gate`; no behavior change; no other file changes.
- **Files:** `scripts/test_times/module_cost.py`.
- **Workers:** 1 writer.
- **Acceptance gate:** basedpyright zero on the file; the test_times module tests pass in the affected run before the hash; one blind review.

### Phase 436 — test_worker and test_detached_runs pass on the Mac  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 04:44: `scripts/production/test_worker.py` and `scripts/agents/test_detached_runs.py` pass on the Mac at the phase tip, and `config/mac_gate_modules.txt` no longer lists `scripts/agents/test_detached_runs.py` (user rule 2026-11-16: tests run on the Mac too).
- **Facts (Mac run at main f77f3cf66e):**
  1. test_worker: 8F/6E. One cause: on darwin, `detached_run_process.process_args` uses `ps` and reads `PROCESS_CHECK_SECONDS` from `detached_runs.conf`; the test CONF_DIR has that file only in `start_orphaned_worker_run` (test_worker.py:445). Cause commit e13524a5bb (sdlc-phases 70).
  2. test_detached_runs: 40F/16E. Tests patch `subprocess.Popen` while `staff.runtime_id` and process checks run `ps` through it on darwin (TypeError on SimpleNamespace, ValueError on unpack). Other tests expect `/proc` results (reap_orphans returns [], group scans not called); one config fixture lacks `PROCESS_CHECK_SECONDS`; one socket test binds an address in use.
- **Spec:**
  1. test_worker: write `detached_runs.conf` in the shared setUp (near test_worker.py:336); `start_orphaned_worker_run` stops writing its own copy.
  2. test_detached_runs: fix the tests, not the product, unless a product defect shows on darwin (then name it in the reply). Patch the narrow seam (for example the process-identity reader) instead of global `subprocess.Popen` where `ps` runs; give darwin the same expectations as Linux through the module's own process readers; every config fixture carries the keys its path reads.
  3. Remove the `scripts/agents/test_detached_runs.py` line from `config/mac_gate_modules.txt`.
  4. Keep every test; delete none; same assertions on Linux.
- **Files:** `scripts/production/test_worker.py`, `scripts/agents/test_detached_runs.py`, `config/mac_gate_modules.txt`.
- **Workers:** 1 writer.
- **Acceptance gate:** both modules pass on the Mac through the queue (director runs them) and on natedev in the affected run; basedpyright zero on changed files; one blind review.

### Phase 437 — mac_gate.py run takes --module  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 06:17: `mac_gate.py run <repo> <output> --module <path> [--module <path> ...]` runs only the named test modules on the Mac. It uses the same clone, the same Mac queue and the same result file as a full run. This is the model route for a Mac test of one commit (memory: nothing outside the build folders model).
- **Spec:**
  1. Add a repeatable `--module` option (`action='append'`, default none) to the `run` subparser in `scripts/mac_test/mac_gate.py` `main()` (:616). Add the field to `Arguments`.
  2. With no `--module`, keep `selected=gate.ALL_MODULES`. The current behavior does not change.
  3. With `--module`, pass `selected=gate.TreeSelection(tuple(paths), tree)` to `run_remote`. Read `tree` with `cloud_gate.working_tree(repo)[0]`, the same reader `prepare_request` checks against (cloud_gate.py:1195). Paths are repository-relative, as `discover_test_modules` gives them.
  4. `prepare_request` already refuses a path absent from the tree. Do not add a second check.
  5. A named module runs even when `config/mac_gate_modules.txt` lists it. The list applies only to the full run.
  6. Update the `run` help text and one line in `docs/as-built/mac-test-offload.md`.
- **Files:** `scripts/mac_test/mac_gate.py`, `scripts/mac_test/test_mac_gate.py`, `docs/as-built/mac-test-offload.md`.
- **Workers:** 1 writer (small change).
- **Acceptance gate:** a test in `test_mac_gate.py` proves both forms reach `run_remote` with the right `selected` (patch `run_remote`); basedpyright zero on changed files; one blind review; affected run green.

### Phase 438 — the merge_gate.py shim and its old names are gone  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** items 110 and 170, gate rename chunk 6 (docs/plans/gate-rename.md): `gate.py` is the only gate entry point. The thin `scripts/production/merge_gate.py`, its matcher names and the `MERGE_GATE_PARENT_PID` read are gone.
- **Facts (main d3a477bfcb, 08:15):**
  1. Live users of the old name: `commands/unit/merge.md:126` (gate worker runs `merge_gate.py --checkout . --tests-only`), `commands/showrunner/produce.md:502` (`merge_gate.py nightly-assigned`). A merge_checkpoint batch at 08:07 still started `merge_gate.py --tests-only`.
  2. Matchers: `build_hold/build_hold.py:539`, `build_queue/admission_code.py:12`, `build_queue/admission_service.py:5244`, `hooks/pre-tool-use-build-hold-guard.sh:6`, `lib/build_steps.py:122`, `lib/suite_runners.py:6`, `production/checkpoint_gate.py:141`, `aws_target/cloud_gate.py:1240`.
  3. `lib/python_startup/sitecustomize.py:234-237` reads `MERGE_GATE_PARENT_PID`. `production/gate.py:1942` falls back to `config/merge_gate.conf`. `config/merge_gate.conf` is a link to `gate.conf`; `config/README.md:84` names it.
- **Spec:**
  1. Switch both command docs to `gate.py`. Find every other caller that starts `merge_gate.py` (scripts, commands, config, hooks); switch each.
  2. Delete `scripts/production/merge_gate.py`. Remove `merge_gate.py` and `merge_gate` from every matcher in fact 2. Remove the `MERGE_GATE_PARENT_PID` read and the `merge_gate.conf` fallback. Delete the `config/merge_gate.conf` link and its README line.
  3. `config/settings-orders.json` key `merge_gate`: if `waiting_rows.py` reads stems from it, move the entry to `gate`; else leave it and say why.
  4. Do not change `targeted_test.py` (live entry point), `config/fast_track.conf` refused_paths, or the key `merge_gate_governor_gib` (value and key changes need the user's go). Name them in the reply.
  5. `scripts/production/gate_rename_deploy/`: leave the deploy tool unless it imports the shim; say which.
  6. Update tests that name the old file or matcher. Update live as-built docs that name `merge_gate.py` as an entry point. Old plan docs stay.
- **Files:** the files in facts 1-3, their tests, live as-built docs.
- **Workers:** 1 writer.
- **Acceptance gate:** `git grep -nE 'merge_gate\.py|MERGE_GATE_PARENT_PID'` in scripts/, config/, commands/, hooks/ finds nothing outside tests that prove the old name is refused; basedpyright zero on changed files; one blind review; affected run green. Merge only when no live process runs `merge_gate.py` (builds confirms natemerge's batch command uses gate.py).

### Phase 439 — a Mac gate run removes its scratch clone at its end  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 08:51 EST: a hana Mac gate run of 11-18 (task `gate:mac-run-64baa5ef`) left its scratch clone `/private/tmp/claude/scratch/gate-mac-run-64baa5ef66-1574123-hana-5ecb56` (46 GiB) on the Mac. `mac_run.sh` must end its task, and remove the clone, at the run end. Find why it did not, and fix the cause at its source.
- **Spec:**
  1. Read the Mac task record and logs for `gate:mac-run-64baa5ef` (read only; ssh mac). Find the run's end path: normal exit, signal, ssh drop, timeout, or a natedev-side stop.
  2. Read `mac_run.sh` and the code that makes and removes the scratch clone and ends the task. Name the path that skips the removal.
  3. Fix that path so each run end (exit, error, signal, lost caller) removes its clone and ends its task. A Mac run is not started for this; prove with a test that drives the path.
  4. Do not remove the left clone by hand; tell the director its path and size. Builds decides.
  5. Mac cargo, rustc and nextest only through verify.sh and the build queue. No config key change.
- **Files:** `scripts/production/mac_run.sh` and the scratch and task code it calls; their tests.
- **Workers:** 1 writer.
- **Acceptance gate:** the cause is named with evidence; a test proves the clone is removed and the task ends on that path; basedpyright zero on changed files; `bash -n`; one blind review; affected run green.

### Phase 440 — a Python test-affected run shows its true local reason on the Builds page  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 09:37 EST: `targeted_test.py` sends its build queue request with no route, so the Builds page shows "a direct cargo command runs where it starts" for every Python test-affected run. The page must show the true local reason.
- **Spec:**
  1. Facts from builds: the default reason comes from `scripts/build_queue/admission_records.py:39` and `:1662-1668`; the page reads it at `scripts/build_queue/memory_feed.py:1572`. The local reason is set through `BUILD_QUEUE_LOCAL_REASON` (`direct_cargo_route`).
  2. `targeted_test.py` sets that reason for its own request: "no Mac route for a claude_commands test-affected run yet" (builds' words).
  3. Add a test that the request of a test-affected run carries that reason and the page row shows it. No config key change.
- **Files:** `scripts/production/targeted_test.py` (or the request builder it calls); its tests.
- **Workers:** 1 writer.
- **Acceptance gate:** the test; basedpyright zero on changed files; one blind review; affected run green (joined with other waiting tips where they join).

### Phase 441 — claude_commands tests write temp files only under the run's TMPDIR or their fixture folder  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds and bob 10:16 EST: guest run 1 left test files in the guest's `/tmp` and `/dev/shm` (`/tmp/gc-*`, `/tmp/claude/worktree_delete`, `/tmp/hanadocs-prioritize/writer.lock`, `/dev/shm/g-*`). The cause is in the tests and gate code that use a fixed path. A private `/tmp` in the guest runner only contains it.
- **Spec:**
  1. Survey first: list each claude_commands test and each gate code path that writes to `/tmp` or `/dev/shm` by a fixed path (`file:line`, the path, test or production code). Include `tempfile` calls with `dir="/tmp"` or `dir="/dev/shm"` and literal `/tmp/...` paths.
  2. Fix plan: each one moves under the run's `TMPDIR` (tempfile default) or its fixture folder. Production code that must use `/dev/shm` for speed keeps it only through one named root that a test can point at its fixture folder.
  3. Fix the survey's rows in worker-sized parts; prove each part with its own modules.
- **Files:** from the survey.
- **Workers:** 1 writer for the survey; the fix parts split by folder.
- **Acceptance gate:** a guest run leaves nothing in `/tmp` or `/dev/shm` without the private-`/tmp` runner; each part's modules green; one blind review per part.

### Phase 442 — a build hold release sends one notice per recipient, listing each stopped run once  · status: todo
**Depends on:** none

#### Work Order
- **Goal:** builds 14:08 EST: the 13:44-14:06 release sent 138 notices to 16 recipients (103 to queue). `hold_enforcer.restart_entry` keys a stopped run on each stopped process, so one command with many processes (python3.13, bash) becomes many runs; `build_hold.send_cycle_notices` then sends one notice per run.
- **Spec:**
  1. `restart_entry` (no detached run): key the stopped run on the command's root process, the lineage process just below the run agent (or the top of the lineage when no agent). Its id and label come from that root, so every process of one command is one run.
  2. `send_cycle_notices`: group pending stopped-run entries by recipient (`staff_id` or `session_id`). Send one notice that lists each run's label and ID. Each grouped entry takes the one delivery result.
  3. Tests: many processes of one command give one stopped run; two runs of one unit give one notice that lists both.
- **Files:** `scripts/build_hold/hold_enforcer.py`, `scripts/build_hold/build_hold.py`, their tests.
- **Workers:** the director (no-worker mode); one fresh review.
- **Acceptance gate:** `--module` runs of the changed tests and their direct importers green; one blind review.

### Phase 443 — a doc-only change selects no checkout copy user  · status: todo
**Depends on:** item 191 routed run (builds 17:34 EST: after item 191)

#### Work Order
- **Goal:** builds 17:34 EST. Any changed file, a doc line included, selects 425 of 868 modules: 4772 of 6239 median CPU s (76.5%) of a full run. The cause: `scripts/lib/checkout_test_support.py` `runtime_files()` walks `SOURCE / folder` for `folder in ("scripts", "config")` with `rglob("*")`. `affected_modules` cannot resolve `folder`, so it infers `RepositoryScan(".", "*", recursive=True)` (`affected_modules.py:653`). About 420 modules import that file (24 directly). `accounts/test_accounts.py` has a second inferred whole-repository scan.
- **Spec:**
  1. Fix the inference where the defect lives: a loop variable over a literal tuple of strings resolves to each value, so the scan becomes `scripts/**` and `config/**`, not `.`.
  2. Find the cause of the `accounts/test_accounts.py` whole-repository scan and fix it the same way; a declared `scan_roots` row in `config/gate.conf` is a last resort.
  3. Print, for the base tree, the count of modules that still infer a scan of `.`; each one left needs a reason in the as-built.
  4. A test-only change under `scripts/` still matches `scripts/**`, but `runtime_files()` never copies a `test_` file except its four helpers. Measure how many modules a one-line test change then selects; if it stays above 50, send builds a proposal to model the name filter.
  5. Tests: table rows in the affected-module tests: a loop over a literal tuple gives one scan per value; a doc-only change does not select a `checkout_test_support` importer; a non-test change under `scripts/` still selects it.
- **Files:** `scripts/production/affected_modules.py`, its tests; `scripts/accounts/test_accounts.py` only if its scan needs a change.
- **Workers:** the director (no-worker mode) or 1 writer; one fresh review.
- **Acceptance gate:** a doc-only change selects fewer than 50 modules; a full gate passes (the change alters affected selection). Send builds three numbers (bob, 17:36): the CPU minutes of an affected run before the repair, the CPU minutes after it, and how many affected runs a day pay it.

### Phase 444 — a test cannot read or write the live config that /tune writes  · status: todo
**Depends on:** admin-console's confsweep (765328a85c) on main

#### Work Order
- **Goal:** nate (17:11 PST, through builds): "Are you fixing the underlying issue for the tests erroring when the Mac goes away?" 9 tests in `build_queue/test_placement.py` broke when bob tuned `mac_test offload` off. The fixture helpers copied the repository `config/` values, and `/tune` commits each value to `config/`. So a tune changed the values the tests saw (kind A). A test that reads or writes the live `~/.claude/config` is kind B.
- **Spec (built on natest-liveconf444, 081f0a146e, reviewed and approved):**
  1. `test_config/` holds a test-owned twin of each `config/*.conf`. `/tune` never writes it. `test_config/mac_test.conf` keeps `offload=on`.
  2. `conf.test_config_path(stem)` and `conf.copy_for_test(source, destination)` are the one source. `memory_test_support`, `checkout_test_support.copy_runtime`, `helper_tree_test_support`, `verify_mac_offload_test_support`, `removal_bwrap_test_support`, the `read_or_repository` and `known_host_names` fallbacks use them.
  3. A key check in `scripts/lib/test_conf.py` keeps the keys of each twin equal to `config/`.
  4. `module_run.private_run_roots` sets `CONF_DIR` to a private copy when the environment has none.
  5. confsweep's one guard refuses reads and writes of the live folder (real home through `pwd`). When the live folder is the tested checkout's own `config/` (AWS guest, a run in `~/.claude`), it checks writes only.
  6. `affected_modules` treats `test_config/*.conf` like `config/*.conf`, and `copy_for_test` like `copytree`.
- **Acceptance gate:** confsweep lands first; merge main; a full gate passes (every module runs under the new runner); a guard run lists each module that still reads live config, and the list goes to resources and builds.
- **Follow-on (add-on, not in this phase):** about 30 single test modules still copy or read the repository `config/` by path.
### Phase 445 — five tests that fail under load get a root-cause fix  · status: in progress (phase id lf396, worktree natest-lf396)
**Depends on:** none

#### Work Order
- **Goal:** builds (15:27 EST): five tests fail at one-minute load 134 to 173 and pass alone. Root cause each as a bug.
- **Spec:**
  1. `production/test_worker.py` `test_compaction_dispatch_returns_before_completion_and_reports_detached_failure` ('busy twice', 11 != 10).
  2. `production/test_the_list.py` `test_scheduled_run_cycle` (`listener.accept()` timed out).
  3. `aws_target/test_real_aws_cli.py` `test_fixture_commands_pass_the_real_aws_cli_parser` (the CLI timed out).
  4. `direct/test_assign_launcher.py` `test_concurrent_astra_launches_each_take_150_seconds`.
  5. `mac_test/test_linux_runner.py` `test_probe_uses_linux_disk_units_and_reports_all_parity_fields` (5 s probe limit).
  Remove each wall-clock race. A larger timeout is not a fix. Add no CPU cost.
- **Workers:** 2 writers. impl5 has items 1-2 (production). impl6 has items 3-5.
- **Acceptance gate:** each test passes alone and under `stress-ng` load; a green `--affected` queue run; behavior check clear.

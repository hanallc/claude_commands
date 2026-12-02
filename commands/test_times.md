---
description: Show suite, module and test times.
---

Run `~/.claude/scripts/lib/py ~/.claude/scripts/test_times/show.py $ARGUMENTS` and show its lines unchanged.

- `top [--limit N] [--repo PATH] [--host NAME]`: rank the slowest tests of the working repository, or of PATH. This is the default command.
- `trend [--days N]`: show daily CPU, wall time and cost for targeted tests and full suite runs. The default is `trend_days`.
- `suites [--days N]`: show recent gate runs.
- `suite <folder> [--days N]`: show one folder suite's history.
- `module <folder>/<file> [--runs N]`: show each module execution and its slowest kept tests.
- `test <text> [--runs N]`: show kept test names that contain the text and later missing measurements.
- `reds <text> [--days N] [--repo PATH]`: show failed results of tests that contain the text, on every host, for N days (default 7).
  A run is a run of main only when its commit is on the first-parent line of `origin/main`.
  A candidate tip that a merge took later counts as a candidate run.
  Each module line gives its red count in main runs against all its main runs, and its red count in candidate runs.

In the ~/.claude repository, `top` ranks live gate modules by median CPU time.
For non-AWS runs, `slowest.claude_commands.showrunner` selects the checkout from staff.
Each module uses up to `slowest.claude_commands.runs` runs.
Runs sort by the commit time of their merge base with `origin/main`.
The start time breaks ties. Runs with unknown commit times sort last.
`code date` shows the merge-base date of the latest counted run, or `unknown`.
The nightly type check has a footnote with its latest passed CPU and wall time. It does not count toward the limit.
In another repository, `top` ranks recorded nextest tests on the current host within `slowest.nextest.max_age_days`.
The repository key follows its origin, so worktrees share the same test history.
Each list holds the records from the last complete index update.
The `rows as of` time names the last update that changed rows.
An unchanged refresh keeps that time.
Stderr shows `rows as of HH:MM ZONE` for today in the user's zone.
For another day, it shows `rows as of MM-DD HH:MM ZONE`.
The report refreshes the index after it prints.
A newer gate record appears on a later run after that refresh ends.
The first list after a gate can omit that gate.
When no complete compatible index exists, the report builds an index before it prints.
Use `--host NAME` to select another host. The default is the current host. The heading names the selected host.
Use `--host aws` to rank the gate modules of every AWS gate host from `slowest.claude_commands.aws_checkout`.

The nextest table shows the median of passed runs, including successful retries.
It also shows retained run counts, failed and timed-out run counts, and the latest duration.
Tests with only failed runs follow passed tests, ordered by their latest duration.
The heading names the repository, host and recording threshold.
The recorder retains failures, retries, SLOW results and tests above `nextest_slow_test_s`.

Run `python3 ~/.claude/scripts/test_times/module_cost.py --tree <path> <folder>/<file> [<folder>/<file> ...]` for module costs.
It reports CPU seconds, process starts, successful execs, wall seconds and test status.
It runs each module once for time and once under `strace` for counts.
Stderr gets each module's row when that module ends.
A module whose stage passes the stage limit gets a TIMEOUT row that names the stage and the limit.
The other modules keep their rows, and the total leaves out the TIMEOUT rows.
First it compiles the tree's scripts/ once into the `__pycache__` folders beside the sources, as the gate does.
Test processes read that bytecode and the compiled standard library, and write none.
Use `--no-bytecode` to measure as the gate did before 2026-11-28: each process compiles each import that has no bytecode in the tree.

Use `--tests N` to show the N tests or fixtures with the most CPU in each module.
These rows come from the time run.
Test CPU includes the runner's CPU and the CPU of children reaped during that test.
A separate fixture row measures each module or class fixture and its cleanups.
Fixture measures do not change `testsRun`, `tests_s`, or the existing outcome rows.
The supervisor reaps orphans after the tests end.
Their CPU does not belong to a test row.
Both runs use `module_run.py`, so each process count includes one extra supervisor process.
This changes the process baseline by one process and no execs.

Use `--commands N` to add a run that measures CPU at kernel task exec and exit events on Linux.
The command table groups the CPU of each exec stage by the program of that stage.
For Python and shells, the group also names the script or Python module.
A task without an exec keeps its parent's command.
A process that ends with an exec counts one start for each program it runs.
The table counts process starts and includes each thread's CPU.
`unassigned` shows the run's child CPU less the CPU of all command rows, including rows below the limit.
The number keeps its sign.
These command measures come from a separate run, so they can differ from the time run.

`trend` groups passing, non-aborted runs by place, selection and day in the user's zone.
For each place, it prints full suite runs before targeted tests.
Columns: day, runs, CPU mean, CPU p95, wall mean, wall p95, cost mean, cost p95, cost total.
Targeted tests (`affected`) tables add median modules run.
CPU includes all module attempts. Wall time comes from the gate run.
The p95 uses nearest rank. Seconds have no decimals. USD has three decimals.
AWS cost joins `gate_runs.id = "gate-" + GateReservation.attempt` in the local cost ledger.
Cost includes the reservation lifetime at its applied hourly rate, plus its allowance.
Each run reads costs from the current ledger, including costs for cached days.
The ledger re-prices old gates with its newest bill.
A matching reservation identifies an AWS run even when its host has a custom name.
Cost statistics use only runs with a confirmed lifetime and an applied rate.
An unpriced reservation has no cost record.
AWS tables report missing cost counts below the table. A group with no cost records shows `—`.
Other hosts show `—`. Missing cost records do not delay caching.
`gate-trend.json` beside the gate index caches finished days with their run ids and CPU and wall statistics.
A day finishes after a complete refresh starts `trend_settle_minutes` after its end (default 60).
The cache records that start after the refresh completes. An exclusive lock protects each cache update.
Later runs query the index only for open days. A missing, unreadable or incompatible cache is rebuilt.

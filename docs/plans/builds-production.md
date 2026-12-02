# Production — builds

> **Status: PRODUCTION — running.** The build system every session uses on natedev and the Mac: memory admission, the build queue, build holds, slots and disk sweeps; `verify.sh`, its pass records and the Mac test offload; and the build log with its reports (the user, 2026-10-29, via natedev).

## Production Context

- **Source plans:** none yet. The user set up this production on 2026-10-29, via natedev: natedev's builds-unit becomes the builds showrunner and owns three units. /producer:to_production did not split it. Each unit records its plan in `.unit.toml`. The work starts from builds-unit's as-built docs, listed in its `.unit.toml`.
- **Repository:** `/home/natepiano/.claude`
- **Merge branch:** `builds` — every unit merges here; only the showrunner pushes it
- **Showrunner checkout:** `/home/natepiano/worktrees/claude-natedev-builds` — the builds session's worktree, where `/showrunner:promote_showrunner` resumes it; it moves to `builds` right after the promotion (Launch order)
- **Showrunner session:** builds
- **Log:** `docs/plans/builds-log.md` — untracked: never added or committed (never `git add -A` or `-a`); one line per event
- **Updates:** on demand (user, 2026-10-13: no timer unless asked); each update reports every unit in full
- **Merge tests:** `env HERDR_BIN=/nonexistent/herdr python3 ~/.claude/scripts/production/gate.py --checkout . --tests-only` (run in the showrunner checkout; the installed gate code and config admit the run, and the module tests come from the merged tree; the full type check runs nightly, user 2026-11-05)
- **Push:** git
- **Promote:** ~/.claude, mac ~/.claude
- **Capacity:** natedev has 32 cores and 60 GB of memory; three units. The work is Python and shell scripts and docs. The tests run under the merge gate's memory cap. Its workers share natedev's build slots with natedev and sdlc.
- **Change review:** `~/rust/hanadocs/change-review/change-review - linus.md` — builds is under linus, so it names its root's list
- **Proposals:** `~/rust/hanadocs/issues`

Scope of each unit:

- **resources** — what a build may use and when it starts: memory admission, build holds, build targets and their slots, the cargo wrapper, and the sweeps that keep `/tmp` and the disk under their limits. Its `/etc/nixos` changes (steve slots, `builds.slice`, `modules/linux/disk-floor.nix`, the buildlog timers) go through the natedev session. Memory admission moves to queue as resources' in-flight admission phases land.
- **report** — what the build log records and what its reports show: `/build:report`, `/build:mac_report` and the `/build:status` table. In `scripts/buildlog/`, verify owns `port_lint.py`, `mac_idle.py` and their tests, and natedev's screenshot-unit owns the one `buildlog hourly` call site.
- **verify** — `verify.sh` and how fast it runs: the final pass, the verify cache, lint and test scope, the Mac test offload and the copy guard. It also touches `commands/showrunner/produce.md` (one clause in the Mac run rule), `commands/unit/direct.md` (the verify rows), `config/README.md` and `pyrightconfig.json` (one entry each).
- **queue** — the build queue: the Builds page and `/build:bump`, the queue service, the memory gate's wait loop, and gate copies (`copies.py`).
- **aws** — the AWS build box: `deploy.py`, the box steps and their build log rows.
- **natest** — ~/.claude test speed: the test-time history tools, and test changes in shared test files by berth.
- **testcut** — test cost cuts: slow and hanging tests, test run cleanup, and the Hana CI runner caches.
- **chana** — Hana verify steps on AWS: the GPU size trial, its box start and end, and AWS machine sizes for tests.

## Hub files

| File | Owner unit | Other units that touch it |
| --- | --- | --- |
| `scripts/direct/verify.sh` | verify | resources (memory kill retry, hold wait, cargo token); report (the build log record calls) |
| `scripts/lint/invoke.sh` | verify | resources (the memory gate calls) |
| `config/lint.conf` | verify | resources (the `[sweep]` section) |
| `scripts/lint/memory_admit.py` | resources | report (the queue view that `build_queue.py` reads) |
| `scripts/build_targets/build_targets.py` | resources | report (the `status` table) |
| `scripts/buildlog/record.py` | report | verify, resources (the rows each one writes) |

`commands/showrunner/produce.md`, `settings.json` (hook entries) and `pyrightconfig.json` are hub files in natedev. An edit to one of them goes through cargo-berth's normal flow, and the checkpoint notice names the natedev owner.

## Close-out

- Each unit's as-built doc is in `docs/as-built/`, and the docs it replaces are deleted or amended.
- Tell the natedev showrunner about each change to a natedev hub file once it is on main.
- Send each `/etc/nixos` change a unit needs (slots, `builds.slice`, disk floor, timers) to the natedev session; the user rebuilds.

## Production rules

- **A child of natedev** (the user, 2026-10-29). builds reports to natedev in the showrunner tree: `~/.claude/scripts/lib/py ~/.claude/scripts/production/showrunners.py parent builds` prints natedev. The promotion attaches it. If it does not, attach it with `/showrunner:attach`. natedev never merges `builds`; each merged phase goes to main, as below.
- **Launch order** (natedev, 2026-10-29). builds-unit commits this doc on `natedev-builds`, ends its `/unit:direct` run, and natedev merges the doc. Then natedev runs `/showrunner:promote_showrunner builds-unit docs/plans/builds-production.md`. The builds showrunner then creates `builds` from `origin/natedev-builds`, switches its checkout to it and pushes it. Then it starts resources and report with `/showrunner:add_unit <name> --brief "<goal>"`, which writes each stub plan at the path in its `.unit.toml`. Then it asks natedev to transfer verify.
- **Not builds work** (the user, 2026-10-29). Production rename and worker identity belong to the shutdown unit under sdlc. A finding there goes to the sdlc showrunner, not to a builds unit.
- **Build speed is a top priority** (the user, 2026-10-07: understanding builds deeply and speeding them up ranks among the most important work).
- **Owners in natedev** (2026-10-21, after the sdlc showrunner sent back a checkpoint whose notice named only its own hub owners). A checkpoint that changes a file a natedev unit owns (the unit's `.unit.toml` and the Hub files section) names each owner in its notice: `also touches <paths> (owner <unit>), tested against <owner origin tip>, clean`, after `git merge-tree --write-tree HEAD origin/<owner branch>`. Also trial-merge against `origin/natedev`.
- **No CI on this repo** (natedev, 2026-10-04, for `~/.claude`). `~/.claude` has no workflows, so the Merge tests replace `verify.sh test`, and <CIPoint/>, the smoke launch, the Mac run and `validate_and_push.sh` do not apply.
- **Each merged phase goes to main at once** (natedev, 2026-10-04, for `~/.claude`), because `~/.claude` main is the live configuration. After a merge's tests pass: merge `main` into `builds` if main moved, push `builds`, fast-forward `~/.claude` main to it (`git -C ~/.claude merge --ff-only <sha>`; other sessions' uncommitted files there stay untouched), and push main only when `origin/main..main` held no other session's commits before the fast-forward. The Mac pulls through [`main_publish.mac_pull_command`](../as-built/repair-rounds.md#mac-pulls-and-visible-change-ownership).

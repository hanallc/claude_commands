# cargo-style: the move and the direction for speed

Status: reviewed by dwight, 2026-11-16 (review 2 passed). Phases start in the order sdlc sets, after the main-red repair, which merged to main as 01a2815b0 on 2026-11-16.
Owner: style-unit (production sdlc). dwight guides and reviews. sdlc and cargo-liner keep each operations decision.

## Source

nate to dwight, 2026-11-16, 10:15 to 10:30 EST:

- "cargo-style - that's the family and it can then become a local cargo command: cargo style - with an api that we should optimize because i expect style management is something we need to get really good at having work very very fast - please guide style through getting this moved - help it create a plan and a direction for performance improvement".
- "i defintitely don't want it being built and tested as part of a claude_commands merge gate".
- "i dont' want to duplicate work that may already exist" (the Git reads of cargo-berth and the `syn` parsing of cargo-mend).

Inputs: dwight's brief `~/rust/hanadocs/dwight/cargo-style-brief-2026-11-16.md`, the facts file beside it, the cargo-liner showrunner's workspace needs, and the builds (aws-unit) answer on slots, install and leftovers.

Replaces: phases 6 to 12 of `docs/plans/style-refill-rust-store.md`. That plan's design sections (store choice, cache, selection contract, risks) stay the reference for the speed phases.

## Who does what

| Repo | Writer | Merger |
| --- | --- | --- |
| cargo-liner (`crates/cargo-style`) | style-unit, on its own branch in a `copies.py` clone of cargo-liner; paths claimed with cargo-berth | cargo-liner reviews and merges; its unit cargo-liner-style carries each checkpoint as a carried commit |
| `~/.claude` (Python client, Rust removal, docs) | style-unit | sdlc |

Settled by sdlc with cargo-liner, 2026-11-16 (sdlc message fb928cb8, which replaced cargo-liner's first split 0ac52304): style-unit writes `crates/cargo-style`; cargo-liner-style writes no code and carries each checkpoint; cargo-liner reviews and merges.

Where each Rust step of M1 and of every later cargo-liner phase runs (builds, aws-unit, 2026-11-16, message 915c25d9, read from the code):

| Step | Working folder | Build folder |
| --- | --- | --- |
| Edits | a `copies.py` clone of cargo-liner under `/build/claude/scratch/<task>`; no cargo and no verify.sh run in it directly | none |
| check, test, lint, release build | `copies.py run --repo <clone> --commit HEAD --apply-uncommitted <clone> -- ~/.claude/scripts/direct/verify.sh <step>`. Omit `--apply-uncommitted` for committed work. Add `--publish <relative path>` to keep the release binary. | A numbered copy under `/build/cargo-liner/<unit>/<number>` on natedev or `~/build/cargo-liner/<unit>/<number>` on the Mac. Cargo writes to `target` inside the copy. |

The reader phases 1 to 5 ran verify.sh directly in scratch clones, so they built in `/build/cargo/scratch/<task>`, outside the slots. That is the "bypassing the slots" nate named. `copies.py run` ends it.

## Fixed rules

1. No Rust is built or tested in a `~/.claude` merge or gate, at any step.
2. Each main stays green at each step. The refill works during the whole move (nate, 2026-11-14).
3. Order: the crate merges and installs on natedev and the Mac; then the client switch in `~/.claude`; then the Rust removal from `~/.claude`.
4. Nothing goes from natedev to the Mac outside the build queue (nate, 2026-11-13).
5. No new public API in cargo-berth or cargo-mend in the move. Both are binary crates today. Reuse comes later, only with a measured need.
6. The `cargo style` API stays private: a binary, `publish = false`, no library target, until a real consumer shows what it needs.
7. A change to a test, a gate or a config value keeps its normal owner and approval. A changed or deleted config key needs nate's go.

## Decisions for nate

Working choices, taken by dwight on 2026-11-16: N1-A and N2-A. dwight reported both to nate, who can overrule them. The removal of the stand-in and of the parity tests in S8 needs nate's go, with the S8 switch.

### N1 — how the Python style tests get reader facts on the AWS gate machine

The AWS gate machine has no `~/.claude` home, no cargo-liner and no `cargo-style`. Today, after the main-red fix (01a2815b0), the env `STYLE_TEST_READER_SOURCE=python` makes each Python style test use the Python reader. A test that selects Rust gets the Python stand-in (`scripts/style/style_reader_oracle.py`) through the env `STYLE_READER_BINARY`. Nothing builds.

This is a temporary state. It ends at S8, when the Python selection goes. After S8 nothing uses the Python stand-in: the Python code that stays (the publication adapter and the ticket writers) gets selection results, not facts. Its tests then use a fake `cargo-style` on PATH that prints fixed replies, the same pattern as the fake `cargo-berth` in `test_refill_measure.py`. The stand-in, the Python fact code that only it uses, and the parity tests go with the Python selection in S8.

| Choice until S8 | What it does on the AWS gate and to the tests | Cost |
| --- | --- | --- |
| A. Keep the Python stand-in for tests only (recommended) | Tests pass on any machine with Python. The Python reader code stays, but the refill never runs it. | A second copy of the fact rules until S8. It can drift from `cargo-style`. The N2 rule catches a drift. |
| B. Install `cargo-style` on each gate machine | Tests read real Rust facts. | Each AWS gate box needs a Rust toolchain and a cargo-liner checkout, and a build or install time on each gate (about 10 min cold for this crate). That brings Rust back into the `~/.claude` gate, against fixed rule 1. |
| C. Recorded facts | Tests read fact files saved from a `cargo-style` run. | The records go stale when the fact rules change. A refresh step is needed, and a stale record hides a real change. |

Recommendation: A. It is the only choice with no Rust in the gate and no stale data. The drift risk is covered by the parity run in N2.

### N2 — the parity tests (`differential.rs`, `refill_parity.rs`)

They compare Rust facts with the Python reader. They need a `~/.claude` checkout. The cargo-liner gate must not reach outside its workspace.

| Choice | Effect |
| --- | --- |
| A. Move them until S8; each skips unless an explicit path variable names a `~/.claude` checkout. No gate runs these tests: the cargo-liner gate never sets the variable, and the `~/.claude` gate has no Rust. A phase rule runs them (below). They go with the Python selection in S8 (recommended). | Drift between the stand-in and `cargo-style` stays visible until S8. |
| B. Retire them now. | Less code. Until S8, nothing catches a drift between the stand-in and `cargo-style`. Removal of a test needs nate. |

Phase rule for A: a phase that changes fact code runs the parity tests with the path variable set, as a gate of that phase, before its checkpoint. Fact code is the Rust fact modules (`tokenizer`, `facts`, `declarations`, `module_scan`, `module_sites`, `name_sites`, `word_syntax`, `blob_reader`) and the Python files the stand-in reads facts from (`style_reader_oracle.py`, `declarations.py`, `style_footprint.py`, `approved_renames.py`). The move phases M1 to M3 change no fact code except the `sha2` upgrade in M1, which runs the rule once. S3 to S7 add selection, not facts; a phase that touches fact code runs the rule. A change to those Python files by another unit is not covered; style-unit reads the `~/.claude` main log for them at each of its phase starts and runs the rule on a hit.

Recommendation: A until S8. If nate picks N1-B or N1-C, B follows.

## Part 1: the move

### Phase M1 — `crates/cargo-style` in cargo-liner

**Repo:** cargo-liner. **Depends on:** the main-red fix in `~/.claude`.

1. M1 copied the reader from `~/.claude` to `crates/cargo-style` in cargo-liner. The package and binary are `cargo-style`. The manifest sets `publish = false` and inherits workspace lints.
2. Use the workspace pins. Changes: `sha2` 0.10.9 to the workspace 0.11.0 (digest API change), `rayon` 1.11.0 to 1.12.0, `libc` to the workspace pin. `gix =0.89.0` is the same.
3. `cargo style` works: cargo passes `style` as the first argument; the binary accepts both forms.
4. `cargo-style --version` prints the crate version and the request protocol version (an integer). The Python client checks both (M2).
5. Parity tests: per N2. Git fixtures use `cargo-berth-test-support` where it fits.
6. An install script in cargo-liner, the same shape as cargo-berth's `install.sh`: staging target, `~/.cargo/bin`, rollback. cargo-liner's merge script runs `cargo install --path crates/cargo-style --locked` on natedev, under the memory admission of the build queue, only when the merge changed `crates/cargo-style` or `Cargo.lock`. Other merges pay nothing. The Mac installs only through `mac_queue_run.py --kind install`, on the same condition.
7. The crate joins the existing workspace CI job. No new job.

**Gates (every checkpoint, through verify.sh):** `cargo +nightly fmt`, `cargo mend` clean, clippy with the workspace lints, the style guide, nextest with each test under 1 s (natedev load under 32, Mac under 12). Change-Review line with an image on each checkpoint message.

**Build note (builds):** the first build of each new shape reserves 12 GiB once in the memory queue, then learns. The reader's peaks were 0.24 to 0.37 GiB. No new budget key.

**Milestone 3** when the crate is on cargo-liner main and installed on natedev and the Mac.

### Phase M2 — the Python client runs the installed `cargo-style`

**Repo:** `~/.claude`. **Depends on:** M1 installed on natedev and the Mac.

1. `scripts/style/style_reader.py` finds `cargo-style` on PATH. It runs `cargo-style --version` once per process. Two new keys in `config/style_reader.conf` (new keys need no go): `protocol` and `minimum_version`.
2. The check passes when the protocol is equal and the crate version is at least `minimum_version`. A newer install with the same protocol always works, so a cargo-liner merge never stops a refill.
3. A missing binary, an older version or a different protocol gives one clear error that names the install command. No build.
4. A protocol change runs in this order, so no refill stops:
   1. `cargo-style` learns the new protocol and keeps the old one; it answers the protocol the request names. cargo-liner merges and installs it on both hosts.
   2. `~/.claude` changes `protocol` and the client together. sdlc merges.
   3. A later `cargo-style` release drops the old protocol.
5. Remove the build on use: `VERIFY_SCRIPT` (`:31`), `_build` (`:425`), the build in `reader_binary` (`:451`), and the Git-tree stamp.
6. `STYLE_READER_BINARY` stays. Python tests use it per N1.
7. `reader=rust` stays. The refill now uses the installed binary. Rollback is `reader=python` (needs nate's go).

**Proof:** the refill runs on natedev and the Mac with the installed binary and the same result digest as before. The full style module set passes with tripwire cargo on PATH.

**Milestone 4** when this is on `~/.claude` main.

### Phase M3 — the Rust leaves `~/.claude`

**Repo:** `~/.claude`. **Depends on:** M2 on main, and one AWS gate with zero style failures.

1. Delete `Cargo.toml`, `Cargo.lock`, `rust/` and `taplo.toml` at the repo root. The generic gate code then finds no Rust: `hooks/checkpoint_gate.py:883`, `production/checkpoint_gate.py:83-109`, `merge_checkpoint.py:827-834`. No code change there.
2. Docs: `config/mac_test.conf:56-57` and `docs/direct/final_gate_commit.md:11-15` are true again with no edit. Mark the old reader plan as replaced by this plan.
3. Config, with nate's go: delete `install_folder`, `build_limit_seconds` and `build_stop_grace_seconds` in `config/style_reader.conf`, then delete `~/.local/state/style/reader` (7.2 MiB). Done 2026-11-18 (nate's go through dwight: "delete").
4. Leftovers: delete the two scratch copies `reader-start-716d7d` and `reader-store-62d7e7` and their outputs under `/build/cargo/scratch` (1.3 GiB) through `scratch.py`. Clean the reader target in the Mac mirror of `.claude` through the Mac queue only. Done 2026-11-18.
5. Not in this phase: `config/cloud_gate.conf:111` keeps cargo and rustc on the AWS box. builds removes them only after a `gate_trial.py` pass without them, with nate's go.

**Proof:** one `~/.claude` merge and one checkpoint commit with no Rust step and no `verify.sh doc` pass; one AWS gate with zero style failures.

**Milestone 5** when this is on `~/.claude` main.

## Part 2: the direction for speed

### Phase S1 — measure today, set targets

**Repo:** `~/.claude` (the measure tool), then cargo-liner for `cargo-style` times. **Depends on:** the phase 6 checkpoint (the capture, replay and stage-measure tool, done and waiting).

Result, 2026-11-16 (done). Measured on a frozen capture of cargo-liner-style at main `8abb0f0b5`, Rust reader, three runs each, under `MemoryMax=2G`. Evidence: `/session/style/s1-measure/.s1/` (`results.json`, `commands.txt`, `limitations.txt`).

| Use | Today (median, spread) | Floor sum without selection | Target |
| --- | ---: | ---: | ---: |
| Cold refill | 334 s (326–374) | 1.6 s | under 10 s (provisional) |
| Warm refill, no change | 154 s (138–171) | 0.42 s | under 1 s |
| Refill after one commit | 183 s (161–234) | 0.43 s | under 3 s |
| Ticket assignment (COUNT part of `next-phase`) | 35 s (33–35) | 1.2 s | under 3 s |

Where the time goes (refill after one commit, median s, with the floor of each stage):

| Stage | Today | Floor | How the floor was measured |
| --- | ---: | ---: | --- |
| Process start | 1.6 | 0.9 Python, about 0.01 Rust | an empty Python start with the same imports |
| Cache read | 37.6 | 0.41 | a scan of the 373,524 derived rows |
| Git comparison | 6.7 | 0.001 | `git diff --name-only` of parent and commit |
| Reader facts and transfer | 41.9 | 0.004 | facts for the one changed blob; the refill asks for 4,637 blobs |
| Selection (Python) | 88.1 | not known | no native selector exists yet |
| Other (external reads, encode, write) | 6.5 | 5.8 | observed minimum |

Targets. A target is a stated multiple of the floor sum of its use. Floor sums use a Rust process start. S2 holds each target for the full call, with the Python adapter included (`docs/plans/cargo-style-api.md`, "The cost of each call").

1. Warm refill, no change: 2.5 times its floor sum (0.42 s), rounded to 1 s. Nothing changed, so no selection runs.
2. Refill after one commit: 3 s, which is 7 times its floor sum without selection. The multiple is larger because the native selection floor is not known. S7 sets the final multiple from the S3 to S6 selection floor.
3. Why not under 1 s: the cache read floor (0.41 s, a scan of all derived rows) is already almost half of 1 s. Under 1 s needs the partitioned cache of S6 so that a refill reads only the changed partitions. S6 measures it and can lower the target.
4. Ticket assignment: 3 s, 2.5 times its floor sum without selection (1.2 s). Native selection must fit in the rest. The proxy leaves out the ticket writes, the dispatch and the capacity loop.
5. Cold refill: under 10 s stays provisional. Its floor sum without selection is 1.6 s. Python selection takes 228 s, and no native floor exists. S7 sets it.

The three largest costs and their phases:

1. Facts for unchanged blobs: each refill asks the reader for about 4,600 blobs when one changed (42 s against 0.004 s). S2 (one request per refill) and S6 (source changes).
2. Selection in Python: 76 to 228 s, about half of each use. S3 to S5.
3. Cache read: 37 s against a 0.41 s scan, about 90 times the floor. S6 (compact cache).

Open fact, answered: the 37 s warm result (2026-11-14, commit `48e089541`) came before `refill_measure.py` existed and measured other work. The 132 s and today's 154 s use Rust facts with Python selection and include candidates, cells and declaration proofs. A full Python warm run today takes 111 s with the same result digest. The records do not show a warm regression of the same work.

Measurement notes: the old stage timer charged idle Git process time, and its Git time was more than the wall time. The table uses an exclusive stage timer. Peak RSS (sum of process RSS) was 2.34 GiB cold, 1.76 GiB warm, 1.98 GiB one commit, 0.85 GiB assignment; no run hit the 2 GiB charge limit. The one-commit case replays the captured reservation board and leaves out the board command start.

**Milestone 2** when the times and the targets are set.

### Phase S2 — the API of `cargo style`, designed for speed

**Repo:** design document, reviewed by dwight. **Depends on:** S1.

1. Start from what a style production asks: "what is the next ticket for this unit", "what changed since the last refill", "which sites does this rule touch". Not from what the Python code calls today.
2. One request per refill. Facts stay inside the process. No caller reads or parses the same file content two times.
3. Name each cost that the API adds: process start, request decode, reply encode, and the cache read.
4. Subcommand names go to nate in the S2 review. Field names are style-unit's decision.

Design: `docs/plans/cargo-style-api.md` (2026-11-16). dwight reviewed it; all six points are answered. nate approved the five subcommand names on 2026-11-16.

**Milestone 6** when the design is ready for review.

### Phases S3 to S8 — the selection moves into `cargo-style`

**Repo:** cargo-liner, except the Python adapters in `~/.claude`. Re-based from the old phases 7 to 12, with the same proofs and estimates.

Provisional: S2 designs the API from the uses and can change these phases. The S2 review re-plans S3 to S8.

| # | Was | Work | Repo | Depends on |
| --- | --- | --- | --- | --- |
| S3 | 7 | Declaration outcomes, site evidence, rename permission, footprints | cargo-liner | S2 |
| S4 | 8 | Candidate generators, judgment coverage, scope comparisons | cargo-liner | S2 |
| S5 | 9 | Complete selection; Python publication adapter | both | S3, S4 |
| S6 | 10 | Compact cache (`selection.sqlite`), source changes, partition invalidation | both | S5 |
| S7 | 11 | Timing, memory, Mac proof against the S1 targets | both | S6 |
| S8 | 12 | Shadow comparison, switch with nate's go, removal of Python selection | `~/.claude` | S6 (shadow replay); S7 (switch) |

The S8 shadow replay starts when S6 ends and runs beside S7. style-unit owns both (cargo-liner showrunner, 2026-12-01, item 113).

S4 starts beside S3 groups B and C (cargo-liner showrunner, 2026-11-22). The build queue holds the unit's second run by itself. Group C owns the shared files until it merges; S4 adds new lines only. Each step starts when its plan dependencies are on main or in a tree it builds on. Each speed phase reports its result against its target: **milestone 7**.

S3 has nine phases, re-cut from the declaration scope read (style-unit, 2026-11-19: the declaration outcome calls the rename proofs). Each phase is one cargo-liner checkpoint and adds one answer to the `finding` reply. The first two ran in series. The rest run in three groups (cargo-liner showrunner ruling): each group runs the full suite and Python parity once, on its final tree, and merges as one. Group C runs last, after group A merges.

1. `s3-cache` (done; on main 2026-11-22): typed facts apart from their wire format; the blob fact cache in `selection.sqlite` by blob id and reader version; misses parse on all cores.
2. `s3-ledger` (done; on main 2026-11-22): read-only ledger access and the `finding` subcommand with its first answer, the source anchor, and the `observed` ledger revision.

Group A (branch `style-s3`, checkpoints done 2026-11-20; on main 2026-11-22, merge run 6, main a9dea4906):

3. `s3-site`: `original_site`, whether the original judgment still covers a site at the synced tip (`_site_proof`).
4. `s3-relocation`: `same_declaration`, the declaration in place, a gained same-name destination, or the exact blocker.
5. `s3-outside`: `outside_rename`, the source-based outside rename proof or its candidates and reasons.

Group B (branches `style-s3-rename`, `style-s3-applied` and `style-s3-footprint`, checkpoints done 2026-11-20; group merge checkpoint 8637efe on `style-s3-group-b`, 2026-11-23, waits for the merge line):

6. `s3-rename`: `rename_admission`, the anchored rename permission or its refusal.
7. `s3-rename-applied`: `rename_applied`, the ticket-aware applied check. It builds on `s3-rename`.
8. `s3-footprint`: `footprint`; then the S3 measure (needed blobs, cold time, the stop point).

Group C (branch `style-s3-declarations`, checkpoint f991c6968, 2026-11-24; on cargo-liner main in 2317a6ae8 as 520ceaf89, 2026-11-24):

9. `s3-declarations`: `declaration`, `site_evidence` and `approvals`, the complete declaration reading. The request carries an approval snapshot (decision paths and answers); Python keeps the decision-file parse. The phase also moved the S3 readers to the one oracle pin 1210fd999a: the ledger read accepts schemas 47 and 51 from one list, and the file rename plan follows the Python grammar.

Code with no consumer cannot land, so each S3 phase extends `finding`, its consumer. The `next` request and reply types (`NextOutcome`, `SelectedTicket`) move to S5, which builds `next` (style-unit, 2026-11-18).

S4 has seven phases, from the S4 scope read (style-unit, 2026-11-22). Phase 1 runs first. Phases 2, 3 and 4 run in series after it: phase 2 builds the shared source mask that phases 3 and 4 read, and the unit has one writer and one tester (style-unit, 2026-11-24). Phase 5 follows them. Phase 6 builds its ledger projection beside them. Phase 7 adds the B and D cells after phase 5 (style-unit, 2026-11-23). The full suite and Python parity run once, on the final S4 tree. The Python membership adapter moves to S5, with the publication adapter.

1. `s4-sites-regex` (checkpoint 88a4d1f58 on `style-s4-sites-regex`, 2026-11-23; on cargo-liner main as 4902fb25e, 2026-11-24): `sites` with the shared envelope, catalog input, schema 47 and 51 reads, typed `Unavailable`, and regex sites. One difference from Python is intended: `sites` lists only the requested rule. Python `_refresh_candidate_sites` lists every tier B and D rule, so one bad rule fails the request for all rules. In Rust, an invalid rule fails only its own request (style-unit, 2026-11-23, review finding F003).
2. `s4-sites-types` (checkpoint 1333da8ec on `style-s4-sites-types`, 2026-11-25): the shared source mask (`mask_source`), field affixes, variant stutter, field type stutter, struct fields and single-impl traits.
3. `s4-sites-source` (checkpoint 0707f206a on `style-s4-sites-source`, 2026-11-26): allows, test allows, observer guards, literals and test literals. `MaskedSource` keeps each literal's contents, kind, line and code-point column, as Python `mask_source` returns them (s4-sites-types review F001). `tests/sites/parity.rs` is the one parity runner for the type and source sites tests; it compares refusals and the WAL file.
A fix phase runs before phase 4 (cargo-liner showrunner, 2026-11-26): `style-split-destinations`, in `~/.claude` on `natedev-style`. A restructure finding names a move destination from its crate source root (`scan/language_stats/collect.rs`). `approved_renames.stated_split_destinations` now resolves that name to its repository path, so the refill no longer stops on ticket 1524 with `unknown crate`.

4. `s4-sites-structure` (checkpoint abe1c8a60 on `style-s4-sites-structure`, 2026-11-26): module roots, submodule names, workspace dependencies and Bevy Kana; candidate D membership. Python reads the ledger tree under the input root `/export`, so a root-level file's parent name is `export` and an absolute workspace member resolves only under `/export` (review pass 2, F003 and F011).
5. `s4-sites-prefilter` (checkpoint ddeced43b on `style-s4-sites-prefilter`, 2026-11-27): B prefilter rules over the full generator path union. A pre_filter request needs the full universe, so it takes the Python refusal of the first failing generator in Python rule order (root-local before member-local) and of any invalid sibling pattern. A direct generator request still fails only for its own rule. Every request refuses on a malformed committed root `Cargo.toml`, as the Python synced tip read does.
6. `s4-coverage` (checkpoint ce2d467e7 on `style-s4-coverage`, 2026-11-23; on cargo-liner main as 77c877600, 2026-11-24): `coverage` with observed counts and the cell projection for tier A, C and E rules. A rule that needs B or D sites gives a typed `Unavailable` answer.
7. `s4-coverage-sites` (checkpoint b41da3bf4 on `style-s4-coverage-sites`, 2026-11-27): tier B and D cells and rule counts from the native `sites` membership, with Python parity. `coverage --checkout` has the `sites` meaning. Coverage takes the full-refresh refusal, while a direct `sites` request stays rule-scoped. Cold schema 51 fixture: 0.842 s and 13 Git calls for 16 rules and 189 cells.

A follow-up phase closes S4: `s4-shared-followup` (checkpoint 2ecec98ad on `style-s4-shared-followup`, 2026-11-28). Each S4 copy of shared code is gone: the ledger read, JSON escape, glob, ignore and workspace readers, site text trim and rename pair check. The shared readers give the Python answer for `[z-a-c]` glob classes, strict ignore decoding (coverage and sites) and git replace objects. One stated exception: with a replace ref and a warm ledger, Python reuses stale saved candidate cells; Rust gives the cold Python answer.

S5 has seven phases, from the S5 to S8 scope read (style-unit, 2026-11-22, `phases/s5-s8-scope/scope_reply.md`) and its check against the S4 tree (2026-11-29). The Python selection under `next_phase` is about 2,300 lines in `style_plan.py`, with 60 ledger calls; `_select_observed_phase` alone is 542 lines. The estimate is 4.5 to 6.5 work days. Phases 1 to 5 are in cargo-liner on one branch, `style-s5`, made from `style-s4-shared-followup` (a9ea9670c), because S4 is not on main yet. They run in series: the unit has one writer and one tester. The full suite and Python parity run once, on the final tree of phase 5. The five phases merge as one, after `s4-shared-followup`. Phases 6 and 7 are in `~/.claude` on `natedev-style` and merge through sdlc. Phase 6 starts when S4 is on main and installed, and can run beside phases 1 to 5 with its own writer. Phase 7 starts when phases 1 to 5 are on main and installed.

Each Rust phase gives one complete answer and compares it with the Python answer of the same state. `next` stays read-only: Python stays the only ledger writer until S8. Selection writes the ledger today (ticket drop, waive of gone findings, decision close, followed sites, sync wait). So the reply carries those writes as an ordered list of ledger effects, and the publication adapter applies them under the `observed` check. Python reads the board a second time after it records a sync wait. `next` runs both passes in one call: the adapter reads the board once, and the second pass uses the same board (style-unit, 2026-11-30; this replaces the 2026-11-29 plan to call `next` twice). `split` (`classify_split`) is a separate command and stays in Python.

1. `s5-queue` (checkpoint 1084cc16e on `style-s5`, 2026-11-29): `queue` with `observed` and the `--state` input. Ordered candidate tickets with a reason for each exclusion: queued tickets in take order, candidate tickets from cells (`_tickets_from`, `ranked_candidates`, `eligible_cells`, `held_site_cells`, family rank, blocked cell counts) and busy files. Empty results and the unavailable board. The state file carries the branch point; the observed main tip is `origin/<branch point>`.
2. `s5-next` (checkpoint b455bd07c on `style-s5`, 2026-11-29): first, three items from the `s5-queue` review: a missing `origin/<branch point>` refuses with "fetch origin first", as Python `pushed_branch_point_tip` does; the `queue` root holds no observation code; `SCHEMA` moves to `queue/constants.rs`. Then `next` without approved decisions: the outcomes before selection in `_next_phase` (`Resume`, `MergeWait`, `SyncWait`, `Unavailable` and the `changed` field), queued tickets, the capacity loop, disjoint footprints against open tickets, family idle reasons, `StructureWait`, the style branch merge outcomes, the ledger effects, and `Selected` with each ticket's kind, family, crate, files, rules, base and the ledger row fields Python writes.
3. `s5-decisions` (checkpoint 85beabe5c on `style-s5`, 2026-11-30): approved decisions up to the buildable list: decision eligibility (approved decisions in the current and former stores, unbuilt and stale findings, build tickets), followed declarations (the S3 `finding` answers, `run_follow`), the filters for each decision (gone files, moved sites, rank, structure, scope, busy, sync, merge), the decision waits, and the decision effects (follow writes, waive, refresh, close, renumber). A buildable decision, the build turn or a queued `proposal` ticket still replies `DecisionsNotPorted`.
4. `s5-build` (checkpoint 0b0055dcb on `style-s5`, 2026-11-30): the build part of `next`: the build turn, decision limits and batches, queued `proposal` tickets, the proposal ticket and its `start` effects. It removes `DecisionsNotPorted`.
5. `s5-ticket-data` (checkpoint 24f054d76 on `style-s5`, 2026-11-30): the phase-writing data in `SelectedTicket`: pinned rule bytes, required paths, read windows, crate target kind, waived findings, review scope, sites, cells, findings and proposals. Python keeps the phase text format (`phase_text`).
6. `s5-membership-adapter` (checkpoint 765d46356d on `natedev-style` and 90db577ad on `style-s5`, 2026-12-01; on `~/.claude` main 93aecb92d4 and cargo-liner main 24e075735): with `membership=rust` in `config/style_reader.conf`, `_refresh_candidate_sites` keeps its in-process skips, then takes every listing rule from one `cargo style sites --all --tip <commit>` call and writes the same `listed_rules` and `listed_sites` rows. It refuses a reply whose tip or rule pins differ from the Python definitions. `sites` gains `--tip`, `--all` and the stored site `text` (reply schema 2). One `--all` call replaces one call per rule (Fast). `coverage` keeps its Python body; `cargo style coverage --cells` is the parity check. `ReaderSource` serves reader, selection and membership; `SelectionSource` is gone (style-unit, 2026-12-01). The Python membership stays the default until nate's go. nate gave the go for `membership=rust` on 2026-12-01 ("I am fine with a config switch as long as we only use it for what is rust enabled obviously and we should definitely measure and compare as we go"). Under `membership=rust` each refill that lists sites stores the Rust sites, then enumerates the same tip in Python. It appends one line to `membership_compare.log` beside the ledger (`~/.local/state/style/<repo>/`): the Python site count and time, the Rust site count and time, and `same` or `differ`. A difference also writes each differing site to `membership_compare_differences.log`.
7. `s5-publication-adapter` (checkpoint caf63fc1bb on `natedev-style`, 2026-12-01; on `~/.claude` main 93aecb92d4): with `selection=rust` in `config/style_reader.conf`, `next_phase` calls `cargo style next`, and `style_plan.py queue` calls `cargo style queue`. `candidate_tickets` keeps its Python body (cargo-liner showrunner, 2026-11-30). The adapter writes the state file, applies the ledger effects, then `ticket_add`, `ticket_assign` and `write_phase` from each `SelectedTicket`, and refuses a stale write by `observed`. The Python selection stays the default until S8.

S5 closes with two checks (2026-12-01). On a copy of the live ledger, the Python and Rust memberships give the same 23 rules and 3625 sites (Python 33.45 s, Rust 12.66 s). `test_style_next_adapter.InstalledBinaryTests` (d0c8e78b3f, on `~/.claude` main e9ca70c082) runs the Python selection and the installed `cargo style next` on one fixture: the output, the plan text and every ledger table match, except the four Python refill memo tables.

S6 has three phases, from the S6 section of the S5 to S8 scope read (3.0 to 4.25 work days). They are in cargo-liner on one branch, `style-s6`, made from cargo-liner main 24e075735, and run in series. Python stays the default (`selection=python`, `membership=python`) until nate's go. The scope read names a `next --count` consumer; it is gone, because the Python COUNT path is removed (31b92af5be) and Rust `next` has no `--count`.

Order after `s6-summaries` (cargo-liner showrunner, 2026-12-01, item 113):
1. Run `s6-answers` before `s6-partitions`.
2. Measure the three targets of `s6-answers`.
3. Start `s6-partitions` only if the 3 s target after one commit fails.

1. `s6-summaries`: compact rows in `selection.sqlite` for candidate membership, cells and finding outcomes, keyed by the ids of their inputs and the program version. `coverage` and `queue` read the summary rows. A selected `next` ticket reads its proof rows by identity. Reply values and order stay the same. Proof: cached against fresh values, a cold fill, stored negatives and a damaged row. The phase also carries the shared `base_rule` helper in `rule_snapshot` (cargo-liner showrunner, 2026-12-01). Part 1, the membership summaries, is on `style-s6` at ecf50e6a8 (2026-12-01). Its key covers the tree, each rule's id, pin and reach, the ripgrep identity, the Python path when a rule needs it, and the program version. Part 1 is on cargo-liner main 521f0ae662. Part 2 adds the cells and finding outcomes. A copy of the live ledger (release build, 2026-12-01) gives `coverage` 7.7 s cold and 5.2 s with the membership summary, so the cell summary stays. A cell summary needs a stored ledger version, so the `ledger_revision` table and its triggers move from `s6-answers` into part 2 (packaging, style-unit): one row, and a trigger on each ledger table except the Python refill memo tables (`refill_*`) gives it a new random value on each insert, update and delete (schema 52). With no `ledger_revision` table, `cargo style` reads no summary and stores none. Part 2 also adds the size and mtime of the Python executable to the key, as the ripgrep identity has (review finding, 2026-12-01). Follow-up after part 2, or before it if part 2 needs it (cargo-liner showrunner, 2026-12-01): make the coverage parity oracle fast, then remove the need for the 30 s child deadline. The Python oracle in `tests/coverage.rs` takes 5 to 57 s on `/build`, and a test oracle over 1 s is a defect. Options: a fixture off `/build`, a smaller fixture, or a stored oracle result. Part 2 is on `style-s6` at 440a0ec71 (2026-12-01). `coverage` replies and the `queue` cell projection are stored in `cell_summaries`, one row per request shape. The key holds the request, the membership key, the rules digest, the ledger revision, the synced tip and the global mend configuration. Each commit resolution is stored with the row and checked again with one `git cat-file` batch on a hit. A row is stored only after the ledger snapshot proves consistent. On the ledger copy (release), `coverage` takes 0.03 s on a hit, against 5.2 s before. Finding outcomes get no stored row: `next` reads the proof rows of the selected ticket by finding id (style-unit). The reader accepts schema 52, so the `cargo-style` tip must be installed before the schema 52 `~/.claude` tip goes live. Since `s6-answers` part 2, the parity tests read the observed revision from the fixture ledger, so they pass against a schema 52 checkout.
2. `s6-partitions`: source changes and partition invalidation. `next` and `coverage` recompute only the partitions that changed between the observed previous tip and the current tip. `queue` and `sites` share the membership. The partition key is the workspace member (crate) of a path; files outside every member share one repository partition. Reason: rule reach, manifest scope and the changed-crate negative proof are all per member, and one commit usually touches few members, so the under 3 s target holds. The cargo-liner showrunner (2026-12-01) refused a timing probe on the live ledger, so the choice comes from the scope read and the targets; the S6 tests measure its cost on a copy of the ledger. The unit completes the audit of the ledger tables that `next` reads (scope read, decision 2). A missing history interval, a replaced ledger or an unknown epoch causes a full recalculation. Proof: each update against a full recalculation, for a one-blob edit, a file delete, a key-changing row edit, a history gap, an epoch reset, objects that appear, ignore and manifest changes, a rule pin change, a regex configuration change, and a changed crate that invalidates an earlier negative proof. On `style-s6` at e7d8e7ce0, merged with cargo-liner main 1ef61d004 at 251d93cb6 (2026-12-02). As built, the memo unit is the followed finding, not the crate: each finding keeps a follow memo of the paths it read, and a new tip replays only the changed paths. Each hit confirms every stored read, and a Git error is a miss. Measured on natedev (release build, load 20 to 30): after one unit commit 2.87 s, hit 0.56 s, full recalculation 28.2 s, with the same reply each time. The 3 s target holds.
3. `s6-answers` (both repos): stored `next` answers under the full key of "The key of a stored answer" in `cargo-style-api.md`. The answers use the `ledger_revision` table from `s6-summaries` part 2. A valid hit with no change runs no candidate, coverage or declaration calculation. Publication still checks `observed` again. Proof: each key part changed alone, two units, simultaneous cold misses, a crash before commit, a SQLite busy timeout, and damaged or obsolete rows. Targets: a refill with no change under 1 s, after one commit under 3 s, cold under 10 s. Part 1 (abf5c1f33), part 2 (e37b5176c) and the review fixes (d389eb9b5: five outside reads that a stored answer did not record) are on `style-s6` (2026-12-01). A row records each commit resolution and each outside read with a digest (about 6,900 reads on cargo-liner). A hit checks the commits with one `git cat-file` batch and runs the reads again in parallel. Measured on a scratch clone of the live cargo-liner repo with a ledger copy (release build, load 42 to 46): cold 36.5 s, no change 0.32 s, after one unit commit 34.0 s. Each hit gave the same reply as its miss. The no-change target holds. The cold and after-one-commit targets fail, so `s6-partitions` runs next (item 113). Part 2 also fixes the staff timeout key: `~/.claude` renamed it to `remote_seconds` on 2026-11-21, so a remote staff read in Rust `next` failed.
4. `s6-facts` (after `s6-answers`; cargo-liner showrunner, 2026-12-01): measure the Python facts path (the `facts` stdin request that the Python adapters use) with stored readings against parsing the text again. If parsing again wins, remove the stored readings in the same phase: no reader then needs `blob_readings`, and the live store (13 GB) keeps only the membership and cell answers. Reason: in `s6-answers`, `next` with 1814 stored readings took 23.4 to 57.9 s, and with the git text parsed again 16.3 to 20.5 s, with the same reply (release build, ledger copy). Decoding a stored JSON reading costs more than lexing the source again. So `next` and every `FindingSource` reader read source text from git only. Done on `style-s6` at d20ff93c7, merged with cargo-liner main e7a3b733f at c0f854a3f (2026-12-02). Measured on 1561 `.rs` blobs at cargo-liner main, with byte-identical replies: parse again 0.42 to 0.53 s, stored readings 2.23 to 2.31 s on the live 13 GB store and 0.37 to 0.58 s on a fresh store, cold fill 1.32 to 1.46 s. Parsing again wins, so `blob_readings.rs`, its schema constants and the reader version are removed. The code drops no table: the open paths ignore the old tables, and the director drops `blob_readings` from the live store later.

All phases reuse `selection.sqlite`; there is no second blob store. Since `s6-facts`, no request stores blob readings; the `facts` request parses each blob again. Each process writes its new rows with `INSERT OR IGNORE` in one short WAL transaction at the end of its request. A busy, invalid or missing row costs time and never changes the answer.

S7 and S8 have seven phases, from the S7 and S8 sections of the S5 to S8 scope read (style-unit, 2026-12-02). S7 runs in cargo-liner and `~/.claude` beside the S8 shadow replay. No production caller changes its route in S7. Python stays the default until nate's go.

1. `s7-replay` (both repos): a timer around the complete opted-in `next-phase` on private copies, built on the `s8-harness` capture (`selection_compare.py`). It records start, board, dirty paths, SQLite, Git, cache, parse, selection, reply encode, publication and dispatch as exclusive stages. Proof: each run uses the same source inputs, the timed scope includes the adapter and the writes, and the final rows and bytes match. Done 2026-12-02: Rust on `style-s6` at 9a0dc5949 (`STYLE_STAGE_TIMES` report), Python `selection_compare.py measure` with the adapter stages (`style_stage_times.py`).
2. `s7-preselect` (`~/.claude`, Rust only if needed): make the Python work before selection fast. `s7-replay` measured a refill of `cargo-liner-style` on a private copy at 17.6 s cold and 18.6 s warm, with the Rust `next` child at 0.09 s. The withdrawal of superseded tickets took 17.0 s, of which 15.9 s is the eager five-fact tip read of 1528 blobs (`withdraw_superseded` through `_superseded` and `_synced_tip`). Proposal completion took 4.2 s, start 1.3 to 1.7 s, the Berth board 1.8 s, the dirty-path read 0.8 s and `write_phase` on resume 1.1 s. First a Python fast path: read tip facts only for the tickets that need them, skip proposal completion when no proposal changed, and skip a renumber that repeats. Then the start, board, dirty-path and resume-write costs. Port the withdrawal plan to Rust (`coverage/superseding.rs`, `coverage/comparison.rs`) only if the refill still misses its targets. Proof: `selection_compare.py measure` before and after on the same capture, with the same replies, rows and files, on a resume capture and on a new-work capture (a unit with no open ticket). The new-work capture needs a private `tmpfs` at `~/.local/state/proposal-issue/locks` in each trial sandbox: today Python stops at `proposal_issue.py:267`, because the sandbox keeps that folder read-only (found 2026-12-02 for item 113).
3. `s7-proof` (both hosts): the installed release on natedev and on the Mac, on the same capture. Scenarios: warm with no change (under 1 s), warm after one commit (under 3 s), one ticket assigned (under 3 s, `write_phase` under 0.1 s), cold (under 10 s, provisional), and ledger, decision and wide edits reported apart. At least three cold trials and twenty warm trials in fresh processes; each warm target applies to p95. Memory: 2 GiB charged and no swap on natedev; Mac RSS reported apart. A missed target goes to nate as a speed-target or design question.
4. `s7-inventory`: each Python file in `scripts/style` that stays after S8, with its line count, test count, imports and commands, plus the measured release and each target result. Each proposed removal traces to a Rust check, a Python test that stays, or nate's removal approval.
5. `s8-shadow`: the shadow replay. `selection_compare.py run --repo <checkout> --unit <staff unit>` runs the Python and the Rust selection on private copies of the same state and logs `same` or each difference beside the live ledger. The first replay ran 2026-12-02 (unit `cargo-liner-style`, tip 8d155ad6b): same reply, Python 26.19 s, Rust 22.39 s. The formal two days of shadow start after S7, with zero unresolved differences and coverage of the planned outcomes, on both hosts.
6. `s8-switch`: needs `s8-shadow` and nate's go. `next-phase` and `queue` default to the Rust selection, with a config route back to Python for the rollback window (one day unless nate sets another). Proof: normal writes and recovery on both hosts, and a rollback after a published assignment that resumes the same ticket with no duplicate.
7. `s8-remove`: needs the rollback window and nate's removal approval. Removes the old Python selection and the approved parity tests; the adapter, ticket writers and live CLI entry points stay.

### `syn` and reuse

1. `syn`: the reader copies the Python tokenizer, because the cutover proof needed equal output. That reason ends when the Python selection is gone (S8) and N1 is settled. Then measure `syn` (already a workspace dependency, 3.0.6) against the tokenizer on the 25 MB cargo-liner corpus, with fact equality. An earlier probe parsed 25 MB with `syn` in 0.22 s on eight threads.
2. `cargo-mend/src/rust_syntax` (about 2,400 lines: parsed sources, module map, identifier rules): evaluate in S3 for the module map and declarations. cargo-mend is a binary crate; use needs a shared library, which comes only with a measured need.
3. `cargo-berth/src/git` (about 12,800 lines): it reads refs, status, worktrees and history. The reader's Git code (197 lines) reads blobs by tree. Evaluate in S4 for history and revision comparison, where the profile shows Git cost (about 12%). Same library rule.
4. A shared library follows the `tui_pane` pattern: a path dependency on main, and the release step pins the published version. A library that cargo-mend uses must be published.

## The end state after S8

Source: nate, 2026-11-17, through dwight: "At some point can we retire the python code around style mgmt?" Answer: yes. No plan holds this work yet. These rules keep S3 to S8 from making it harder.

1. All style management runs in `cargo style`: selection, the ledger, the rule catalog, setup, gate, verify, checkpoint, sync, lint, bulk runs, crate runs and proposals.
2. Python keeps only the thin adapter to the production: the reservation board, the units and the workers.
3. The ledger after S8. Today `cargo style` reads `ledger.sqlite` read-only, and Python is its only writer (`cargo-style-api.md`, "The request").
   1. The ledger keeps its path and its schema. No migration step.
   2. Each Python command that writes the ledger moves to `cargo style` as one unit: its reads, its writes and its tests. After a move, `cargo style` is the only writer of those tables.
   3. The `ledger_revision` triggers are in the schema, so the stored-answer key stays correct while both languages write.
   4. When the last Python writer moves, `cargo-style` owns the schema and its changes.
4. In S3 to S8, no choice puts new style logic in Python. A new answer goes into `cargo style`, and the adapter only passes it on.
5. Tests: a check moves to Rust with its command, or it stays in Python. A check is removed only with nate's go.
6. S7 gives an inventory: each Python file in `scripts/style` that remains after S8, with its line count and its test count. On 2026-11-17 the folder has about 41,300 lines of code and 45,500 lines of tests.
7. The unit moves from sdlc to the cargo-liner showrunner after M3 and before S3 (nate, 2026-11-17: "Later."). M2 and M3 do not change.

## Removal of the Python style code (items 1682 to 1697 and 1703)

Source: nate, 2026-12-02 18:49 EST (Studio page, item 113): split the item into work items, sequence them, and run in parallel what the links allow. Sizes: the removal study of 2026-12-01 (`python_removal_scope.md`). Parallel sets: cargo-liner showrunner ruling, 2026-12-02 18:59 EST. A second Codex writer and tester join from R1 on.

| Item | Work | After | End (EST) |
| --- | --- | --- | --- |
| 1682 | S7 speed, with the cargo-style memory fix (under 1 GiB) | — | Dec 6 |
| 1683 | Rust and Python comparison (S8 shadow): 20 comparisons of both paths | 1682 for the new-work path | Dec 6 |
| 1684 | S7 timing proof on natedev and the Mac | 1682 | Dec 7 |
| 1685 | The switch, with nate's go and one day of observation | 1683, 1684 | Dec 8 |
| 1687 | R1: remove the Python selection | 1685 | Dec 11 |
| 1688 | R2: remove the parity and oracle tools | 1687; nate's N1 and N2 | Dec 12 |
| 1689 | R3 build: finding proofs in Rust, behind the `finding` setting | 1682 | built Dec 5 |
| 1703 | R3 removal: the three Python proof files; nate's go | 1687, 1689 | Dec 12 |
| 1690 | R4: remove the Python refill cache | 1687 | Dec 14 |
| 1691 | R5a: Rust writes the tickets (55 to 71 hours after the prototype) | 1689 | Dec 21 |
| 1692 | R5b: Rust writes the held findings | 1691 | Dec 25 |
| 1693 | R5c to R5e: Rust writes the rest of the ledger and owns its schema | 1692 | Dec 30 |
| 1694 | R6: gate, verify, checkpoint and widen in Rust | 1691 | Dec 28 |
| 1695 | R7: proposals in Rust | 1703, 1692 | Jan 2 |
| 1696 | R8: rule catalog and setup in Rust | 1693 | Jan 5 |
| 1697 | R9: lint records and bulk runs in Rust | 1693 (R5d) | Jan 1 |
| 2432 | Style migration: the python or rust settings are removed when all parts run in Rust. Done when `reader`, `selection`, `membership`, `finding` and `ticket` are gone from `config/style_reader.conf`, no code reads them, and no Python path that a setting selected is left | 1688, 1690, 1694, 1695, 1696, 1697, 1703 | Jan 5 |
| 113 | The goal: style management runs in `cargo style` | 2432 | Jan 5 |

Parallel sets: 1683 with 1684; 1689 with 1683 to 1687; 1688, 1690 and 1703; 1694 with 1692 and 1693; 1695 with 1693; 1696 with 1697.

Early build (proposed to the showrunner, 2026-12-02): R3 and R5a can be built before R1 behind a setting, the `membership=rust` way (nate, 2026-12-01: a setting moves only a part that Rust does completely, and each moved part is measured and compared). R3 uses `cargo style finding`, which already gives all four proofs. R5a follows R3, because ticket withdrawal uses the finding checks. R4 cannot: its files serve only the Python selection. The critical path is 1691, 1692, 1693, 1696, 2432, then 113. A Python check is removed only with nate's go. The `finding` and `ticket` settings are new keys in `config/style_reader.conf`, each `python` or `rust`, default `python`. nate approved both on 2026-12-05 14:39 EST (via dwight). That is not a go to set either one to `rust`. Item 2432 removes every python or rust setting when all parts run in Rust (nate, 2026-12-05 14:39 EST). The Rust selection runs live for at least 3 days before R1 merges.

## Milestones (messages to dwight)

1. The draft plan is ready for review.
2. S1: today's times are measured; a target is set for each use.
3. M1: `cargo-style` is on cargo-liner main and installed on natedev and the Mac.
4. M2: the Python client runs the installed `cargo-style`; the build on use is gone.
5. M3: the Rust is out of `~/.claude`; an AWS gate has zero style failures.
6. S2: the API design for speed is ready for review.
7. S3 to S8: each speed step that reaches or misses its target.

Outside the milestones, style-unit writes to dwight only for a decision nate must take, a block, or an ETA change of more than one hour.

## Work order across units (sdlc's call)

1. The main-red fix (done: main 01a2815b0).
2. The phase 6 checkpoint (`~/.claude`).
3. M1, M2, M3, then S1 and S2. S1 can start after the phase 6 checkpoint, beside M1.
4. bf5-style when devtools/bf5 is on main.
5. S3 to S8.

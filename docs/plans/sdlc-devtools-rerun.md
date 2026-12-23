# sdlc-devtools-rerun

> **Status: IMPLEMENTATION PLAN — phased, delegate-ready.** Make the production tools safe to run again after a stop or a failure part way. Each phase fixes one cause in one shared place, moves every copy onto it, and adds a check that refuses a new copy, or names the copies its check cannot see. Phase 1 is the file writer.


> **Runs after:** the sdlc-devtools-tests plan is done (sdlc showrunner, 2026-10-30: this plan runs after it). This binds every phase below.

## Source

The user, through the sdlc showrunner, 2026-10-30: "all of our tools need to be idempotent", "i mean tools of this nature" (stop, restart, move, transfer, retire, rename, merge, record steps), "only for things that benefit from idempotency". The user, 2026-10-30: no copies without the user's approval; when many things break the same way, the copy is the cause.

**What `docs/plans/sdlc-rerun-sweep.md` covers, and where this plan differs.** The sweep (sdlc-phases Phase 16, read at `097b1a0d`) lists 123 rows, one per fault site, routed to each owner. Since then owners fixed many rows one site at a time (checkpoints 782115f4 unit-board 19 rows, fae386a7 and de48febf rename/rename_unit/retire/transfer, c11604e2 merge_checkpoint, b142c615 / 35e8ce87 / a6246f7d messaging, 12b4948b style, 0bf90614 herdr, 97aa0200 and 8dc7b914 hierarchies, 208025a5 accounts, bed23082 efficiency, 5a832e6f screenshot). sdlc-phases Phase 17 takes five rows and builds `scripts/lib/process_start.py` with `check_owner`; Phase 20 takes the verify.sh wait id. Both are done on sdlc-phases at `b8afa569`, which is not yet on main. This plan does not repeat the rows. It groups faults by cause, and for each cause names the one place that fixes every site, so a per-site fix is not written again. It also adds faults the sweep did not list (inventory rows marked *new*).

**Recheck of the sweep rows on origin/main `c9381f22`** (three read-only checkers, 2026-10-30; table in the scratchpad file `rerun_sweep_check_main_c9381f22.md`): of 123 rows, 76 are fixed, 3 partly fixed and 44 open. sdlc-phases Phase 17 holds 5 open rows (`assign.py:363`, `findings.py:1218`, `verify.sh:2065`, `verify.sh:1157`, `end_session.sh:87`). The other rows go to the phases below by class, when the phase's goal fixes them; a row with one site and no shared cause goes to its owner:

| Class | Open rows (main line) | Phase |
|---|---|---|
| A in-place write | `memory_admit.py:2290`, `sweep.py:2142` | 1 |
| E linked worktree deleted before git forgets it | `remove_run_scratch.py:118`, `folder_audit.py:256` | 2 |
| E other delete or move before success, one site each | `scratch.py:202`, `codex_hooks.py:237`, `build_hold.py:1173`, `buildlog/record.py:497`, `send.py:1213` | owner |
| C pid only; H owner is the shell, not its group | `astra_roles.py:276`; `memory_admit.py:1451` (its own rule in Phase 3) | 3 |
| B claim with no owner | `board.sh:329`, `design_roles.py:753`, `feature_log/inventory.py:566` (partly), `settle.py:791` (partly: plain `down` gives no expiry; obsolete: code deleted) | 4 |
| A exclusive create, then write | `accounts.py:881`, `astra_work.py:167`, `tmp_sweep.py:1140` | 5 |
| D notice marked before it is sent | `send.py:949`, `send.py:1614`, `settle.py:1843` (obsolete: code deleted), `main_sync.py:122` | 6 |
| F rerun refuses its own partial output, one site each | `role_map.py:587`, `refusal_watch.py:949`, `design_roles.py:927`, `:1009`, `:1438`, `merge_gate.py:1145`, `:1057` | owner |
| D state and its event in two steps | `progress_history.py:1474`; `:5696` closes with `publish_wait` (`b8afa569`, Phase 1's dependency) | 8 |

**Obsolete: code deleted** (the user's go on natedev's proposal, through the sdlc showrunner, 2026-10-30). Shutdown and herdr delete the stop records (`agents/shutdown_record.py`), the stop conductor (`shutdown/settle.py`), the transfer journal (`production/transfer_unit.py`) and the long rename steps (`production/rename.py`, `production/rename_unit.py`). Rows in that code are marked obsolete below and get no fix; Phase 1's check skips exactly those paths until they leave main. The rest of the old hold (`pane_record.py`, `restart.py`, `lib/relaunch.py`, `production/rename_state.py`) is no longer held: a row there is the named phase's work, checked again on main at that phase's Work Order. sdlc-phases Phase 17 changed some of these files before the hold (81e41ae5); Phases 3 and 8 only wait for that code to reach main.

Read on origin/main `c9381f22` (2026-10-30 12:41 EDT); facts marked `256a7214` or `b8afa569` were read at those commits on 2026-10-30. Counts come from an AST and grep scan of `scripts/` without test files, fixtures and `*_test_support.py`.

### Inventory: tools of this nature

Q1 stop-and-rerun finishes · Q2 live check, not stored status · Q3 failure keeps what a rerun needs · Q4 one failure does not stop unrelated steps · Q5 each mark has an owner or expiry and a clear command. "ok" = no fault found in this read.

| Tool and lasting state | Q1 | Q2 | Q3 | Q4 | Q5 | Rank | Phase |
|---|---|---|---|---|---|---|---|
| `message/send.py` `--key` claim (*new*) | no: `claim()` records the key before delivery (`256a7214` `:967-987`), with no owner | ok | ok since 969f229b: a failed, refused or held keyed send gives back its claim; a queued or kept send keeps it (`256a7214` `:2245-2248`) | ok | no clear for a non-emergency claim but `reopen` | at risk | 6 |
| 7 "notified" marks saved before the send (sweep rows: `five_hour.py:92`, `codex_winddown.py:233`, `main_sync.py:122`, `send.py:1389`, `stall_watch.py:679`, `settle.py:1568` (obsolete: code deleted), `dailies_input.py:1095`) | no, where still open | ok | — | — | no expiry | at risk; some fixed per site | 6 (`settle.py`: obsolete: code deleted) |
| `production/transfer_unit.py` journal (*new* fault) | at risk: `_commit_only` (`:248-254`) adopts an earlier commit only when it is HEAD; after another merge-branch commit the rerun runs `git commit --only` on clean paths, which fails with nothing to commit, so the rerun stops (prove with a test) | ok: stop and relaunch read live state | ok | ok | ok | at risk | 7 (obsolete: code deleted) |
| `production/rename.py`, `rename_unit.py` journals | ok since fae386a7 | ok | ok | ok | ok | safe; 3 copies of one step runner (`rename.py:597-650` step names, `rename_unit.py:1147-1290` and `transfer_unit.py:573-636` step counts) | 7 (obsolete: code deleted) |
| doc commit or adopt: `add_unit.py:789` `commit_paths` (used by `retire_unit.py:702`, `resume_unit.py:231`, `promote_showrunner.py:268`), `transfer_unit.py:248`, `rename_unit.py:540`, `rename.py:585` and `:792`, `production_lifecycle.py:222-231`; `promote_showrunner.py:116` only checks that a doc is committed | mixed: three adoption rules (status clean, HEAD subject, subject in log) | — | — | — | — | at risk; 6 commit sites | 7 (transfer_unit, rename_unit, rename sites: obsolete: code deleted where the deletion takes them) |
| linked worktree removal: `remove_run_scratch.py`, `folder_audit.py:256-260`, `retire_unit.py:710`, `production_lifecycle.py:558`, `waiting.py:298`, `style_sync.py:284`, `perform_deletion.sh:58-62`, `lib/scratch.py:263` | — | — | no in two (sweep `remove_run_scratch.py:118`, `folder_audit.py:256`): folder deleted before git forgets it | — | — | at risk; 8 copies | 2 |
| exclusive-create content files: `astra_work.py:167`, `tmp_sweep.py:1140`, `astra_review.py:184`, `accounts.py:883`, `issue_score/blind.py:111`, `score_issues.py:195`, `:250` | no where a rerun uses the same name (`astra_work.py`, `tmp_sweep.py`, `accounts.py`): a stop leaves a part file that the rerun refuses; `astra_review.py`, `blind.py` and the `score_issues.py` streams make a fresh name each run | — | — | — | — | at risk | 5 |
| claims and lock dirs that outlive their process: `five_hour.py:230`, `board.sh` lock dir (sweep `:329`), `sync_codex_catalog.sh:73`, `run_sync.sh:43`, `feature_log/inventory.py:564` | no | no | — | — | no owner, expiry or clear | unsafe where open | 4 (`five_hour.py:230` is a notice mark: 6) |
| stored pid checks `os.kill(pid, 0)` / `kill -0`: 31 files; Phase 17 moves 10 | — | no in 21 files outside Phase 17 (sweep `astra_roles.py:276`) | — | — | — | at risk | 3 |
| `build_hold/build_hold.py` release (sweep `:1173`) | no: `release --resume` needs a holder file (`:757`, `:1325`); no checkpoint since the sweep | ok | no | ok | ok | unsafe; natedev builds owns | route |
| `direct/progress_history.py` start-phase (sweep `:1480`, now `:1475`), turn wait (`:5634`) | no: state saved before the event; the turn wait closes with `publish_wait` (`b8afa569`) | ok | ok | ok | ok | unsafe; roles-unit owns | 8 |
| `shutdown/settle.py` hold registration, timers, stopped status (sweep `:786`, `:833`, `:1217`) | no (`:846`, `:1843`) | ok | — | — | partly (`:791`) | at risk; accounts-unit owns | 4, 6, route (obsolete: code deleted) |
| `production/merge_gate.py` push after merge (sweep `:1124`, `:1000`) | no (`:1145`, `:1057`) | — | — | — | — | unsafe; natedev builds owns | route |

**The shared causes (the copy is the cause):**

- **File writer.** `scripts/lib/atomic_file.py` `write_text_atomic` exists, and 21 files call it. 98 files (127 functions) write a temp file and replace the target with their own code; 22 of them use one fixed temp name (`with_suffix(".tmp")`) that two writers share. `truncate()` remains at 8 call sites in 7 files (offload 2, five_hour, merge_checkpoint, schedule, shot_report, sweep, worker_names), read at `cd7dfef98`. More in-place JSON writes: `assign.py:330`, `:350`, `:399`; `progress_history.py:5697`; `silence.py:130`; `review_regime.py:234`; `shot_report.py:901`. The herdr-worker-panes plan already sets this rule for its own phases ("One file writer").
- **Owner check.** `scripts/lib/process_start.py` `check_owner` (sdlc-phases Phase 17, done at `b8afa569`, not yet on main). 21 files keep a stored-pid probe outside its Files list.
- **Claims.** No shared claim helper. 71 files use `flock`, which the kernel releases when the process ends; about 8 claims and lock dirs outlive their process with no owner check.
- **Notices.** `send.py --key --repeat-minutes` is the one place for "send once". Since 969f229b it gives back a failed claim, but a claim has no owner, and callers keep their own "notified" marks beside it.
- **Lifecycle steps.** Six doc-commit sites with three adoption rules; the three step runners are in deleted code (obsolete).
- **Worktree removal.** Eight removal paths; `lib/scratch.py` already documents the safe form (`git worktree remove --force`).

**Not in this plan.** Open rows with one site and no shared cause go to their owners through the sweep: class E `scratch.py:202` (adopt), `codex_hooks.py:237`, `build_hold.py:1173` (release), `buildlog/record.py:497`, `send.py:1213`; class F `role_map.py:587`, `refusal_watch.py:949`, `design_roles.py:927`, `:1009`, `:1438`, `merge_gate.py:1145`, `:1057` (push after merge).

## Delegation Context

- **Project:** `~/.claude` — Claude Code commands, skills, hooks and scripts that run the user's productions.
- **Stack:** Python 3.13, standard library only; bash; Markdown.
- **Key files:**
  - `scripts/lib/atomic_file.py` — the one file writer (owner: unit-board-unit; agree any change with it first)
  - `scripts/lib/process_start.py` — the one owner check (sdlc-phases Phase 17; owner: phases-unit)
  - `scripts/lib/rerun_test_support.py` — the one rerun test harness: disposable HOME and repo, one-shot `git` and command stops (`fail_git`, `stop_command`)
  - `scripts/lib/scratch.py` — scratch folders and the safe worktree removal
  - `docs/plans/sdlc-rerun-sweep.md` — the per-site rows and their owners
- **Test:** each module's own suite, `python3 -m unittest discover -s scripts/<folder> -p '<test file>'`, from the worktree root.
  Targeted test: `env HERDR_BIN=/nonexistent/herdr python3 scripts/production/gate.py --repo . --tests-only --full`.
  Run it from the worktree root after `build_hold.py status` shows no natedev hold that is not ours.
- **Lint:** `basedpyright <changed Python files and every caller module>` passes when its output has the `0 errors, 0 warnings, 0 notes` line; the exit status says nothing.
- **Invariants:**
  - One place for each thing (user, 2026-10-30). A phase moves every copy of its cause onto the shared place, deletes the copy, and adds a check that refuses a new one. Where the check cannot see a copy (shell writers, Python in a string, a caller's own notice mark), the phase says so and names the sites. No forwarding wrapper that only calls the shared place.
  - After a stop or a failure at any step, a rerun ends in the same state as one clean run. A rerun of a finished run reports done and changes nothing (user, 2026-10-30, as in herdr-worker-panes "Rerun-safe tools").
  - Each rerun test uses `scripts/lib/rerun_test_support.py` or the module's own existing fixture. No second fault-injection harness.
  - Tests use fixtures; they never read live state (`~/.claude` main, `/tmp/claude`, `~/.cargo/bin`).
  - Python is typed throughout, with no `Any` and no file-level type ignores (user, `~/.claude/CLAUDE.md`).
  - Owners: natedev owns `verify.sh`, `merge_gate.py` and `build_hold.py` (ask natedev before an edit, memory `devtools-unit-goals`); shutdown-unit owns `scripts/agents/`; accounts-unit owns `scripts/accounts/`; models-unit owns `scripts/agents/`. A phase that changes their files agrees the edit with the owner first and names each owner in the checkpoint notice.
  - All text uses Simplified Technical English (user, 2026-10-18).

## Phases

### Phase 1 — Every state file write goes through the one file writer  · status: todo
**Depends on:** sdlc-phases Phase 20 (b8afa569: `write_text_atomic` keyword `create_parent`) on main
**Owner:** phases-unit (sdlc showrunner, 2026-10-30); the rest of this plan stays with devtools-unit.

#### Work Order

**Goal:** a stop at any line of any state write in a Python module leaves the old file or the new file, never part of one; every such write uses `scripts/lib/atomic_file.py`; and a test refuses each new local copy that it can see (**The check**, below).

**Spec:**

- The one place: `write_text_atomic(path, text, *, create_parent=True)` in `scripts/lib/atomic_file.py` (temp file beside the target from `mkstemp`, `fsync`, mode kept for an existing file and `0o666 & ~umask` for a new one, `os.replace`, folder `fsync`; `create_parent=False` leaves a missing folder an error). The phase builds on it and adds no second writer (sdlc showrunner, 2026-10-30). Its one change is a keyword-only `mode: int | None = None`: with a mode, the temp file gets that mode before `os.replace`, so the file never shows a wider mode; `None` keeps today's rule. unit-board-unit agrees the `atomic_file.py` change. Callers that publish private files pass `mode=0o600`: `accounts.py:2509` `_atomic_write` (it sets `0o600` on every write) and the `worker_names.py:79` recovery image. A caller that needs a private folder makes it before the call, as `accounts.py:2510` does now. A caller that writes bytes of text writes that text through it. A caller whose bytes are not text goes to the sdlc showrunner before the Work Order; the phase adds no writer for it.
- **Copies.** Each function outside `atomic_file.py` that writes a temp file and then replaces the target with it (`os.replace`, `Path.replace`, `Path.rename`) becomes one call to the shared writer. The caller keeps its own serialization at the call, for example `atomic_file.write_text_atomic(path, json.dumps(value, indent=2) + "\n")`, so no file changes its bytes. A local writer function (`_atomic`, `_atomic_write`, `write_atomic`, `atomic_json`, `atomic_text`, `atomic_write_text`, `write_json`, `_write_json`, `_atomic_json`, `replace_text`, `_replace`) is deleted, and its callers call the shared writer. The fixed temp names (`<name>.tmp`) go with the copies.
- **In-place rewrites.** A rewrite that truncates the data file (`seek(0)` + `truncate()`, or `write_text` on a state file that a later run reads back) moves to the shared writer. These callers hold `flock` on the data file itself, and a replace gives the path a new inode, so a lock on the old inode no longer serializes writers. Each such caller first moves its lock to a sibling `<name>.lock` file that it never replaces, then writes with the shared writer under that lock. Every reader and appender of a replaced file is a caller too: it takes the sibling lock first and opens the data file only while it holds that lock, and a function that replaces the file and then appends opens it again after the replace. Example: `worker_names.migrate_locked_journal` (`worker_names.py:56`) rewrites a journal in place under the data-file lock, and `accounts/moves.py` `append_move` (open `:294`, append `:312`) and `append_routing` (open `:447`, append `:461`) append through that same handle after it; `role_map.py:562` also calls it. **Transition:** a process that started before the merge still locks the data file, and an old writer that opened the file before a replace writes to the old inode. The merge restarts each daemon that imports a changed module, through that daemon's own service restart, and the checkpoint notice names them with their owners. A merge never stops or resumes a Claude or Codex session: a session uses shutdown's stop and resume only (sdlc showrunner, 2026-10-30).
- **Copies the sweep fixes added** move too: `quota_alert._write_state` (fixed `.state.tmp`), `detection_rules` `staged_receipt`, `worker_names` lines 77-86, `silence.release`, `hana_shot._write_launch_state`, `issue_score/client._write_pending`, `style_admin.replace_text`, `bulk_rename.atomic_json` and `BatchIntent.recover`, `five_hour.save_delivery`, `codex_winddown._save_quiet_notice_state` (obsolete: code deleted).
- **Out of scope** (author's scope note): append-only journals (`a` mode, one line per write, readers skip a part last line), except a journal rewrite such as `worker_names.migrate_locked_journal`, which is in scope; moves of whole files or folders that are not a write (archives, `*.removing` renames); exclusive-create files (Phase 5). Remaining work, which this phase and its check do not cover: shell scripts (`mv "$tmp" "$target"`), which have no shared writer yet, and Python in a string that a child runs (`send.py:213` `RELAY_EXEC`), which the parser cannot read. The as-built names both.
- **The check.** New `scripts/lib/test_one_file_writer.py` parses every `scripts/**/*.py` except test files, fixtures and `*_test_support.py`. It refuses (1) a function, other than in `atomic_file.py`, in which one name is both written (`write_text`, `write_bytes`, `open(..., "w"|"wb")`, `os.fdopen`, `mkstemp`) and passed as the source of `os.replace`, `Path.replace` or `Path.rename`; (2) a `truncate()` call on a handle opened on a path, outside `atomic_file.py`; (3) a whole-file JSON write outside `atomic_file.py`: `write_text` or `write_bytes` whose argument holds a `json.dumps` call, or `json.dump` into a handle opened with `"w"`; and (4) a forwarding wrapper: a function whose body is only one call to `write_text_atomic` that passes on its own parameters. Each refusal names `path:line` and says "use scripts/lib/atomic_file.py". The check cannot tell a plain-text state file from an output file, so it does not refuse a plain-text `write_text`; the dispatch list names those state files, and they move with the rest. The merge gate finds this test module itself (sdlc-devtools-tests Phase 1).
- **Callers on origin/main `c9381f22`** (the check prints the exact list at dispatch; a hit that is a move, not a write, is left and the check's rule is narrowed, not given an allow list; the check skips only the obsolete paths named above, until they leave main above, and the phase that follows the answer removes the skip): accounts (accounts, moves, new_account, next_moves, outage_alerts, refusal_watch, refusals, role_map, unit_watchdog, worker_names); astra (astra_roles, design_roles); bevy_upgrade/upgrade_record; build_hold/build_hold; build_targets/build_targets; buildlog (ci, disk, launches, mac_idle, record, rust_release, sync); claude_to_codex/sync; direct (assign, board_json, final_pass, findings, phase_table, progress_history, step_record, worker_state); feature_log/inventory; hana_shot/hana_shot; herdr (detection_rules, herdr); hierarchies/worker_owners; hooks (banned_words_lib, codex_hooks, conversation_pause); issue_score (apply_labels, client, score_issues); lib (relaunch, scratch, unit_runs, urgency); lint (memory_admit, sweep, tmp_sweep); mac_test (copy_watch, mac_test, offload); message (escalate, install_codex_agents, postmaster, rca, send); model_study (compare, model_study, phases, report); nix_env/heal; notify (auto_silence, review, silence); prioritize/renumber; production (affected_modules, autocompact, ci_points, codex_winddown (obsolete: code deleted), log_backup, merge_gate, proposal_issue, review_pause, review_regime, stall_watch, rename_state); review_links/review_link; shot_report (changes, episodes, shot_report, transcripts); shutdown (pane_record, restart; settle and shutdown_record: obsolete: code deleted); statusline/counts_row; style (bulk_rename, coverage_report, style_admin, style_plan); usage/waste_watch; whoami (account, agent_notes, codex_pacer, five_hour, quota_alert, usage_store).

**Files:**
- `scripts/lib/test_one_file_writer.py` — new: the copy check
- `scripts/lib/atomic_file.py`, `scripts/lib/test_atomic_file.py` — the `mode` keyword and its test (unit-board-unit agrees)
- each caller module in the Spec list, and its own test file where a lock moves to a sibling file
- `scripts/lib/test_one_file_writer.py` — the rerun test below

**Workers:** `2 writers` — split by folder; nothing is a hub file.
- `impl` — accounts, agents, astra, bevy_upgrade, build_hold, build_targets, buildlog, claude_to_codex, direct, feature_log, hana_shot, herdr, hierarchies, hooks, issue_score
- `test` (opens as impl) — `scripts/lib/test_one_file_writer.py` first, then lib, lint, mac_test, message, model_study, nix_env, notify, prioritize, production, review_links, shot_report, shutdown, statusline, style, usage, whoami

**State:** changes how every listed record, claim, roster and marker is written, not what it holds or its file mode; a lock moves from a data file to its sibling `<name>.lock`.

**Constraints from prior phases:** none.

**Acceptance gate:**
- `python3 -m unittest scripts.lib.test_one_file_writer scripts.lib.test_atomic_file` green: the check finds no copy, and a `mode=0o600` write makes a new file whose temp file has mode `0o600` before the replace.
- A rerun test that fails on the tree before the fix: an `accounts/worker_names.py` rewrite stopped after its first byte (a fault in the write) keeps every record, and the next run reads them.
- A lock test for one moved lock: two processes rewrite one record under the sibling lock, and no write is lost.
- A journal test: `append_move` on a journal that `migrate_locked_journal` replaces keeps the new line in the file that the next reader opens.
- basedpyright prints `0 errors, 0 warnings, 0 notes` on the changed files and every caller module.
- The full merge gate is green.
- The checkpoint notice names each owner unit whose files the phase touches, and each daemon the merge restarts; natedev agreed the `build_hold.py` and `merge_gate.py` edits before the edit.

### Phase 2 — Every linked worktree removal goes through one function  · status: todo
**Depends on:** none beyond the plan-wide one

Eight paths remove a linked worktree, each its own way, and two delete the folder before git forgets it (sweep `remove_run_scratch.py:118`, `folder_audit.py:256`): each reads the source repo from the folder, deletes the folder, then prunes, so a stop after the delete loses the source and no rerun finds the stale entry, which then blocks the branch. Goal: one function in `scripts/lib/scratch.py`. Before any delete it writes a pending-removal record that names the target and its common git folder, as `scratch.remove` does now (`removal_record`); a rerun reads the pending records, so it finds a target whose folder is already gone and prunes its source. It keeps what `style_sync.remove_lint_dir` (`:263`) does now: a checkout with no `.git` file (a stopped `worktree add`) is deleted first and then removed from git, `--force` twice removes a locked registration, and the owner record stays until git no longer lists the target; its tests (`test_style_sync.py:786`, `:793`, `:849`) stay green. Each caller keeps its dirty-worktree rule through a force argument: `retire_unit.py:710` and `production_lifecycle.py:558` refuse a dirty worktree (no `--force`), `perform_deletion.sh:58-62` tries without `--force` and then with it, and the scratch and lint paths force. A linked worktree inside the target is removed first, through the same function, with the same force level. Callers: `remove_run_scratch.py`, `folder_audit.py`, `retire_unit.py`, `production_lifecycle.py`, `waiting.py`, `style_sync.py`; `perform_deletion.sh` calls it through `scripts/lib/py`. A check refuses `"worktree", "remove"` and `rmtree` of a linked worktree outside it. Owners: models-unit (`scratch.py`, `remove_run_scratch.py`), resources-unit, shutdown-unit, unit-board-unit, style-unit.

### Phase 3 — Every stored pid is checked through the one owner check  · status: todo
**Depends on:** sdlc-phases Phase 17 on main (`scripts/lib/process_start.py` `check_owner`: ALIVE, REPLACED, GONE, UNKNOWN; done at `b8afa569`)

21 files outside Phase 17's Files list keep a stored-pid probe (`os.kill(pid, 0)`, `kill -0`): accounts (accounts, outage_alerts), agents/heartbeat_watch.sh, astra (astra_roles, design_roles), berth_fix/launch.sh, direct (progress_history, review_pool, review.sh, workers), hana_shot, lib/atomic_file, lint/invoke.sh, message (notifier.sh, roster), production (production_tree, promote_showrunner, showrunners, smoke_launch.sh, unit_lookup), statusline.sh. Goal: each stored pid is checked with `check_owner`; only GONE or REPLACED may reclaim; a probe of a child this process started stays as it is. `check_owner` needs a recorded start, so each writer that stores only a pid first records the start beside it: `review_pool.py` `busy_pid` (`:64`, `:174`), the `workers.py` allocation records (`allocation_owner_pid`, `:42`, probe `:576`), and the `atomic_file.py` temp names (pid and a random part). `lib/atomic_file.py` `_remove_dead_temporary_files` probes with `os.kill(pid, 0)` only: the temp name records the writer's pid and start, and the cleanup removes a temp file only on GONE or REPLACED (unit-board-unit agrees). An old record with no start keeps the pid-only rule, as `assign.py` does since Phase 17: a missing pid reclaims, and a live pid keeps the record. Open sweep rows: `astra_roles.py:276`, `implement.sh:312`, `review_pool.py:144`. `memory_admit.py:1451` already compares pid and start; its fault is a child in its own process group that keeps running after its shell ends (sweep `memory_admit.py:811`), so `check_owner` does not fix it. It gets its own rule: the reservation records the child's group and stays while that group has a live process, read through `process_start`; owner resources-unit. A check refuses a new `os.kill(<pid>, 0)` or shell `kill -0` outside `process_start.py`, except on a child this process started (`Popen(...).pid`, or `$!` in shell). Owners agree per folder; phases-unit owns the helper.

### Phase 4 — A claim that outlives its process holds its owner, and a rerun clears a dead one  · status: todo
**Depends on:** Phase 1; Phase 3

No shared claim helper exists. The callers hold four kinds of mark, and each kind needs its own recovery rule:
- **A lock while one process runs.** `board.sh` and `sync_codex_catalog.sh` lock dirs (to `flock`; `run_sync.sh` already uses `prioritize/runner_lock.py`, a6246f7d), `settle.py` hold registration (sweep `:791`: a plain `down` gives no expiry; obsolete: code deleted). A dead owner (GONE or REPLACED) may be reclaimed.
- **Work given to a named worker.** `feature_log/inventory.py:566` records the worker, and the CLI then exits. The owner is the worker, not the CLI, so no pid is recorded, and `release --worker` (`:581`) stays its clear.
- **An outside operation that may have finished.** `design_roles.py:752` reserves a thread launch, and `:756` keeps the claim after an uncertain launch, because the remote thread can exist before its id is saved. A dead launcher does not allow a replace; only a recovery that proves the remote state (`design_roles.py:768` `recover`) clears it.
- **A notice already sent.** The `five_hour.py:230` marker records a warning episode, not a running owner; it goes to Phase 6.

Goal: one new `scripts/lib/claim.py` holds the take and release steps for the first and third kinds. `take(path, purpose)` holds a sibling `flock` lock, which it never replaces, while it reads the record and writes a new one (owner pid and process start from `process_start`, and a random token) with the one file writer, so only one of two racing takers wins. A record whose owner is GONE or REPLACED is reclaimed for the first kind; for the third kind the caller's recovery runs first. `take` returns the token; `release(path, token)` and a reclaim change the record only when its token matches, so a late release cannot remove a newer claim. An old record with a pid and no start keeps the pid-only rule (Phase 3). A malformed record, or one with no owner, reads as UNKNOWN and stays; nobody removes a claim by hand. Each rerun checks the owner again and reclaims only when it is proven GONE or REPLACED (the `process_start` rule). A record still UNKNOWN after a set limit is reported once, with its path and owner pid; no step waits for a person (sdlc showrunner, 2026-10-30). A CLI `claim.py list <folder>` prints each claim with its owner state. Tests: two takers at once, and one wins; a release with an old token leaves the newer claim; an UNKNOWN record past the limit gives one report and stays. A check refuses a new `O_EXCL` claim or `mkdir` lock outside `claim.py`.

### Phase 5 — A file made once is published whole, and a rerun with the same content finishes  · status: todo
**Depends on:** Phase 1

A file made with exclusive create and then filled leaves a part file after a stop, and a rerun that uses the same name refuses it (`astra_work.py:167`, `tmp_sweep.py:1140`, `accounts.py:883`). Goal: `publish_once(path, text)` in `scripts/lib/atomic_file.py` writes a synced temp file and links it to the name (`os.link` fails if the name exists), so the name only ever holds a whole file; it shares `write_text_atomic`'s temp-file step through one private function, so there is still one writer, and it takes the same `mode` keyword (the account seed `accounts.py:883` and the blind key `blind.py:111` pass `mode=0o600`). When the name exists, the same content is "done" and other content is a refusal that names the path. It is only for a whole file that does not change after it is made. A rerun that adopts its earlier output must make the same bytes: `astra_work.py:164` makes `assigned_at_utc` new on each run, so on a rerun it reads that time from the existing brief for the same path and round and uses it again. `astra_review.py:184` and `issue_score/blind.py:111` make a fresh name on each run, so a part file does not block a rerun; they move to `publish_once` so that no reader sees part of a file. Streams stay as they are: `score_issues.py:195` and `:250` open fresh `.jsonl` names and write one line per result as it comes, so a stop keeps the results so far. Every whole-file caller above moves onto `publish_once`; the check from Phase 1 also refuses `open(..., "x")` and `O_EXCL` outside `atomic_file.py` on a file that is not written in a loop (a stream is written in a loop). unit-board-unit agrees the `atomic_file.py` change.

### Phase 6 — A notice is marked sent only after it is sent  · status: todo
**Depends on:** Phase 4

`send.py --key --repeat-minutes` is the one place for "send once".
Since 969f229b (origin/main `256a7214`), failed, refused, or held keyed sends release their claims (`send.py:2245-2248`).
Queued or kept sends retain their claims until delivery.
This phase preserves that rule.
Open: `claim()` (`:967`) records the key before delivery without an owner.
A sender stopped before delivery therefore holds the window without sending anything.
`--key` alone does not prevent a second send.
Only `--repeat-minutes` sets a window (`:980`); non-emergency sends without it have none (`:2161`).
Callers also retain local "notified" marks.
The sweep found them in `five_hour.py:92`, `codex_winddown.py:233`, `main_sync.py:122`, `send.py:1389`, and `stall_watch.py:679`.
Some were fixed later; Phase 4 also added the `five_hour.py:230` mark.
The `settle.py:1568` code was deleted.
Dailies and their `dailies_input.py:1095` mark were retired on 2026-11-11.
Before removing a caller's mark, define its stable key, episode start, repeat rule, and reset rule in the Work Order.
The reset rule names `--repeat-minutes`, `ack`, and `reopen` as needed.
A pending claim retains its sender through `claim.py` until delivery.
A receipt records delivery only after it occurs.
A rerun sends again when the pending sender is GONE or REPLACED.
A stop after transport delivery but before receipt storage also causes another send.
A repeated notice is preferable to a lost notice.
The Work Order lists each removed mark; no copy check can distinguish these marks from other state.
`messaging-unit` owns `send.py`; agree the change first.

### Phase 7 — The unit lifecycle tools share one doc commit  · status: todo
**Depends on:** Phase 1

Replanned (devtools-unit, 2026-10-30, after the user's go): the transfer journal and the long rename steps are deleted, so the shared step runner is dropped. What stays is the doc commit, with three adoption rules (status clean, HEAD subject, subject in log): `add_unit.commit_paths` (`add_unit.py:789`, used by `retire_unit.py:702`, `resume_unit.py:231` and `promote_showrunner.py:268`), `production_lifecycle.py:222-231`, and any `rename.py` or `rename_unit.py` commit site the deletion keeps. `promote_showrunner.py:116` only checks that a doc is committed. Goal: one doc-commit function (adopt when the branch already holds the wanted content of the paths, else commit only those paths; `allow_empty` kept; it pushes nothing) used by every site that stays. At the Work Order, list the commit sites on main; if only one remains, drop this phase and tell the sdlc showrunner. The Work Order names its copy check. Owner of the shared callers: unit-board-unit; agree the design with it before the Work Order.

### Phase 8 — A record and its event are written in one order a rerun can finish  · status: todo
**Depends on:** Phase 1 (its dependency puts `b8afa569` on main: `progress_history.publish_wait` and sdlc-phases Phase 17's `findings.py` `landed` repair)

`publish_wait` (`b8afa569`) already owns each wait: under the run lock (`_wait_run_lock`) it publishes the marker before the event and checks the marker again before the append, and `record_turn_wait` goes through it. So the turn-wait row (`:5696`, sweep `:5634`) closes with Phase 1's dependency, and this phase keeps `publish_wait` as it is. Open row: `progress_history.py:1474` (state saved before `phase_started`; still so at `b8afa569` `:1485-1497`). `findings.py` `landed` repairs the same pair in its own code (Phase 17). Goal: one recorder rule in `progress_history.py` for a state change and its event when no marker exists: under the same run lock, the event is written first with an id and holds every field the state change needs; the state names the last event id it applied; and each command applies an event that the state lacks, once, before its own work. `findings.py` `landed` moves onto it, so there is no second copy. A check refuses a function in `progress_history.py` or `findings.py` that calls `_write_state` before `_append_event` outside the recorder rule. Out of this phase: outside cleanup (the cleanup retry route above) and stopped timers (`settle.py:846`, obsolete: code deleted). Owners: roles-unit, phases-unit.

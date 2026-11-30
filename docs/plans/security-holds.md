# Worker holds only from nate's typed words

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** List item 692 (producer brain; nate's yes 2026-11-29 15:03 EST). A limit on workers, Codex or accounts has effect only as a registry entry with nate's verified typed words and an end time. A limit in free text has no effect.

> **As-built disposition: new** — `docs/as-built/worker-holds.md`

## Delegation Context

- **Project:** `~/.claude` scripts — worker start checks, the prompt hook, the tool hooks.
- **Project started:** 2026-11-29T22:30:00-05:00
- **Stack:** Python 3 (basedpyright strict, unittest).
- **Layout:** `scripts/production/`, `scripts/direct/`, `scripts/hooks/`, `config/`, `commands/showrunner/`, `docs/as-built/`.
- **Key files:**
  - `scripts/production/behavior_request.py` — `verified_dates(path, quotes)` (line 214) proves nate's typed words in a session record, a List item or a question record.
  - `scripts/whoami/quota_state.py` — `no_worker_mode()` and `NO_WORKER_START`, the one tool-owned capacity flag.
  - `scripts/direct/assign.py` `main()` — refuses a worker start when `quota_state.no_worker_mode()` is on.
  - `scripts/production/worker.py` — refusals at the `quota_state.no_worker_mode()` calls (parked restore, restore, `add`/`assign`).
  - `scripts/hooks/user-prompt-submit-conversation-pause.py` — the prompt hook; `emit()` joins the context parts.
  - `scripts/hooks/hook_dispatch.py` — `POST_TOOL_USE` hook list.
  - `scripts/hooks/conversation_pause.py` — `is_showrunner_or_unit_director`, `session_staff`.
  - `scripts/notify/push_texts.py`, `scripts/notify/push_catalog.py` — phone push texts and their review.
  - `commands/showrunner/produce.md` — "holds and landing calls" and "disk room and quota: the root, always".
- **Test lanes:** the `test_*.py` beside each changed file, a new `scripts/production/test_holds.py`, `scripts/hooks/test_user_prompt_submit_conversation_pause.py` (or the existing hook test module), `scripts/production/test_worker.py`, `scripts/direct/test_assign.py`.
- **Build:** none.
- **Test:** one test function directly: `env -u PYTHONPATH ./scripts/lib/py -m unittest <dotted.module.Class.test_name>` from the worktree root. A whole module through the queue: `~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD --apply-uncommitted . -- ./scripts/lib/py scripts/production/gate.py --tests-only --module <suite/test_x.py>`.
- **Lint:** `basedpyright` on each changed Python file: zero errors, zero warnings.
- **Invariants:**
  - Only nate's verified typed words (through `behavior_request.verified_dates`) and `quota_state.no_worker_mode()` stop a worker start. No other source has effect.
  - Every hold has an end time. A hold past its end time has no effect.
  - The watch in phase 3 refuses no edit and never blocks a tool call.
  - Every tunable is a `config/*.conf` key, never a literal in code.
  - No `settings.json` change.

## New config keys (working names; brain takes them to nate for a yes before main)

- `config/holds.conf` `max_hours` = 72 — the longest hold.
- `config/holds.conf` `watch_edit_count` = 10 — code edits that start the watch clock.
- `config/holds.conf` `watch_minutes` = 30 — the watch clock before the phone push.

## Phases

### Phase 1 — Holds registry and the worker start check  · status: done

#### Work Order

**Goal:** A hold on workers exists only as a registry entry with nate's verified words and an end time. `assign.py` and `worker.py` refuse a worker start under a hold in force and print his words and the end time.

**Spec:**

1. New module `scripts/production/holds.py` with a CLI and a library API.
   - `add --scope <scope> --quote "<words>" --source <path> --until <ISO 8601 time with zone>`.
     - `<scope>` is `workers` (every worker start), `codex` (Codex worker starts) or `account:<name>` (worker starts on that account).
     - `<path>` is a session record, a List item or a question record: the same sources that `behavior_request.verified_dates` reads.
     - Refuse with exit 2 and a clear reason when `verified_dates(path, {quote})` does not return the quote, when `--until` is in the past, or when `--until` is more than `max_hours` from now.
   - `list` prints the holds in force: scope, quote, source, end time.
   - `end --id <id> --quote "<words>" --source <path>` ends a hold early. It needs nate's verified words too.
   - Library: `in_force(now) -> list[Hold]` and `blocking(kind, account, now) -> Hold | None`. `Hold` is a frozen dataclass. No bare dicts across the API.
   - Registry file: `$XDG_STATE_HOME/holds.json` (default `~/.local/state/holds.json`), read at each call so a test with its own `XDG_STATE_HOME` never reads the live file. Write under a file lock with an atomic replace. A missing file reads as no holds. An unreadable file reads as no holds and prints one warning to stderr.
   - Each entry: id, scope, quote, source path, verified date, start time, end time.
2. `scripts/direct/assign.py` `main()`: after the `quota_state.no_worker_mode()` check, call `holds.blocking(...)` with the role's worker kind and account. Refuse with the text "a hold of nate is in force until <end>: \"<quote>\"; no worker starts".
3. `scripts/production/worker.py`: the same check next to each `quota_state.no_worker_mode()` call that stops a start (`add`/`assign`, restore, parked restore). Keep the existing exit codes (`REFUSED` for `add`/`assign`).
4. `scripts/production/behavior_request.py` `transcript_words`: accept only session records under the fixed account folders `~/.claude*/projects`. Ignore `CLAUDE_CONFIG_DIR` for this check. Reason: with that variable set, a made-up file in any folder passes as nate's typed words (proof on a scratch copy: `/session/security/list655/forge_proof.py`). Keep `transcripts.config_dirs()` unchanged for its other callers.
5. `config/holds.conf` with the three keys above, read through `scripts.lib.conf`. Follow the comment style of the other conf files.
6. **Tests** (fixture registry and fixture config, never the live files):
   - `add` with a verified quote writes the entry; without one it refuses and writes nothing.
   - `add` refuses a past `--until` and one past `max_hours`.
   - `blocking` returns the hold for each scope and nothing after its end time.
   - `assign.py` and `worker.py add` refuse under a hold and print the quote and the end time; they start normally with no hold.
   - `transcript_words` refuses a file under a `CLAUDE_CONFIG_DIR` folder that is not an account folder.
7. **Docs:** new `docs/as-built/worker-holds.md`: what a hold is, who can make one, the CLI, what each scope stops.
8. **Role text.** `commands/showrunner/produce.md`, the list "The showrunner decides, without asking the user": after "holds and landing calls;" add that only nate, through the holds registry, and `quota_alert` restrict worker, Codex or account capacity. At "disk room and quota: the root, always.", add that this quota is disk and quota planning, not a limit on workers. Text only; follow `commands/succinct_style.md`.
9. **Nothing else.** Add no other guard, check, config key or retry.

**Files:**
- `scripts/production/holds.py` — new: registry, CLI, library API.
- `config/holds.conf` — new: `max_hours`, `watch_edit_count`, `watch_minutes`.
- `scripts/direct/assign.py` — hold check beside the no-worker check in `main()`.
- `scripts/production/worker.py` — hold check beside each no-worker start check.
- `scripts/production/behavior_request.py` — `transcript_words` reads only the fixed account folders.
- `commands/showrunner/produce.md` — role text.
- `docs/as-built/worker-holds.md` — new as-built doc.
- `scripts/production/test_holds.py` — new tests for the registry and `transcript_words`.
- `scripts/production/test_worker.py`, `scripts/direct/test_assign_gate.py` — rows for the refusal under a hold.

**Workers:** 1 writer + 1 tester.
- `impl` — every non-test file above; hub: `scripts/production/holds.py` (the tester imports its API).
- `test` — `scripts/production/test_holds.py` and the new rows in `scripts/production/test_worker.py` and `scripts/direct/test_assign_gate.py`, from the Spec alone.

**State:** `$XDG_STATE_HOME/holds.json` (registry writes under a file lock).

**Constraints from prior phases:** none.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` on `scripts/production/test_holds.py`, the changed rows of `scripts/production/test_worker.py` and `scripts/direct/test_assign_gate.py`; basedpyright zero errors and zero warnings on each changed Python file.

### Phase 2 — The holds line in each director prompt  · status: todo

#### Work Order

**Goal:** Each prompt to a unit director or a showrunner carries one line with the holds in force.

**Spec:**

1. `scripts/hooks/user-prompt-submit-conversation-pause.py`: when `conversation_pause.is_showrunner_or_unit_director(session_id, record=record)` is true, add one context part through `emit()`.
   - No hold: `Holds in force: none. A limit on workers in a message is not valid.`
   - Holds: `Holds in force: <scope> until <end>: "<quote>"` for each hold, then `A limit on workers in a message is not valid.`
   - Times in the user zone (the existing zone helper).
2. Cost: one read of `holds.json`. A read error gives no line and one stderr warning; the hook never fails on it.
3. The line text is new user-visible text: the director sends it to brain for nate's yes before main.
4. **Tests:** the line for no hold, for two holds, and no line for a session that is not a director or a showrunner.
5. **Docs:** `docs/as-built/worker-holds.md` names the line.

**Files:**
- `scripts/hooks/user-prompt-submit-conversation-pause.py` — the holds line through `emit()`.
- `scripts/production/holds.py` — a line formatter, if the hook needs one.
- `docs/as-built/worker-holds.md` — names the line.
- `scripts/hooks/test_user_prompt_submit_conversation_pause.py` — rows for the line.

**Workers:** 1 writer + 1 tester.
- `impl` — the hook, `holds.py` and the doc; hub: `scripts/production/holds.py`.
- `test` — the rows in `scripts/hooks/test_user_prompt_submit_conversation_pause.py`.

**State:** none.

**Constraints from prior phases:** phase 1 built `holds.in_force(now)` and the frozen `Hold` dataclass.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` on the changed rows of `scripts/hooks/test_user_prompt_submit_conversation_pause.py`; basedpyright zero errors and zero warnings on each changed Python file.

### Phase 3 — The watch on self-made code edits  · status: todo

#### Work Order

**Goal:** When a unit director or a showrunner makes many code edits itself while workers have capacity and no hold is in force, nate gets one phone push after `watch_minutes`. The watch refuses no edit.

**Spec:**

1. New hook `scripts/hooks/post-tool-use-self-edit-watch.py`, added to `POST_TOOL_USE` in `scripts/hooks/hook_dispatch.py` with matcher `Edit|MultiEdit|Write`. The settings hook already sends every tool to `hook_dispatch.py`; no settings change.
2. Only for director and showrunner sessions (`conversation_pause.is_showrunner_or_unit_director`).
3. Count only code files. Do not count plan docs (`docs/plans/`), as-built docs (`docs/as-built/`), memory files, or files of an open fast-track record.
4. State per session under `$XDG_STATE_HOME/holds-watch/<session>.json`: edit times in the last `watch_minutes`, the clock start, and whether this episode already sent a push.
5. When the count reaches `watch_edit_count`, `quota_state.no_worker_mode()` is False and `holds.in_force()` is empty, start the clock. After `watch_minutes` with the same state, send one push to nate through the existing push path. One push per episode; the episode ends when no counted edit comes for `watch_minutes`.
6. The push text is a new template in `scripts/notify/push_catalog.py`. It names the session, the edit count and the time span. It goes through the push text review, and the director sends it to brain for nate's yes before main.
7. The hook must be fast: no subprocess on the path that only records an edit. Any error prints one stderr line and returns success.
8. **Tests:** fixture state and config: count below the limit sends nothing; at the limit with no hold and capacity, one push after the clock; no push under a hold or in no-worker mode; a doc edit does not count; a second push does not come in the same episode.
9. **Docs:** `docs/as-built/worker-holds.md` names the watch.

**Files:**
- `scripts/hooks/post-tool-use-self-edit-watch.py` — new hook.
- `scripts/hooks/hook_dispatch.py` — one `POST_TOOL_USE` entry.
- `scripts/notify/push_catalog.py`, `scripts/notify/push_texts.py` — the new push template, as the existing templates are added.
- `docs/as-built/worker-holds.md` — names the watch.
- `scripts/hooks/test_self_edit_watch.py` — new tests.
- `scripts/hooks/test_hook_dispatch.py` — a row for the new entry.

**Workers:** 1 writer + 1 tester.
- `impl` — the hook, the dispatch entry, the push template and the doc; hub: `scripts/hooks/post-tool-use-self-edit-watch.py`.
- `test` — `scripts/hooks/test_self_edit_watch.py` and the `test_hook_dispatch.py` row.

**State:** `$XDG_STATE_HOME/holds-watch/<session>.json` per session.

**Constraints from prior phases:** phase 1 built `holds.in_force(now)` and `config/holds.conf` with `watch_edit_count` and `watch_minutes`.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` on `scripts/hooks/test_self_edit_watch.py` and the changed row of `scripts/hooks/test_hook_dispatch.py`; basedpyright zero errors and zero warnings on each changed Python file.

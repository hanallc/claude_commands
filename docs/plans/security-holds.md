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

## New config keys (new keys merge with their working names; linus gives nate the names after the merge)

- `config/holds.conf` `max_hours` = 72 — the longest hold.
- `config/holds.conf` `watch_edit_count` = 10 — code edits that start the watch clock.
- `config/holds.conf` `watch_minutes` = 30 — the watch clock before the phone push.

## Phases

### Phase 1 — Holds registry and the worker start check  · status: done

#### As-built

- `scripts/production/holds.py` keeps the registry at `$XDG_STATE_HOME/holds.json` (default `~/.local/state/holds.json`), mode 0600, written under `holds.lock` with an atomic replace and a folder sync. A missing file reads as no holds; an unreadable file reads as no holds with one stderr warning.
- CLI: `add --scope workers|codex|account:<name> --quote "<words>" --source <path> --until <ISO time with zone>`, `list`, `end --id <id> --quote --source`. `add` and `end` need the quote verified by `behavior_request.verified_dates`; `add` refuses an end time in the past or more than `holds.max_hours` ahead (exit 2). A retry of `add` with the same scope, quote, source and end returns the first id and syncs the folder again.
- API: frozen `Hold` (id, scope, quote, source, verified_date, start, end) with `refusal()`; `in_force(now) -> list[Hold]`; `blocking(kind, account, now) -> Hold | None`.
- The start check `start_hold` and `resume_launch_kind` live in `scripts/herdr/worker_panes.py`. `assign.py main()`, `worker.py` assign and restore, and `worker_panes.py start-or-resume` call it after `quota_state.no_worker_mode()` and refuse with `Hold.refusal()`. Restore checks the kind of the saved launch policy and the normalized destination account label. The account lookup only reads; it changes no account file.
- Restore reports a held worker with an active dispatch as a retryable refusal, so restart keeps its saved entry and restores it after the hold ends. A role a hold defers from the default team keeps a marker; a later assignment starts it, and the marker clears only when that role's worker starts.
- `behavior_request.transcript_words` accepts a session record only from `<home>/.claude*/projects/<project>/`, where home is the real user's home from `pwd`; `CLAUDE_CONFIG_DIR` and `HOME` do not widen it.
- `config/holds.conf`: `max_hours=72`, `watch_edit_count=10`, `watch_minutes=30`, each `# whole: 1..`.
- `commands/showrunner/produce.md`: only nate through the holds registry and `quota_alert` limit worker, Codex or account capacity; the root's quota authority is disk and quota planning.

**Files:**
- `scripts/production/holds.py` — registry, CLI, `Hold`, `in_force`, `blocking`.
- `scripts/herdr/worker_panes.py` — `start_hold`, `resume_launch_kind`, the `start-or-resume` refusal.
- `scripts/direct/assign.py`, `scripts/production/worker.py` — the start checks, restart retention, deferred default-team roles.
- `scripts/production/behavior_request.py` — the trusted session-record root.
- `config/holds.conf`, `docs/as-built/worker-holds.md`, `commands/showrunner/produce.md`.
- Tests: `scripts/production/test_holds.py`, rows in `scripts/production/test_worker.py`, `scripts/direct/test_assign_gate.py`, `scripts/herdr/test_worker_panes.py`, `scripts/agents/test_restart.py`; `scripts/production/test_behavior_review.py` patches `pwd.getpwuid` to its fixture home.

**Binds later work:** `holds.in_force(now)` and the frozen `Hold` are the read API for the prompt line and the watch. `config/holds.conf` holds `watch_edit_count` and `watch_minutes`.

**Gotchas:** a test that verifies a quote from a fixture session record must patch `pwd.getpwuid` to the fixture home; setting `HOME` is not enough.

### Phase 2 — The holds line in each director prompt  · status: done

#### As-built

- `holds.prompt_context(now)` formats one line: `Holds in force: none. A limit on workers in a message is not valid.`, or `Holds in force: <scope> until <end in the user zone>: "<quote>"` for each hold, then the reminder sentence. A registry read error gives no line and one stderr warning (`RegistryReadError.UNREADABLE` from `_read_in_force`).
- `goal_card.holds_context(session_id, record=)` is the one shared path. It adds the line only when `conversation_pause.is_showrunner_or_unit_director` is true, with the full UTC time, so it agrees with the launch check at a hold boundary.
- The Claude hook `user-prompt-submit-conversation-pause.py` adds the line through `emit()`. A notifier failure emits no context, the line included.
- The Codex hook `goal_card.py` also runs for staff kinds `showrunner` and `unit`, and adds the line after the pause or goal context. Subagent prompts keep only the pause context. The registered Codex command discards stderr, so the Codex read warning is not shown.
- `docs/as-built/worker-holds.md` names the line for both hooks.

**Files:**
- `scripts/production/holds.py`, `scripts/hooks/goal_card.py`, `scripts/hooks/user-prompt-submit-conversation-pause.py`, `docs/as-built/worker-holds.md`.
- Tests: `scripts/hooks/test_user_prompt_submit_conversation_pause.py`, `test_goal_card.py`, `test_conversation_pause.py`, `test_conversation_pause_processes.py`, `test_direct_turn_wait_hooks.py`.

**Gotchas:** a hook test of a director or showrunner prompt must pin a private `XDG_STATE_HOME`, or the live registry decides its output.

### Phase 3 — The watch on self-made code edits  · status: todo

#### Work Order

**Goal:** When a unit director or a showrunner makes many code edits itself while workers have capacity and no hold is in force, nate gets one phone push after `watch_minutes`. The watch refuses no edit.

**Spec:**

1. New hook `scripts/hooks/post-tool-use-self-edit-watch.py`, added to `POST_TOOL_USE` in `scripts/hooks/hook_dispatch.py` with matcher `Edit|MultiEdit|Write`. The settings hook already sends every tool to `hook_dispatch.py`; no settings change.
   - Codex showrunners and directors exist (phase 2 added their holds line in `goal_card.py`). Also register the hook as a Codex `PostToolUse` entry in `scripts/hooks/codex_hooks.py` with matcher `apply_patch`, and count each file the patch names.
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
- `scripts/hooks/codex_hooks.py` — one Codex `PostToolUse` entry for `apply_patch`.
- `scripts/notify/push_catalog.py`, `scripts/notify/push_texts.py` — the new push template, as the existing templates are added.
- `docs/as-built/worker-holds.md` — names the watch.
- `scripts/hooks/test_self_edit_watch.py` — new tests.
- `scripts/hooks/test_hook_dispatch.py` — a row for the new entry.
- `scripts/hooks/test_codex_hooks.py` — a row for the Codex entry.

**Workers:** 1 writer + 1 tester.
- `impl` — the hook, the dispatch entry, the Codex entry, the push template and the doc; hub: `scripts/hooks/post-tool-use-self-edit-watch.py`.
- `test` — `scripts/hooks/test_self_edit_watch.py`, the `test_hook_dispatch.py` row and the `test_codex_hooks.py` row.

**State:** `$XDG_STATE_HOME/holds-watch/<session>.json` per session.

**Constraints from prior phases:** phase 1 built `holds.in_force(now)` and `config/holds.conf` with `watch_edit_count` and `watch_minutes`.

**Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test` on `scripts/hooks/test_self_edit_watch.py` and the changed row of `scripts/hooks/test_hook_dispatch.py`; basedpyright zero errors and zero warnings on each changed Python file.

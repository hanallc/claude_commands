# Worker holds only from nate's typed words

> **Status: BUILT** — List item 692. A worker limit requires a registry entry with Nate's verified words and an end time.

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
  - `scripts/production/producer_map.py` finds the producer. `scripts/message/send.py` sends the message.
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
- `config/holds.conf` `watch_edit_count` — code edits that start the watch clock.
- `config/holds.conf` `watch_minutes` — the watch clock before the producer message.

## Phases

### Phase 1 — Holds registry and the worker start check  · status: done

#### As-built

- `scripts/production/holds.py` keeps the registry at `$XDG_STATE_HOME/holds.json` (default `~/.local/state/holds.json`), mode 0600, written under `holds.lock` with an atomic replace and a folder sync. A missing file reads as no holds; an unreadable file reads as no holds with one stderr warning.
- CLI: `add --scope workers|codex|account:<name> --quote "<words>" --source <path> --until <ISO time with zone>`, `list`, `end --id <id> --quote --source`. `add` and `end` need the quote verified by `behavior_request.verified_dates`; `add` refuses an end time in the past or more than `holds.max_hours` ahead (exit 2). A retry of `add` with the same scope, quote, source and end returns the first id and syncs the folder again.
- API: frozen `Hold` (id, scope, quote, source, verified_date, start, end) with `refusal()`; `in_force(now) -> list[Hold]`; `blocking(kind, account, now) -> Hold | None`.
- The start check `start_hold` and `resume_launch_kind` live in `scripts/herdr/worker_panes.py`. `assign.py main()`, `worker.py` assign and restore, and `worker_panes.py start-or-resume` call it after `quota_state.no_worker_mode()` and refuse with `Hold.refusal()`. Restore checks the kind of the saved launch policy and the normalized destination account label. The account lookup only reads; it changes no account file.
- Restore reports a held worker with an active dispatch as a retryable refusal, so restart keeps its saved entry and restores it after the hold ends. A role a hold defers from the default team keeps a marker; a later assignment starts it, and the marker clears only when that role's worker starts.
- `behavior_request.transcript_words` accepts a session record only from `<home>/.claude*/projects/<project>/`, where home is the real user's home from `pwd`; `CLAUDE_CONFIG_DIR` and `HOME` do not widen it.
- `commands/showrunner/produce.md`: only nate through the holds registry and `quota_alert` limit worker, Codex or account capacity; the root's quota authority is disk and quota planning.

**Files:**
- `scripts/production/holds.py` writes the registry and handles CLI commands.
- `scripts/production/hold_registry.py` defines `Hold`, `read_in_force`, `in_force`, and `blocking`.
- `scripts/herdr/worker_panes.py` — `start_hold`, `resume_launch_kind`, the `start-or-resume` refusal.
- `scripts/direct/assign.py`, `scripts/production/worker.py` — the start checks, restart retention, deferred default-team roles.
- `scripts/production/behavior_request.py` — the trusted session-record root.
- `config/holds.conf`, `docs/as-built/worker-holds.md`, `commands/showrunner/produce.md`.
- Tests: `scripts/production/test_holds.py`, rows in `scripts/production/test_worker.py`, `scripts/direct/test_assign_gate.py`, `scripts/herdr/test_worker_panes.py`, `scripts/agents/test_restart.py`; `scripts/production/test_behavior_review.py` patches `pwd.getpwuid` to its fixture home.

The prompt hooks and the watch use `hold_registry.read_in_force(now)` to read active holds.
An unreadable registry gives one warning on stderr and a `RegistryReadError` result.
For worker starts, `hold_registry.in_force(now)` converts this result to an empty list.

**Gotchas:** a test that verifies a quote from a fixture session record must patch `pwd.getpwuid` to the fixture home; setting `HOME` is not enough.

### Phase 2 — The holds line in each director prompt  · status: done

#### As-built

- `holds.prompt_context(now)` formats one line: `Holds in force: none. A limit on workers in a message is not valid.`, or `Holds in force: <scope> until <end in the user zone>: "<quote>"` for each hold, then the reminder sentence. A registry read error gives no line and one stderr warning (`RegistryReadError` from `read_in_force`).
- `goal_card.holds_context(session_id, record=)` is the one shared path. It adds the line only when `conversation_pause.is_showrunner_or_unit_director` is true, with the full UTC time, so it agrees with the launch check at a hold boundary.
- The Claude hook `user-prompt-submit-conversation-pause.py` adds the line through `emit()`. A notifier failure emits no context, the line included.
- The Codex hook `goal_card.py` also runs for staff kinds `showrunner` and `unit`, and adds the line after the pause or goal context. Subagent prompts keep only the pause context. The registered Codex command discards stderr, so the Codex read warning is not shown.
- `docs/as-built/worker-holds.md` names the line for both hooks.

**Files:**
- `scripts/production/holds.py`, `scripts/hooks/goal_card.py`, `scripts/hooks/user-prompt-submit-conversation-pause.py`, `docs/as-built/worker-holds.md`.
- Tests: `scripts/hooks/test_user_prompt_submit_conversation_pause.py`, `test_goal_card.py`, `test_conversation_pause.py`, `test_conversation_pause_processes.py`, `test_direct_turn_wait_hooks.py`.

**Gotchas:** a hook test of a director or showrunner prompt must pin a private `XDG_STATE_HOME`, or the live registry decides its output.

### Phase 3 — Watch code edits by directors and showrunners  · status: done

The Claude dispatcher runs `post-tool-use-self-edit-watch.py` after `Edit`, `MultiEdit`, and `Write`.
Codex runs it after `apply_patch`. Each distinct code file counts once per patch.
The watch counts `.cjs` files and scripts without extensions that start with `#!`.
It skips plans, as-built documents, memory files, and files in pending fast-track records.

The watch saves edit times, the clock start, and `message_sent` in `$XDG_STATE_HOME/holds-watch/<session>.json`.
One `watch.lock` file protects all session state in the folder.
At the start of each episode, the watch deletes state files whose last write was more than `watch_minutes` minutes ago.
The watch releases the lock before it sends a message.
The watch checks staff only after `watch_edit_count` edits in `watch_minutes` minutes.
Only unit directors and showrunners can start the clock.
Workers must have capacity and no hold can apply.
An unreadable registry clears the clock for an unsent message.
The first eligible edit after `watch_minutes` minutes sends one message per episode.
An episode ends after `watch_minutes` minutes without a counted edit.

The watch checks the session role in the local staff record.
Before delivery, it reads the authoritative staff record and finds the producer with `producer_map.producer_for`.
It sends the message to the producer's fixed staff ID through `send.py`.
The watch saves the edits and clock before delivery.
It sets `message_sent` only after acceptance and keeps edits that occurred during delivery.
The message reads as follows.

> <name> made <count> code edits in the last <minutes> minutes and did not give that work to a worker. Tell it to use its workers.

A failed staff lookup, a missing producer, or a failed send produces one line on stderr.
The next eligible edit retries with the same key if the clock still applies.
Each edit checks capacity and holds until acceptance.
If those checks fail, the next eligible edit starts a new clock.
The watch never blocks a tool call.

The tests are in `scripts/hooks/test_self_edit_watch.py`, `test_hook_dispatch.py`, and `test_codex_hooks.py`.

# Item 2399 — choose any account for any role line on the Accounts page

nate, 08:49 PST Dec 8 (List 2399): "the current worker role should have the ability for me to choose a different account and it can be a claude account just like any other move - we don't need a new interface. and, of course, a claude role can be moved to claude AND codex accounts. no new dialog for this purpose - no switch off and on".

## Settled

- Each role line on the Accounts page (units, showrunners, producers, workers) has the same next choice. Its targets are the Claude and the Codex accounts.
- No new dialog and no switch. The move uses the normal path: `next_moves.py`, `moves.py`, `console-group-move`.
- Only nate sets a cross-family move. No code makes or selects one. pugsley removes the automatic Codex-to-Claude workers move in `scripts/whoami` in parallel.
- A next choice that nate sets runs by the same rule on every line, the workers line and a cross-family target included: at its percent, at once, with no wait. After it runs, the line's next cell shows what each other line shows after its move. No new state and no new word (brain, 08:52 PST Dec 8).
- A move of the workers to a Claude account by nate also sets the family of the worker work. Nothing moves it back automatically (brain, 08:51 PST Dec 8).
- A chosen next move on the workers line replaces `auto` for that move. Automatic rotation between Codex accounts stays.
- An account move never waits.

### Phase 1 — Any account for the workers line  · status: done

familyplan 08:54 PST Dec 8: build Part A (the workers line) now; Part B (Claude roles to Codex accounts) waits on nate's word.

#### As-built

- The workers line uses the existing next dialog of the Accounts page. Its targets are the numbered Claude and Codex accounts with a readable login note. A saved choice is a `next_moves.WorkersMove`; saved entries in the current form still read.
- The workers control sits on the row of the account that holds the workers now, Claude or Codex. With no row for the active Claude account, it stays on the Codex row. The previous Codex account is a target.
- On a Codex account with an empty queue, the workers next cell and its removal option read `auto` (nate, 10:37 PST Dec 8). On a Claude account, they read `none` and `No next move`, like other Claude lines. A saved choice replaces `auto`. Spare Codex rows show `auto` while the workers use Codex and their queue is empty.
- Move now on the workers line calls `quota_alert.move_workers_now(target, initiator=MoveInitiator.CONSOLE)` (pugsley 6e) for both families. Other lines keep their move path, and every line refuses Move now while a move is active.
- pugsley 6e owns the scheduled run: a set choice runs at its percent, sets the worker family, and stays until nate moves the workers.

**Files:**

- `scripts/review_links/accounts_page.py`, `scripts/accounts/accounts.py`, `scripts/accounts/next_moves.py` — the code.
- `scripts/accounts/test_next_moves.py`, `scripts/accounts/test_moves.py`, `scripts/review_links/test_accounts_page.py` — tests.

**Binds later work:** two minors on the old saved form `to: "claude"`, which nothing writes and the live state does not hold: the dialog can open with no radio checked when the default resolves to `~/.claude`, and a percent-only edit saves the resolved account in place of the default.

### Phase 1b — Save with no choice  · status: done

brain's minor on Part A (familyplan 15:55 PST Dec 8): with no radio checked, Save closes the dialog and saves nothing (`accounts_page.py` `submitMoveDialog`). Fix: Save stays disabled until a radio is checked.

#### As-built

- In every Next dialog, Save stays disabled until a radio is checked, and the hint asks for a choice. A submit with no checked radio sends no request.
- A dialog that opens with no radio checked keeps its saved choice. Keyboard focus reaches the first choice without a selection.

**Files:** `scripts/review_links/accounts_page.py`, `scripts/review_links/test_accounts_page.py`.

### Phase 2 — Claude roles to Codex accounts  · status: todo

**Depends on:** nate's word (via brain). Today a family switch accepts only continuing test roles (`scripts/agents/restart.py:230`, item 1716), and units, showrunners and producers have no Codex profile (`config/models.conf` `[production.codex]` is empty; producers have one saved profile).

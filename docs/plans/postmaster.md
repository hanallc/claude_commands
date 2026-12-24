# Fast recipient lookup in send.py

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** A cold `send.py` recipient lookup returns in a short time, so a caller that sends before an action (the build-hold enforcer before TERM) does not wait about 20 s per recipient.

> **As-built disposition: amend** — `docs/as-built/session-roster.md`

## Delegation Context

- **Project:** `~/.claude` scripts — `send.py` recipient resolution.
- **Project started:** 2026-11-21T13:28:35.019+00:00
- **Stack:** Python 3 (basedpyright strict, unittest).
- **Layout:** `scripts/message/`, `config/`, `docs/as-built/`.
- **Key files:**
  - `scripts/message/send.py` — `resolve_recipient()` and the lookups it calls (`_staff_recipient_match`, `sessions.live_sessions`, `matching_recipients`, `resolve_staff_recipient`).
  - `scripts/message/roster.py`, `scripts/message/sessions.py` — the roster and live session reads.
  - `config/send.conf` — send.py time budgets (`delivery_timeout`, `check_timeout`, and others).
- **Test lanes:** `scripts/message/test_send.py`, `scripts/message/test_roster.py`, `scripts/message/test_send_delivery.py`, and the `test_*.py` beside any other changed file.
- **Build:** none.
- **Test:** `~/.claude/scripts/lib/py ~/.claude/scripts/production/gate.py --affected --repo <worktree>` (`--module <suite/module>` for a named module).
- **Lint:** `basedpyright` on each changed Python file: zero errors, zero warnings.
- **Invariants:**
  - A lookup that cannot prove the recipient still fails with its current reason; a fix never sends to a guessed recipient.
  - Every time budget is a `config/*.conf` key, never a literal in code.

## Phases

### Phase 1 — Find and remove the cause of the slow cold lookup  · status: done

As built (checkpoint 17febddac8, merge 59a6145a0b, repair fd71e67a79):

- A unit name, a local `session:` ID and a local worker's `codex:` ID resolve before any SSH peer read. The `<name>-unit` fallback runs before `matching_recipients`. `_local_worker` proves a worker is on this machine.
- `_send_with_review` reads a focused `MessageParticipants` roster for those local targets. A `--skip-closed` lookup reads `AllRosterSessions`, so it never reports an absence that it cannot prove.
- Cold lookup on natedev, before and after: unit name 4.05 s to 0.99 s; local `session:` 0.87 s to 0.56 s; local `codex:` 0.76 s to 0.58 s. Unknown names still read the peer (about 3 s).
- No total deadline: the showrunner dropped it (11-21 10:16 EST) because its caller, the build-hold enforcer, no longer exists. `config/send.conf` and `roster.py` are unchanged.
- Tests: rows in `scripts/message/test_send.py` and `scripts/message/test_roster.py`. As-built: `docs/as-built/session-roster.md`.

### Phase 2 — Pushes the user asks for skip review  · status: done

As built (List item 163; checkpoint 776c986720 on `natedev-postmaster-pushask`, tip 3101dabe4e, merged to main as b1784d7bbe):

- `scripts/message/send.py` takes `--user-asked` only with `--to user`. It passes the flag to `scripts/notify/pushover.py` on the local path and on the forwarded path (`remote`). A `--user-asked` push skips the `wrong_template` hold.
- `pushover.py` refuses `--user-asked` with exit 2 unless the text id is `push_catalog.NATE_ADHOC_TEXT_ID` (`nate.adhoc`).
- With `--user-asked`, `pushover.send` claims no hold and runs no live review. It posts the draft as written and logs `review.Unreviewed("user asked")`. Silence, priority and `--through-silence` are unchanged.
- `nate.adhoc` without `--user-asked` keeps its review.
- Docs: `commands/nate.md` adhoc sends with `--user-asked`; `commands/message.md` says to pass it only when the user asked for this push in this session.
- Tests: rows in `scripts/notify/test_pushover.py` and `scripts/message/test_send.py`.

### Phase 3 — A push text that nate approves in words passes review  · status: todo

List item 180 (producer morty). Design: `/session/postmaster/run/1965ff92-8600-4c23-8a41-ad0d87146d77/l180_design.md`. The hook change and the nate_style rule start only on nate's go typed in the postmaster pane. The security unit reads the design before code.

#### Work Order

**Goal:** A push text that nate approves in ordinary words, in the session that showed it to him, passes the review with no objection. He types no command and no text id.

**Spec:** The design and its security read are in `/session/postmaster/run/1965ff92-8600-4c23-8a41-ad0d87146d77/l180_design.md`. Read it first. This pass does steps 1 to 5. Steps 6 to 8 wait for nate's go and come in a later note.

1. **Ask.** Add `review.py texts --ask --id <id>`. It prints each rendered example, as `texts` does, with no reviewer call. It writes one ask record per herdr pane (`HERDR_PANE_ID`): text id, `push_texts.fingerprint(entry)`, session id (`CLAUDE_CODE_SESSION_ID`), time. A new ask replaces the old one. Outside herdr, or with no session id, it refuses with exit 2 and a clear reason. Put the state under the notify state folder (`NOTIFY_STATE_DIR`, default `~/.local/state/notify`): `text-asks/<pane>.json`, `text-approvals/<id>-<fingerprint>.json`.
2. **Answer decision.** New module `scripts/notify/text_asks.py` with one entry function for the prompt hook: `answer(session_id, pane, prompt, source_typed, now) -> outcome`. In order:
   a. If no ask file exists for the pane, return at once. This is the only cost for every other prompt: one stat call.
   b. Refuse unless the prompt source is TYPED (the caller passes it), the ask's session is this session, and the ask is younger than the new key `text_ask_minutes` in `config/notify.conf` (follow that file's comment style; read through `scripts.lib.conf`).
   c. Refuse if `script_prompts.typed_by_script(pane, prompt)` matches.
   d. Refuse unless `herdr pane get <pane>` reports `focused: true` and its `agent_session.value` equals the session id. Any herdr error refuses.
   e. Words: accept when the first word is yes, go, ok, approve or approved (case-insensitive, punctuation ignored), and no negation appears anywhere (not, n't, no, don't, never). Any other answer leaves the ask open and records nothing.
   f. On accept: write the approval record (text id, fingerprint, nate's exact words, session, pane, time, `source: user-prompt`), then delete the ask.
   Return a typed outcome for each case (no ask, refused with reason, left open, approved). No bare bool or string.
3. **Record.** `review.py texts --approve --id <id>` without `--user-spec`: when an approval record exists for the id and its current fingerprint, write each example's approval to `push_texts_reviewed.json` with `reviewer: "user-prompt: <words> (<session>, <time>)"` and `objections: []`. Call no reviewer model for that entry. Print one line that names the words. Without a record, the path is unchanged.
4. **Typing records.** In `scripts/herdr/herdr.py`, every text an agent path types is recorded in `script_prompts` before it is sent, not only slash commands. This includes `answer_question` (it sends raw `send-text` with no record today). Keep `script_prompts.record` writing before the send. Check that `conversation_pause.prompt_source` still classifies correctly: a script-typed plain text is now SCHEDULED.
5. **Tests.** Add rows to the existing tests (`scripts/notify/test_review.py`, `scripts/lib/test_script_prompts.py` or the module beside each changed file, a new `scripts/notify/test_text_asks.py`):
   - each refusal case in step 2, with a fake herdr reader and a fixture config (never the live config value);
   - nate's real answers "yes i approve it", "yes", "go" approve; "no", "don't approve", "yes but not that one" do not;
   - no ask file: the function does no herdr call and no other read;
   - `texts --approve` with a matching record writes the user-prompt approval and calls no runner; with a stale fingerprint it uses the normal review path;
   - `answer_question` writes a script record before its `send-text`.
6. (After nate's go) Hook wiring: `scripts/hooks/user-prompt-submit-conversation-pause.py` calls `text_asks.answer`.
7. (After nate's go) `settings.json` `permissions.deny` rows for raw `herdr pane send-text`, `herdr pane send-keys`, `herdr pane send-input`, `herdr pane run`, `herdr agent prompt` and `herdr agent send-keys`.
8. (After nate's go) One rule in `~/rust/nate_style/message/`: a text nate dictated or approved in words is exempt from the reviewer's rules.
9. **Docs.** `docs/as-built/message-clarity.md` where it states how push texts get approved. The `review.py` docstring and usage for `--ask`.
10. **Nothing else.** Add no other guard, check, config key or retry. This path covers push texts only.

**Files:** `scripts/notify/review.py`, `scripts/notify/test_review.py`, `scripts/notify/text_asks.py` (new), `scripts/notify/test_text_asks.py` (new), `scripts/herdr/herdr.py` and its test module, `scripts/lib/script_prompts.py` and its test module (only if needed), `config/notify.conf`, `docs/as-built/message-clarity.md`.

**Acceptance gate:**
- Run `gate.py --affected --repo <worktree>`. A failure is acceptable if it also fails on the base commit.
- basedpyright reports zero errors, zero warnings and zero notes on each changed Python file.

### Phase 4 — The send log keeps a changed relay call  · status: done

As built (checkpoint 74dd0dc24e on `natedev-postmaster-relaylog`, which contains main as of 23:45 EST):

- `read_relay` in `scripts/message/send.py` checks every SendMessage call before its forward checks and early returns. When the relay's `to` or `message` differs from the approved values, `_log_relay_mismatch` appends one JSON line to `STATE/relay_mismatches.jsonl` on the relay host: the relay's target (capped at 256 characters, with `to_truncated`), and 32-character windows of the approved and sent text around the first difference.
- A write failure prints one line to stderr and never blocks the relay. The outcome, the printed line and the exit code stay the same.
- Tests: rows in `scripts/message/test_send.py` read `relay_mismatches(state)`. As-built: `docs/as-built/session-roster.md`.

### Phase 5 — Hooks without a signal handler  · status: done

As built (checkpoint 416bb6a5f4 on `natedev-postmaster-nosig`, which contains main as of 00:37 EST):

- `scripts/hooks/stop-conversation-pause.py` and `scripts/hooks/user-prompt-submit-conversation-pause.py` install no signal handler. Each `__main__` calls `main(budgeted=True)`; direct calls to `main()` run in the caller's process.
- `scripts/hooks/hook_budget.py` (standard library only) starts the deadline before the hook imports `conversation_pause`. It forks a `setsid` supervisor, which forks the worker. The supervisor ends the worker group through `scripts/lib/process_group.send_process_group` at the deadline or when the hook's owner pipe closes, and removes the worker's `.scheduled-prompts-<supervisor>-<worker>-*` temporary files.
- At the deadline the hook prints `conversation-pause: HookBudgetSpent: gave up after N seconds` and exits 0, as before. `CONVERSATION_PAUSE_HOOK_BUDGET` still sets the budget (default 5 s).
- Tests: `scripts/hooks/test_conversation_pause_processes.py` (no signal handler, stalled import, temporary-file cleanup, killed hook ends its worker). As-built: `docs/as-built/conversation-pause.md`.

### Phase 6 — A relay delivers the approved text  · status: done

As built (checkpoint c5d84e9c32 on `natedev-postmaster-relayfix`, tip 18765b08b2 with main 939fc216ed):

- Cause: the relay's model sometimes changed its SendMessage call. On 11-22 it dropped the lines after the body (from `Sender native id:` on) or added a space to the summary. The guard blocked the call, and the send was REFUSED or queued.
- `RELAY_TOOL_GUARD` in `scripts/message/send.py` approves the first SendMessage call and prints a PreToolUse `updatedInput` that sets `to`, `message` and `summary` to the approved values. A later call, another tool or a missing tool id exits 2.
- `read_relay` accepts a call when the proxy forwarded the approved text, even when the model's input differs. The detail adds `guard set the approved input`. A changed call that was not forwarded stays REFUSED.
- `STATE/relay_mismatches.jsonl` still records each changed model input, now with `summary_changed`.
- Tests: rows in `scripts/message/test_send.py`. As-built: `docs/as-built/session-roster.md`.

### Phase 7 — A long relay message does not time out  · status: done

As built (checkpoint 2683705a47 on `natedev-postmaster-relaybig`, base 5e02a261da with main 99f0deddd1):

- Cause: the relay model typed the whole message into its SendMessage call, so a 22 KB message hit `relay timed out after 40 s`.
- `relay_prompt` in `scripts/message/send.py` carries the target, the summary and `RELAY_MESSAGE_STAND_IN` ("approved text"), not the message. The guard sets the approved message.
- `read_relay` and `_log_relay_mismatch` compare the model's `message` with the stand-in. The proxy forward check against the approved text is unchanged.
- Live proof: a 22,231-char message arrived whole in 8.7 s, with no `guard set` detail.
- Tests: rows in `scripts/message/test_send.py`. As-built: `docs/as-built/session-roster.md`.

### Phase 8 — A one-line push text  · status: done

As built (checkpoint 6e39bb203c, stacked on phase 7 on `natedev-postmaster-relaybig`):

- `PushText.one_line` in `scripts/notify/push_texts.py`. `catalog()` refuses it on an entry with an action, a session or a body. `fingerprint` includes it only when True.
- `RenderedPush.posted_title` is empty and `posted_body` is the rendered title for a one-line text. `scripts/notify/pushover.py` leaves out the Pushover `title`; the phone shows the app name. The `Sent by:` footer stays.
- `review.py` approval drafts and `--ask` output show the text as posted.
- No live entry sets the flag. Accounts sets the entries after nate's words.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `test_review.py`. As-built: `docs/as-built/message-clarity.md`.
- Gate: the showrunner asked for direct tests instead of the queue (11-22 17:44 PST). 718 tests in `scripts.message.test_send` and all `scripts/notify` test modules passed. The merge gate is the full proof.

### Phase 9 — An announcement goes to live sessions only  · status: done

List item 268 (nate 11-23 14:08 PST). `broadcast.py --all` printed 887 lines: 59 sent and 824 closed workers.

As built (commit 2e4efe5d53, phase livecast, on main by 892cb2d74f on 11-24):

- `scripts/production/broadcast.py` leaves closed worker rows out of every group: no send attempt and no output line. Stopped, unknown and incomplete workers keep their line.
- `scripts/message/roster.py` keeps confirmed closure as its own typed state. The roster row and the send.py refusal text do not change.
- Tests: `scripts/production/test_broadcast.py`, `scripts/message/test_roster.py`. Doc: `docs/as-built/session-roster.md`.

### Phase 10 — Approved push texts go into the catalog  · status: done

As built (checkpoint 0b8bbb4980, branch `postmaster-textcat`, stacked with phase 11):

- `scripts/notify/push_catalog.py` carries the texts nate approved on the Images page: quota.claude_expiry, mac_idle.unreachable, nightly.result, nixos.gpu_stopped, nixos.ups_no_contact, nixos.ups_power_back, nixos.ups_replace_battery, nixos.ups_shutdown, silence.auto_off, silence.auto_on. `push_texts_reviewed.json` records each approval with nate's words, place and time.
- `hide_sender_values` raises when a hidden sender value is missing; `silence_auto_off_values` raises on an unknown held sentence; `mac_idle_unreachable_values` keeps `minutes` for the sender.
- `scripts/notify/push_texts.py` renders no trailing newline for an empty body.
- nixos.ups_battery and quota.codex_workers_moved stay as on main: their approved titles exceed the 44-character phone title. Shorter titles went back to nate.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `scripts/whoami/test_quota_alert_expiry.py`.
- Gate: `--affected`, Mac Linux guest gate passed, 697 modules (11-24).

### Phase 11 — A production announcement survives a passing unreadable record  · status: done

As built (commit 3d4a6fc921 on `postmaster-retry`, stacked as checkpoint 0b8bbb4980):

- The `--production` path in `scripts/production/broadcast.py` reads the roster a second time when each roster problem is an unreadable session record, on either machine. The wait before the second read comes from `config/session_retries.toml`. A record still unreadable stops the send, as the staff-copies phase 52 rule requires. Any other problem stops it at once.
- `scripts/message/roster.py` names the unreadable-record problem as a typed value.
- Tests: `scripts/production/test_broadcast.py` (recovers on the second read with a recipient seen only then, stays blocked, other problem stops at once; the sleep uses the configured wait), `scripts/message/test_roster.py`.
- Gate: stacked with phase 10, 697 modules passed (11-24).

### Phase 12 — The auto mode refusal push is short  · status: done

Item 221. nate approved the auto_mode.refused before/after pair on the Images page (07:37 PST Nov 24).

As built (commit ae4642959e, stacked with phase 13 as 0bee23a714, on main as e75528b945 on 11-24):

- auto_mode.refused shows "<session>: <count> <noun> refused; <what waits>" and the action line only. The command list, the Go and Allow rule sentences and the sender prefix are gone. RCA still gets each refused command in full.
- The waits clause stays in the title when it fits in 44 characters; the 30 s review judges only that clause.
- `scripts/message/send.py` asks for `waits` in the title form. The approval is in `push_texts_reviewed.json`.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `scripts/message/test_send.py`.

### Phase 13 — The UPS battery push is short; dead shutdown texts go  · status: done

Item 221: nate approved the nixos.ups_battery before/after pair on the Images page (09:49 PST Nov 24). List items 330 and 331: dwight decided to delete five shutdown texts that no code sends (09:21 PST Nov 24).

As built (commit 4c60b6b40f, stacked with phase 12 as 0bee23a714, on main as e75528b945 on 11-24):

- nixos.ups_battery shows "Power out: natedev on battery, <minutes> min left" and the action "Save your open work on natedev now." with no body. The sender still passes `charge`; the push does not show it.
- The catalog loses shutdown.move_failed, restart_incomplete, restart_untrusted, restart_untrusted_unlisted and manual_restart, with their approvals and tests.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `test_review.py`.

### Phase 14 — The review watch push goes  · status: done

Item 221: nate, Images page, 10:28 PST Nov 24, on review_watch.acknowledge: "this looks like a one off that should just be removed".

As built (commit c88a139532, branch `postmaster-nowatch`, on main as 80ccf6437a on 11-24):

- Removed: the review_watch.acknowledge text and approval, its push reference kind and silence branch, `ci_points.py watch`, `review_regime.py watch` and `ack`, and the showrunner watch step.
- The review ledger (`review_regime.py add` and `report`) and `ci_points.py due` stay. The as-built docs say the watch is removed.
- Tests: the tests of the removed parts are deleted; `scripts/production/test_ci_points.py`, `test_review_regime.py`, `scripts/notify/test_pushover.py` keep the rest.

### Phase 15 — The nightly assigned push is short  · status: done

Item 221: nate approved the nightly.assigned pair (10:33 PST Nov 24) and the nightly.not_run text (11:21 PST Nov 24) on the Images page.

As built (commits 30f8b4f25b and 85f64814a7, branch `postmaster-nowatch`, on main as 80ccf6437a on 11-24):

- nightly.assigned shows "Nightly check failed" and one line, "Fix assigned to: <unit>.", with no action line.
- nightly.not_run shows "Nightly check did not run", a Why line and a Next run line. `scripts/production/nightly_schedule.py` reads the next start of claude-nightly.timer. A fetch failure has no action line; cold credentials keep the github-warmup action.
- An `ActionTemplate` can omit an empty action line; the review.py approval preview omits it too.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `test_review.py`, `scripts/production/test_gate_suites_types.py`.

### Phase 16 — The AWS refused read push names one short command  · status: done (on main 3ecd5da3a3)

Item 221, List item 359: nate approved the aws.snapshot_failed text in brain's review (about 11:10 PST Nov 24). It goes live only after the `aws-deploy` command exists on natedev (builds, aws unit).

#### Work Order

**Goal:** The typical push renders the title "AWS refused a price read", the action "In a terminal on natedev, run aws-deploy. It asks for your AWS admin passphrase." and the body "AWS refused the us-east-2 price read, because our AWS setup does not allow it yet. The command adds the permission. Without the read, AWS merge tests skip that region after 2 hours."

1. `scripts/notify/push_catalog.py` and `scripts/aws_target/aws_target.py`: the sender gives the read and the region of each refused read. One refused read renders the approved form; several name each read in the same form.
2. The sentence "The command only allows these reads and costs nothing" goes.
3. Approval record: `review.py texts --approve --id aws.snapshot_failed` with nate's words.
4. Tests: rows for the approved text.

**Acceptance gate:** `copies.py run ... gate.py --affected` passes; basedpyright clean on each changed file. Merge only after `aws-deploy` exists on natedev.

### Phase 17 — Six approved push texts go into the catalog  · status: done

Item 221: nate approved six texts on the Images page (Nov 24).

As built (commit 9b0213d940, stacked on `postmaster-nowatch`, on main as 80ccf6437a on 11-24):

- quota.codex_workers_moved, paid_credits, paid_credits_queued and stall_watch.permission_prompt use the approved texts. Each title fits 44 characters.
- A paid-credit push held by silence builds the /tune account list again from live config at release. A failed read uses the saved list and logs one warning.
- Tests: `scripts/notify/test_push_texts.py`, `test_pushover.py`, `scripts/production/test_stall_watch.py`, the `scripts/whoami/test_quota_*` modules.

### Phase 18 — The needs_go push names the List item to press Go on  · status: done (on main 3ecd5da3a3)

Item 325 and item 221: nate approved the session.needs_go before/after pair on the Images page (image b09de2d3d949, 11:23 PST Nov 24).

#### Work Order

**Goal:** The session.needs_go push renders the title "trunk waits for your go", the line "Session: trunk", and the action "Press Go on List item 412: remove arrange_jacks/ from phases/130/files; 140 owns it". No sender prefix, no pane, no line to type, no reason and no "what the go does".

1. Base: the needsme branch (List item 232: the List page Go button and `the_list.py ask`). The hash merges only with or after needsme.
2. `send.py` session.needs_go takes the List item number of the open go ask. It refuses the send when that item has no open go ask (`the_list.answerable_asks`).
3. Catalog text and approval record with nate's words; tests; docs for the new form.

**Acceptance gate:** `copies.py run ... gate.py --affected` passes; basedpyright clean on each changed file.

### Phase 19 — /codex_winddown and its codex.reset_ready push go  · status: done

List item 326: nate asked to remove /codex_winddown (11:31 PST Nov 24).

As built (commit 3585399dde, branch `postmaster-nowinddown`, on main as 50b18f9c62 on 11-25):

- The command file, `scripts/production/codex_winddown.py` and its tests are deleted. The codex.reset_ready push and its approval record go. `process_table.is_codex_agent` and `live_units.LiveUnitIds`/`live_unit_ids` lost their only caller and are deleted.
- Silence release drops a kept push whose template is not in the catalog and logs "dropped: retired template <id>".
- Shared checks moved to `scripts/message/test_sessions.py` and `scripts/production/test_broadcast.py`.

### Phase 20 — shutdown.restart_failed names the session and the resume command  · status: done

List items 327 and 331: nate approved the text in brain's review ("yes", 11:41 PST Nov 24).

As built (commits 6e6600788d and 508f4d2237, branch `postmaster-norcapush`, on main as 50b18f9c62 on 11-25):

- The title is "<session> did not start on <account>"; the action is "In the natedev session, run: /agents resume <session> --to <account>"; no body. With no name or an ambiguous name, the action names the session id. A long name ends in "…".
- A unit that its watchdog starts again gets no push; the watchdog sends the push once when the start fails.
- `/agents resume` on natedev reaches a session hosted on the Mac over ssh. A named resume refuses a row with no machine or no route, with its reason.
- A kept restart_failed push renders again at silence release, or drops with one log line when it lacks the session.
- Tests: `scripts/agents/test_stop_resume.py`, `test_shutdown_cli.py`, `test_pause_exit.py`, `test_shutdown_status.py`, `scripts/notify/test_push_texts.py`, `test_pushover.py`.

### Phase 21 — Every Builds page run shows its unit and its showrunner  · status: done (on main 3ecd5da3a3)

List item 373: nate, Nov 24 13:10 PST: "handler doesn't show a showrunner in its tooltip - that should be impossible - it's an invariant". Sent by builds.

#### Work Order

**Goal:** every run on the Builds page resolves to its unit and its showrunner. A known unit never shows fallback text.

1. Find why the handler row (Codex worker impl2 of unit cargo-liner/handler, session 01a1d62e-5f73-7b80-b00e-1842d70c3a4d, Mac run of `cargo build --locked --release -p cargo-berth`) shows "Caller: unregistered session" and no showrunner. On natedev, `unit_labels.unit_labels_for` resolves the session to cargo-liner/handler.
2. Fix the cause where it lives. Add no fallback text for a known unit.
3. Prove it on live-shape data (builds_page_real_rows.json shape) and take one dark desktop shot of the tooltip.

**Acceptance gate:** `copies.py run ... gate.py --affected` passes; basedpyright clean on each changed file; the shot shows the handler tooltip with unit and showrunner.

### Phase 22 — rca.py sends no "finding why" or "fixed why" push  · status: done

List item 330: nate, Nov 24 13:28 PST: "okay no push - only the first is fine".

As built (commits 3d1df89bc5 and f82023bd6b, branch `postmaster-norcapush`, on main as 50b18f9c62 on 11-25):

- The first permission alert stays. `rca.py start` records the owner; `rca.py fixed` records the cause, fix and commit and retires the alert. Neither sends a push.
- `rca.py fixed` exits 1 when the alert retirement fails and says the alert can repeat; a second call retries.
- permission.rca_started, rca_fixed and rca_fixed_rewritten, their review records and the send.py rows are removed. Silence release drops kept pushes of these templates.
- Tests: `scripts/message/test_rca.py`, `test_send.py`, `scripts/notify/test_pushover.py`. Doc: `docs/as-built/message-clarity.md`.

### Phase 23 — No phone text shows "No action needed."  · status: done

List 221: nate, Nov 22: 'don't say"No action needed" i already know that - just elide it'. natedev, Nov 27 03:06 PST: go for parts 1, 3 and 4. The nate.adhoc action field is dropped (natedev 03:07 PST).

As built (tip ab8abb95b6, branch `postmaster-noaction`, on main as e42c959226 on 11-27):

- `scripts/notify/user_action.py` owns the header rule: `notification_header()` and `notification_message()` replace `first_line()`. No action gives only the session line, or no header. Leading whitespace-only lines go. `LEGACY_NO_ACTION_LINE` lets old records parse.
- `scripts/notify/pushover.py`, `review.py`, `silence.py` and `scripts/message/send.py` join the header and body through these functions. `review.py check` and `replay` print the phone header; `replay` reads old log lines, legacy actions and sampled replies.
- Catalog texts and their approvals do not change: 45 of 45 fingerprints, 89 approvals match. No `review.py texts --approve`.
- Stated limit: an old record with no header field and an "Action:" body line replays as an action, as main did before.
- The nate_style guide `message/push-body-under-500.md` counts only the lines that appear (nate_style 6587583).
- Tests: `scripts/notify/test_pushover.py`, `test_review.py`, `test_push_texts.py`, `test_silence.py`, `scripts/message/test_send.py`, `scripts/hooks/test_push_gate.py`, `scripts/whoami/test_quota_zero_episode.py`.
- Gate: `--affected` green on ab8abb95b6 (11-27); behavior check exit 0, key 5c2c4358.

### Phase 24 — The stop pause hook finishes in its budget under load  · status: done

List 565, producer morty: "Bug: the conversation pause hook gives up after 5 seconds when the machine is busy". nate, Nov 27: root cause it as a bug; no weaker test and no longer limit as the only fix. natedev go 11-28 03:07 EST.

As built (tip c7b9c05e1c, branch `postmaster-pauseflake`, on main as 22086a99db on 11-28):

- Cause: inside its 5 s budget, the stop hook imported all of `conversation_pause.py` with `scripts.message`, `scripts.production` and `scripts.lib.conf`, only to lock and rewrite one JSON record. At load 156 the cold import passed 5 s.
- `scripts/hooks/pause_record.py` holds the record lock, the record and phase types, their read and write, `mark_reply_ended` and the scheduled prompt records, with standard-library imports only. `conversation_pause.py` imports these names; the stop hook imports only `pause_record`.
- `hook_budget.pause_state_root` is the one state root; the `state_root` aliases are removed. `record_path` and `scheduled_prompts_path` live in `hook_budget.py`.
- Cold import inside the budget: 533 ms before, 194 ms after. The 5 s budget and `test_hooks_install_no_signal_handler` do not change.
- Tests: `scripts/hooks/test_conversation_pause_processes.py` (the stop worker loads no `scripts.message`, `scripts.production` or `scripts.lib.conf` module). Doc: `docs/as-built/conversation-pause.md`.
- Gate: `--affected` green on c7b9c05e1c, 703 modules (11-28); behavior check exit 0, key 056714ba.

### Phase 25 — worktree_records finds the nixos main checkout on each machine  · status: done (on main 2173f56d41)

natedev 14:12 EST 11-29 (bob answer 1) and 14:39 EST: the nixos fix, on the normal phase path. List 673 waits on it. Work Order: `/session/postmaster/run/1965ff92-8600-4c23-8a41-ad0d87146d77/phases/25/implementation_prompt.md`.

### Phase 26 — test_send gives its daemon routing tests a fake herdr  · status: done (main 8a3d939832)

As built (3d47e75721): `AccountDaemonRoutingTests` puts a fake `herdr` on PATH. It answers `--session default session list --json` with one idle default session; any other call exits 91. The hang cause is not proved.

### Phase 27 — Forked test children for the pilot modules  · status: parked (linus 17:24 EST 11-29; nothing goes to main)

natedev 14:39 EST 11-29: the fork pilot (tip 9ff2188669, about 394 lines) on the normal phase path, after phases 25 and 26.

### Phase 28 — A kernel-hidden thread does not count as folder use  · status: done (main 573c18e378)

As built (8169f43f7a, 6e38efab9e in `tmp_sweep`): a thread whose /proc entry the kernel refuses (such as kwin_wayland threads) no longer counts as a process that uses a folder, so `worktrees.py migrate` moves folders on natedev again.

### Phase 29 — The account routing tests read the process start on macOS and quote the ps path  · status: done (main 8a3d939832)

As built (18a2cbf14f, bc0fb38025): on macOS the fake `ps` forwards only the two process start forms to `/bin/ps`, so `sessions.process_start` works. `PROCESS_TABLE_PS` is passed through `shlex.quote`, so a root path with a space stays one word.

### Phase 30 — A question, bug or item nate files from the Review page or a Builds row passes the review hold  · status: done (on main bf50bd9123)

List 706 (bug, producer bob; linus 16:45 EST 11-29, urgent): nate's question Q736 sat 36 min in bob's review hold, and Q735 sat 95 min. The hold passes only text that starts with `URGENT:`. Before phase 27.

## Acceptance gate

- basedpyright reports zero errors, zero warnings and zero notes on each changed Python file.
- Each tip passes `copies.py run ... gate.py --affected` before its hash goes out.

### Phase 31 — The parallel Bug posts in the new item test check a published version  · status: dropped (origin/linus 61a7e8f690 holds the same fix)

linus 19:24 EST 11-29 (first in line): `test_serve.py` `test_new_item_publishes_native_records_before_notices` (kind=bug) fails on main 8a3d939832 in 2 of 6 runs. The repeat Bug post publishes a new snapshot before the first reply is checked.

Dropped 11-29 21:21 EST. origin/linus 61a7e8f690 records each packed snapshot, so the reply check finds a superseded version. The merge of origin/linus into raceitem (6f40e5f5eb) has the tree of origin/linus, so phase 31 adds no change.

### Phase 32 — Messages to a producer arrive in groups (List 773)  · status: done — on main 0049816b86 (batch bugH, 13:56 EST Nov 30)

nate 11-29 23:39 and 23:40 EST, through morty and linus. Normal messages to a producer wait and arrive together as one delivery. The wait is a config value of 15 minutes. An urgent message arrives at once. Each input nate types in that producer tab starts the wait again. The grouping is always on. The separate message hold of the ad hoc review goes away, so one process remains. The skills that describe messages to producers describe the new way.

linus 23:56 EST: go on the plan, working key name `producer_batch_minutes`. Build on the efficiency phase 65 List 343 pause hold repair (tip about 01:30 EST), so send.py has one hold path.

Plan:

1. `config/send.conf` gets `producer_batch_minutes=15`. The keys `review_hold` and `review_hold_idle_minutes` are deleted.
2. Every normal message to a producer waits. The group goes out `producer_batch_minutes` after the later of the first kept message and nate's last typed input in that tab.
3. An urgent message to an active producer goes at once and takes the kept group with it.
4. A transient systemd timer for each producer delivers the group on time.
5. The ad hoc review sets no hold. Docs and skills describe the new way.

Constraints from efficiency (23:56 EST):

- Keep the pause hold parts of `review_hold.py`: `_file_lock`, `_try_file_lock`, `pause_lock`, `try_pause_lock`, `SealedContinuation`, `PauseFollowup`, `PauseHeldMessage`, `PauseFiles`, `DirectorPauseHold`, `director_pause`, `continuation_accepted`. They can move to a new module.
- `keep_deferred_review` and `_review_release_hold` move deferred review messages into the pause hold. Remove them with the review hold.
- Keep the send.py pause parts: `current_director_hold`, `pause_delivery_complete`, `queued_pause_message`, `socket_reply_outcomes`, `PauseQueueTransfer`, `_pause_delivery`, and the pause gate in `_send_with_review`. Keep the staff.py pause writes and the resume paths in `agents/shutdown.py` and `stop_resume.py`.
- A group or timer delivery to a paused producer goes into the pause hold, under `pause_lock`, through the same gate.
- An urgent message to a paused producer waits in the pause hold.

### Phase 33 — Cheaper starts for send, worktrees, scratch_guard and worker_panes (costprobe, List 779)  · status: done (on main 88d4ba0f10; test_send flake fix 4ca88ba36f on main)

linus 05:33 EST Nov 30 (List 779): judge the 10 postmaster-costprobe commits and send one tip joined with origin/linus. The work started Nov 29 01:49 EST as test-time work with no plan phase; this heading records it.

Tip postmaster-costprobe2 9a9cf39bac on origin/linus ad171b092b. Kept: 2be9541d98, d4cea4534c, e85a688f43, 8c4ca5bb6b. Dropped: 6f54b02b0e, 5bbc6a70ab, 2345d6ccff (linus has a newer form), 5cf39c18e3 (copies_config.py is gone), 7943139111 and 8b4038fc63 (each cancels the other).

### Phase 34 — Messages to a showrunner wait while nate types in its tab (L773 follow-on)  · status: done — on main as ff3ab062b4 (main 5f6a22c1ca, 15:03 EST Nov 30)

nate 13:21 EST Nov 30 on item 150, through morty: "whenever Nate interacts with a producer (it should be interacts with any producer or showrunner) that messages get stopped." morty 13:23 EST: a showrunner gets no fixed 15-minute group; its messages wait only while nate interacts, urgent overrides, and they arrive when the interaction timer ends.

Plan:

1. A showrunner row takes the producer group path only while nate's last typed input in its tab is less than `producer_batch_minutes` old.
2. Its group goes out `producer_batch_minutes` after that input. The first kept message does not move the time.
3. With no recent input, a message to a showrunner goes at once, as today.
4. An urgent message goes at once and takes the kept group with it.
5. The as-built doc and the producer message skills describe the showrunner rule.

Base: phase 32 tip 22ddf73d9a, so the tip in the linus merge line stays as is.

### Phase 921 — A folder move reads a moved production doc at its new path (List 921)  · status: done (tip A on main 8575fc177a; tip B f9ff615b9a on main 93aecb92d4)

linus 17:20 EST Nov 30: own the move fix, first priority. linus 17:22: name the root cause first; no guard; each reader resolves the doc at the time of use. bob 17:44 and 17:59 add the ended background tasks and the conversation file folders.

1. Tip A e46ed6dc58 (branch postmaster-movedoc): the folder move checks workers against the current staff record; the merge batch reads the parent production doc again when its path moved.
2. Tip B a4d652c5f4 (same branch): the move names each background task it ends and tells the restarted session; the move and each Claude restart put the session's conversation file in the project folder of its launch folder.

### Phase 921c — An account move resume puts the conversation file in the launch folder's project (List 921 fault)  · status: done (on main e2a920c61f)

linus 14:02 EST Dec 1: in real use, hana and spacetime resumed after the 11:02 EST showrunner account move in their new worktree folders, but their conversation files stayed in the old project folders.

Cause: `stop_resume._resume_once` starts a row with a saved pane entry by its own launch path. That path moves the launch folder (`worktrees.moved_launch_folder`) but never calls the conversation move. Tip B put the conversation move only in `restart.start_row`, which `_resume_once` calls only for a row without a saved entry or an enrolled showrunner worker.

Fix: one placement function in `worktree_links`, called by both launch paths before a Claude resume. Test: the saved-entry resume in a moved folder moves the conversation file.

### Phase 1124 — A limit that stops work writes one record line (List 1124)  · status: done (on main 4a590d7189)
linus 19:26 EST Dec 1 (producer brain; nate 19:23 EST: "Okay yes. Try it"). Tip time Dec 3 10:00 EST.

1. One shared function writes one record line when a limit stops or refuses work: time with zone, machine, limit (config file and key, or code place), its value and the work it stopped. No email, token or file content.
2. The caller can name the machine and give a count of stops (builds: natedev records Mac stops of mac_test abandoned_session_minutes from a count that offload.py removal_script prints).
3. One command prints the stops of natedev and the Mac since a given time.
4. Calls at 9 limits: agent_notes job.timeout_seconds, parts.quota.timeout_seconds, watchdog.recovery_seconds; accounts role_map_timeout_seconds; shutdown stop_grace_seconds, start_seconds, move.stuck_seconds; the fixed 15 s in agents/stop_resume.py; production rename_run_stop_wait_seconds.
5. No limit changes value or behavior. No page.

As built: `scripts/lib/limit_stops.py` (`record`, `--since` print over ssh). Tip 806a7b9194 on origin/postmaster-limitstop, gate --affected 744/0 clean, sent to linus 20:50 EST Dec 1. The first tip 89270857c8 was red in `lib/test_user_zone.py`; the fix adds limit_stops to its machine-zone allow list. Coverage limits sent: start_seconds only at the `_start_session` "never started" point; stop_grace_seconds not in detached_runs, kill_action or waiting_stop (builds).

Follow-on tips, all on main:
1. 11680930e1: `record_spent` records shutdown start_seconds on the restart.py launch and the Codex and producer start paths, when that limit set the time and the wait used it.
2. e030e0ade1, bc0542e86a: the machine name is the machines.conf alias of this platform, not a literal name; the test reads a machines.conf fixture.
3. 4a590d7189: in a test run, `record_path()` raises `LiveRecordInTest` for this account's live record. `build_folders.active_test_run_folder()` gives the test run marker to both live checks.

Follow-up: use `machines.this_machine` when l846m reaches main.

### Phase 1124c — limit_stops reads this machine through machines.py (List 1124 follow-up)  · status: done (on main 35b1602805)
linus 21:24 EST Dec 1 order: use `machines.this_machine` when l846m is on main. l846m is on main (d5600239e8).

Workers: 1 writer (`impl`: scripts/lib/limit_stops.py and scripts/lib/test_limit_stops.py).

1. `_this_machine` calls `machines.this_machine()`. It keeps the read with no warning and the fallback to `sys.platform`.
2. The `--since` print reads the other workstations from `machines.workstations()`.
3. No behavior change. The existing limit_stops tests pass unchanged.

### Phase 1228 — The Mac reads the natedev roster again (List 1228)  · status: done (tip f006b09adf on main, 51e4298168)
linus 13:55 EST Dec 2 (producer brain, nate's item). Mockup 09e5dff44630 approved by nate 15:11 EST.

Workers: 1 writer (`roster`: scripts/message/roster.py, scripts/message/test_roster.py).

1. The roster snapshot encoder and decoder agree for old astra worker rows (WorkerAssignment with an astra slot_role, role AssignmentUnrecorded, slot '').
2. A round-trip test with such a row.
3. One unreadable snapshot entry becomes one roster problem; the other rows of that machine stay.

List 1230 joins this phase (mockup ac8174f4e9ab approved 15:11 EST): `sendfix` slot (worker relayfix) owns scripts/message/send.py and test_send.py. A session: address reaches its session without --machine when a roster read has a problem; test for a send while the peer roster read fails.

Workers: 2 writers. Tip time 17:30 EST Dec 2.

## Phase l1709 — nate's announcements pass every hold (List 1709)  · status: done (cuts 1-3 on main 039182fa60)
linus 21:12 EST Dec 2, an exception to nate's pause. nate 21:09: "it should not be possible for my announcements to be ignored paused or not".

1. Cut 1 (l1709a, tip 4f09952922): broadcast.py --announcement marks each send; send.py delivers a user announcement at once through the producer and showrunner batch hold, the typing hold, the director pause hold and the legacy review hold. Held messages stay held. Only the four announce commands pass the option.
2. Cut 2 (l1709b, tip 00bb6697a7): with --announcement, a send that is kept, queued, refused or not confirmed is "not reached" with its cause; one closing line names each such session; broadcast.py exits 1. A Mac token-relay failure reports its relay exit and result.
3. Cut 3 (tip 030f01ae00): a Mac that ssh does not reach is named in the closing line.

Open: morty's live test after main; the Mac cause it reports decides any cut 4.

## Phase rcpt — delayed Codex result receipt (List 2978)  · status: done (on main 51a24cfce1)
builds 18:05 +07 Dec 17: 20 detached records said "no result receipt" although the result arrived.

1. Cause: send.py read the Codex transcript too early after the prompt returned (send.py:8830, detached_runs.py:4613).
2. Fix (tip postmaster-rcpt-r1 223eb57955): watch the transcript after the prompt returns and read the submission boundary again when Codex appends the result. A missing result is retried on the same idle worker after the configured delay.

## Phase nofail — no send ends failed (List 2978)  · status: tip postmaster-nofail-r8 3e8d275ad7 in the merge line
nate Dec 17: no send ends failed; a duplicate is acceptable; no sender resends by hand.

1. Kept results: relay tries exhausted, unconfirmed repeats, an incomplete roster and an unconfirmed postmaster delivery end "kept"; the recipient queue keeps the message for the next delivery.
2. Queue storage is not recorded as delivery, so the next delivery sends the kept copy.
3. The SendMessage summary is cut at Claude Code's limit (SEND_MESSAGE_SUMMARY_LIMIT, an external literal).
4. Full tests (1163 modules) and full types pass on r8.

## Phase resultmsg — worker results as ordinary messages (List 3034)  · status: done (postmaster-resultmsg-r5 fb16341a2a, main cd76d94359)
The sender restores the parked pane and sends the result as one ordinary message.
The sender preserves a visible Codex draft.
The holder receives the result if the pane cannot resume or contains a draft.
If cancellation occurs before receipt, the sender sends no result.
The ordinary turn-end report tells the director about a result-turn error.

## Phase l3057 — one waiting copy per message key (List 3057)  · status: done (postmaster-keyonce-r4 5376b5afb8, main ce0467e462)
Send checks the saved text, key and recipient.
If all three match, Send returns `SKIPPED: one copy waits` with exit 0 and the saved wait.
For an active send, a retry returns `PENDING` with exit 5.
Changed text follows the queue, batch or pause rules.

## Phase nofollow — missing recipients (List 3086)  · status: done (postmaster-nofollow-r3 f0c7a8f4d6, main fea6a875cd)
Send retains the message body after confirmed absence and queues one notice.
Send requires at least three absence checks over `session_batch_minutes`.
An incomplete read resets the observation window.
On the first retry, Send routes a stopped or closed worker's message to its director.
Socket failures and notice retries have a copy limit.
The peer confirms storage before the sender removes its local copy.

## Phase keptlog — kept sends reach their recipient (List 3100)  · status: done (on main defe1e602b)
Nate's original requirement allowed a second copy and prohibited failed sends and manual resends.
Morty required delivery to a live recipient without a restart, with at most three copies and no continuous retries.
On main, a send can still fail and require manual recovery.

1. Cut 1 (postmaster-keptlog-r1 6525ade715, merge c6a6ee11ed) keeps the full message in the recipient queue and the `kept` log entry.
   Send logs queue replacements and delivery outcomes with the full message.
   A refused peer transfer preserves the local copy and reports its recovery path.
2. Cut 2 (postmaster-relayreply-r4 5b32cfebce, merge e1c9ad5b07) covers socket replies.
   The timer retries socket replies in both queues.
   After three copies or 15 minutes, Send archives the reply, releases its key and requests a resend.
   If the sender has no notice address, `reply_without_notice` in `send.py` identifies the reply.
   Send archives it immediately and the send fails.
3. Cut 3 (postmaster-keptlog-r5 320088eb67, merge defe1e602b) limits copies for the kept-delivery worker.
   Send checks earlier receipts before another copy.
   Refusals and incomplete checks preserve the producer group.
   Complete misses count toward the limit.
   Send archives exhausted groups and notifies their senders.
   It logs a missing producer once per saved group.
4. heldfds (postmaster-heldfds-r1 a570eba8b5, merge 4639448a85) covers gate notices.
   Gate alert and time-limit notices use a private environment copy without `WAIT_HELD_FDS`.

## Phase wunconf — an unconfirmed worker prompt ends kept, not failed (List 3100)  · status: done (on main cdcabdd5b9)
1. Cut (postmaster-wunconf-r1 af920054d1, main cdcabdd5b9) covers ordinary worker prompts.
   If submission is uncertain, Send keeps one queue copy and logs `kept`.
   Send preserves its once-per-key acceptance.
2. Send retries when the worker is working, idle or done.
   The first submission counts toward the default limit of three copies.
   The default deadline is 15 minutes.
   At the limit or deadline, Send attempts director handoff.
3. M1a remains open on main.
   A removed worker enters the missing-recipient recovery path before the deadline.

## Phase unread — no unread message is lost at a session change (List 5855)  · status: done (on main 8ef48ad90c)
1. Cut (postmaster-unread-r1 a3aa2bcde3, main 8ef48ad90c): at a session change, Send reads the old transcript and delivers each queued message that the old session did not read.
2. Second row (phase unread2, postmaster-unread2-r1 cbfde0410f) is on main 360b933607. Third row (phases unread3 and staffaddr, Lists 5855 and 5990, postmaster-unread3-r5 068fc69d6e) is on main 36c8af9735: each loss path ends in a recovered message or a notice. A message to a staff ID reaches the current member. The later points are in List 5985.
3. Fourth row (phases deadrows and lockretry, List 5990, postmaster-deadrows-r2 b5a0cd560e) is on main c0cf95c44b: a message to an ended session leaves the wait list, and its sender gets one notice. A busy lock is tried again.

## Phase laterun — a late worker result reaches the worker or the director (List 5860)  · status: done (on main 8ef48ad90c)
1. Cut (postmaster-laterun-r1 8aab17f454, main 8ef48ad90c): a pane change during a resume is retried; restore defers worker anomalies; worker.end prints its close reason; one line for each unreadable pane.
2. Second row (phase laterun2, postmaster-laterun2-r1 965d06f15d) is on main f7ea600960: each unmatched stopped run reports its reason and one director notice; worker results stay after staff read errors; one director attempt per drain.
3. Third row (phases laterun3, laterun4 and laterun5, postmaster-laterun4-r2 2274d132b9) is on main c0cf95c44b: a run result goes to the worker first. After three copies or 15 minutes it goes to the director. A result after a stop goes only to the director. Old and new programs can run together.
4. Fourth row (phase laterun6, postmaster-laterun6-r2 206fda5fed) is on main 070f5cdcd1: the repeat guard no longer holds the notice of a run result to the director. Five old results waited behind the guard.
5. Fifth row (phase laterun7, postmaster-urgentfast-r2 63e391e408) is on main 0d337c35de: a run result leaves the queue after its director receives it.
6. Sixth row (phase loadtests, postmaster-loadtests-r1 90e3161b71) is on main 0d337c35de: two tests pass on a slow computer. Send saves the receipt of an accepted relay when the message lock is busy.
7. Seventh row (phase typekeys, postmaster-typekeys-r1 870c0f6521) is on main a804ee13ca: the type errors in the message programs are repaired.

## Phase retire — a message to a removed recipient reaches a person (List 5893)  · status: done (on main 2c878c230e)
1. Cut (phase retire2, postmaster-retire2-r1 60da10732c, main 2c878c230e): when a saved group has no staff recipient, Send uses its late notice to tell the sender. A sender with no staff row gives the notice to the holder of `MESSAGE_OWNER_NOTICES`.
2. Second row (phase retire3, postmaster-retire3-r1 31d531d02c) is on main 779978aabd: late notices stay until a staff member can receive them.
3. Third row (postmaster-retire3-r2 197568ff5d) is on main 179a90f1c9: the notice names each late message. The holder of `MESSAGE_OWNER_NOTICES` gets the notice after a reader is removed.

## Phase dirscan — one retry timer for all directors (List 5926)  · status: done (on main c7d0680938)
1. Cut (postmaster-dirscan-r2 03e7235a31, main c7d0680938): one timer scans the waiting groups of all directors. The timer for each director is removed. A scan with no waiting group stops before the full import. A send replaces the timer when its command or environment changes.
2. Second row (phase dirscan2, postmaster-dirscan2-r1 2830c6cfcb) is on main d03f2a2feb. The later points are in List 5989.

## Phase codexwait — a Codex message waits for its client (List 5891)  · status: done (on main fdbd30f6fa)
1. Cut (postmaster-codexwait3-r2 1d1cf62d74, main fdbd30f6fa): Send checks the Codex client before each delivery. A message waits when the thread has no client. The sender gets a warning when the arrival is uncertain. The later points are in List 5979.

## Phase leakguard — no Python test writes live message state (List 5855)  · status: done (on main 02aa8d6258)
1. Cut (postmaster-leakguard-r4 5a9c087ea7, main 02aa8d6258): a guard starts with each Python test and refuses writes to live message paths. As-built: `docs/as-built/test-message-guard.md`.
2. Second row (postmaster-types5855-r1 ab4f0a82f3) is on main 770016d95c: exact types for transcripts, staff replies and fixtures.

## Phase waittest — release log rows of two recipients are not lost (List 5857)  · status: done (on main 8ef48ad90c)
1. Cut (postmaster-waittest-r1 0b3db76c3a, main 8ef48ad90c): log_release_wait writes under one lock; the test gives each thread its own clock.
2. Second row (phase waittest2, postmaster-waittest2-r3 c2f9e3dc40) is on main d76c4ea928: each message log row is one os.write to an O_APPEND file with no lock and no time limit; a short write is completed and a broken row boundary repaired.

## Phase keylog — a shorter wait for the message lock (List 3153)  · status: second part done (on main 070f5cdcd1)
1. First part (row 1a, main adb7ff9518): the key file has one line for each key, and the tools can also read a file of changes. No tool writes that file yet.
2. Second part (postmaster-keylog-r10 963ea4d5a2): once each day the tool removes finished event keys that are more than 7 days old.
3. The content of three saved groups of Dec 15 is not known. Their records have no delivery stage. No message was lost without a notice after Dec 17.
4. The step that writes only the changed keys starts after one day of records shows no program from an older copy.
5. Third part (phase copysend, postmaster-copysend-r1 e91abc383b) is on main 0d337c35de: outside tests, each program uses the installed send program. The day of records started again at 14:07 +07 on Dec 23.

## Phase stopname — one name for a stopped run (List 5828)  · status: first part done (on main cd6087130d)
1. First part: the tools read the old and the new name, and write only the old name.
2. The second part writes only the new name. It starts when no program from before the first part runs.

## Phase l6077 — an urgent message waits seconds for a busy lock (List 6077)  · status: done (on main 0d337c35de)
1. Cut (postmaster-urgentfast-r2 63e391e408): an urgent message that meets a busy message lock is tried again in seconds. The text of KEPT gives the real release time.

## Phase l2965e — an end notice of a run arrives in time (List 2965)  · status: done (on main a804ee13ca)
1. Cut (phases l2965e and typekeys, postmaster-typekeys-r1 870c0f6521): the mailbox timer keeps the time of the ordinary retry and the time of the run result apart. A run result is tried again within one minute, also when an ordinary message waits in the same mailbox. A row that passed its notice deadline is due at once.
2. Measure on Dec 23 from 14:25 to 16:43 +07: 236 results, all arrived, median 7.4 s, longest 48.5 s.

## Phases testtypes and nighttypes3 — the type errors of the nightly check (List 5860)  · status: done (on main f0ca034394)
1. The two commits (8d44d7437a and 82ab0c614d) remove the 48 errors of the nightly result. No product behavior changes.

## Phase l6014 — a session hears that a result is late (List 6014)  · status: done (on main c13097efda)
1. The notifier tick (postmaster-lateresult-r2 f195ff773e) finds a detached run whose run program died. If the command still runs, the waiting session gets one message. If the command ended, the tick delivers the result.

## Phase l6131 — a hook test leaves no program behind (List 6131)  · status: done (on main c13097efda)
1. The shared message test fixture (postmaster-hookchild-r1 c0c0eb8f16) starts no detached sound program. That program wrote into the test folder during its removal and made the test fail.

## Phase unread4 — open points of kept and late messages (List 5985)  · status: done (on main 6d5e9735e8)
1. First part (postmaster-busynotice-r7 d83d250c40): a late notice that meets a busy lock goes to the mailbox of the sender. An absence notice uses the saved sender IDs to find its reader. A notice without a reachable sender goes to the holder of the message notices.
2. The type check of main 6d5e9735e8 finds no import cycle and no error in `scripts/message` and `staff.py`. No separate commit is necessary.

## Phase nowatcher — a notice for each message without a reader (List 6152)  · status: done (on main 183a45fd84)
1. An open pause file without a staff member, a late result in a pause transfer and a late message without a known sender each give one notice. If the holder of the message notices cannot get it, the holder of the unrouted alerts gets it.

## Phase timerstart — one retry timer for the waiting groups (List 5989)  · status: done (on main 183a45fd84)
1. Each start of the group retry makes a timer with its own name. Then it stops each other retry timer.

## Phase codexwarn — the uncertain-arrival warning survives a stop (List 5979)  · status: done (on main 183a45fd84)
1. The message row stays until its warning is saved.

## Phase relayacct — merge results after an account move (List 6204)  · status: done (on main e6196046cf)
1. A sender with no staff row sends with the current showrunners account. It does not use the account of its process.

## Phase sockworker — a send test leaves no release worker behind (List 6131)  · status: done (on main e6196046cf)
1. The change of List 2628 (5a057576e0) stops the shared send fixture from starting a detached release worker. The change of this unit is not used.

## Phase typezero — the message tool files have no type warnings (List 5860)  · status: done (on main 5f02b9e7de)
1. The files in `scripts/message` have no type errors and no type warnings. The behavior of the message tool stays the same.

## Phase samesession — a restart finds the messages that the session did not read (List 5855)  · status: done (on main 7f77c78d43)
1. A restart in the same conversation also searches for lost messages. Each search starts after the last search of that session.
2. Each recovered message has its date and a request to check that it still applies.
3. `send.py received NAME HH:MM` prints again a message that the calling session read.
4. First real proof: linus started a new conversation at 16:15 +07 on Dec 24. The 6 lost messages of Oct 31 to Nov 25 came back within 45 seconds.

## Phase lateresult — each failed try has a log row (List 5860)  · status: in the merge queue (postmaster-lateresult-r5 4497294cd9)
1. At its time limit, a release worker starts its successor while its own deliveries still run. The successor makes the retries.
2. Each delivery try without an arrival has a log row with its reason and its duration.

## Phase nighttypes4 — the type warnings of the nightly check (List 5860)  · status: in the merge queue (postmaster-nighttypes4-r1 d298a8fb5d)
1. The commit removes the 28 warnings of the nightly result. No behavior changes.

## Phase keyappend — a message writes only its changed keys (List 3153)  · status: in the merge queue (postmaster-keyappend-r3 66c0e7c29c)
1. For a large key file, each write adds one line to `keys.changes`. On a copy of the live file, the median write takes 3.5 ms. It took 64.2 ms before.
2. A damaged line stops no send. The next writer moves it to `keys.damaged`, and the next send gives one notice.

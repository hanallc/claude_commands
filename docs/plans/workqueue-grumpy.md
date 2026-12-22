# grumpy

> **Status: IMPLEMENTATION PLAN — phased, direct-ready.** Studio saves always work, and the old record families move into their List items (List 1103, List 2287, List 2304).

> **As-built disposition: amend** — `docs/as-built/review-links.md`, `docs/as-built/the-list.md`, `docs/as-built/for-you.md`, `docs/as-built/list-copy.md`, `docs/as-built/list-stop.md`

## Source

2026-12-22 16:47 +07

Read /home/natepiano/rust/hanadocs/showrunners/workqueue/brief-grumpy.md and do its steps in order.

## Delegation Context

- **Project:** the Studio console and the List tools of the `~/.claude` repository
- **Project started:** 2026-12-22T09:59:58.902+00:00
- **Stack:** Python 3.12 or newer, standard library HTTP server, JavaScript inside Python strings, zsh, Firefox for browser tests
- **Layout:**
  - `scripts/review_links/` — page server, pages, held saves
  - `scripts/production/` — List records, record families, gate
  - `scripts/list_stop/`, `scripts/list_copy/` — List stop and sealed copy
  - `scripts/alerts/`, `scripts/message/` — alert table and the notifier
  - `config/` — settings; `docs/as-built/` — as-built text
- **Key files:**
  - `scripts/review_links/serve.py` — page server and all routes
  - `scripts/review_links/send_hold.py` — `Holds`, the one store of held saves (folder `.review-link-holds`)
  - `scripts/review_links/page_frame.py` — `HELD_SEND_SCRIPT`, `PAGE_SAVE_SCRIPT`, `SAVE_TIMEOUT_SCRIPT`, `ACTION_STATUS_SCRIPT`
  - `scripts/review_links/list_page.py`, `review_page.py`, `change_page.py`, `new_item_dialog.py`, `for_you_page.py`, `org_chart.py` — pages and their save actions
  - `scripts/review_links/console.py` — the outer console frame
  - `scripts/production/the_list.py`, `list_records.py` — List writes and record fields
  - Design of the saves: `/home/natepiano/rust/hanadocs/showrunners/sdlc-studio-save-design.md`
  - Contract of the question move: `/home/natepiano/rust/hanadocs/showrunners/sdlc-question-move-contract.md`
  - Function table of the Review page: `/home/natepiano/.local/share/review-links/89b17b/plan.md`
- **Test lanes:** none. Each `test_*.py` file is beside its code.
- **Build:** none. basedpyright must report zero errors and zero warnings in each changed Python file.
- **Test:** one named test: `./scripts/lib/py -m unittest scripts.<folder>.<module>.<Class>.<test>` from the repository root. A changed test file or the full test: `env HERDR_BIN=/nonexistent/herdr ./scripts/lib/py ./scripts/production/gate.py --checkout . --tests-only`, with `--module <module>` for one file. The director starts file and full runs through the build queue, one at a time.
- **Lint:** basedpyright on each changed Python file. No `--types-only` run for a tip (nate, Nov 19 and Dec 19).
- **Invariants:**
  - nate, Dec 22: "saves always work or the system is completely down. i should never see this message."
  - The model switch stays off on the real List. A proof writes only to a fresh sealed copy. No new check, guard or refusal without nate's yes. (`unit-rules.md`, Limits)
  - New code goes into a new module. A shared file gets only the connection. (`unit-rules.md`, Files and merges)
  - In `list_page.py`, change only the save path of the page script and the actions of the family that moves. A new field in `list_records.py` goes to workqueue first. (`split.md`, shared files)
  - Undo and the address check of the server stay as they are. (save design, "What stays")
  - No file-level type ignore and no `Any`. All prose uses Simplified Technical English. The page uses nate's words "change" and "item", and each time has its zone.
  - Each commit has a `Change-Review:` line and `Change-Review-Item: L1103`. A new config key is named in the checkpoint notice.
  - natedev gets no system change until nate is home. (nate via bob, Dec 15)
- **Merges (`unit-rules.md`, `split.md`):** each row below is one merge. workqueue gets each commit; simone gives the go on the exact commit.
  1. Phase 1, alone.
  2. Phase 2.
  3. Phase 3, alone. It changes `the_list.py`, which sleepy also changes (step 22A).
  4. Phases 4 and 5, with view 1. Main must be correct with this merge alone.
  5. Phases 6 to 8. Main must be correct with this merge alone.
  6. Phases 9 and 10: the console that is down, with view 2. This merge does not hold merge 5 or Phase 11.
  7. Phase 11.
  8. Phases 12 and 13, after Phase 11 and step 13 are on main. Their work starts now on a parallel branch from `2033101e4e`, which does not change this plan.
  9. Phases 14, 15, 16 and 17: one merge for each family, each after the release of the family before it.
  10. Phase 18, after the last family release. Then Phase 19. Then Phase 20, after step 34B.
- **List stops (operations, not phases):** one stop for each family, in the order questions, investigations, proposals, efficiency lines, changes. A stop starts only when nate is here and workqueue says so. simone reads the report and says "release" or "restore".

## Phases

### Phase 1 — The sealed copy holds the workqueue production document  · status: done

#### As-built

`config/list_copy.conf` has the row `store.document_workqueue=~/.claude/docs/plans/workqueue-production-live.md` after `store.document_studio`. A sealed copy holds the production document of workqueue at its path.

**Files:**
- `config/list_copy.conf` — the document row

### Phase 2 — The page server gives its loaded revision  · status: done

#### As-built

`loaded_revision.read(checkout: Path, started_ns: int) -> LoadedRevision` reads the commit of the checkout one time, when `serve.py` is imported and before the server accepts a request. `serve.py` keeps it as `LOADED_REVISION`. A restart starts a new process image, so it reads the commit again.

The read-only GET path `/console/loaded-revision` gives JSON with these fields:

- `revision`: the full commit, or `null`
- `reason`: empty, or the cause when `revision` is `null`
- `started`: the start time of the process, ISO 8601 with its zone
- `files_changed`: true when a loaded module file differs from its stamp at load

A Git failure gives `null` and a reason, and the server continues. `first_changed_module(stamps, recorded)` decides `files_changed`, and the restart check of the server uses the same function. The path uses the address check of the other GET paths.

**Files:**
- `scripts/review_links/loaded_revision.py` — `GitFailure`, `LoadedRevision`, `read`
- `scripts/review_links/serve.py` — `LOADED_REVISION`, `ModuleStamp`, `first_changed_module`, the route
- `scripts/review_links/test_loaded_revision.py` — tests
- `docs/as-built/review-links.md` — the path and its fields

**Binds later work:** `/console/loaded-revision` gives the commit that the process loaded, not the present commit of the checkout.

**Gotchas:** The Git call has a 5 second limit and uses `checkout_git_environment()`, so `GIT_DIR` in the environment does not change the repository.

### Phase 3 — Each held action has a receipt  · status: done

**Depends on:** Phase 2

#### Work Order

**Goal:** The server can tell from the records if it already did a request, for each action that a page can save.

**Spec:** Rule 4 of the save design: "The request file stays until the action is recorded as done. After a restart, the server checks the request id in the record, then completes the action." A repeat is safe only with a receipt for each action. This phase adds the receipts and changes no visible behavior.

1. Make a new module `scripts/review_links/save_receipts.py`. It answers one question for a stored request: `Done` (with its response), `NotDone`, or `Partly` (the record changed, and a later step such as the message is missing).
2. List every action of `HELD_SEND_PATHS`, `QUEUE_MOVE_PATH`, the Go and No answers (`go_post` `serve.py:5653`, `go_no_post` 5710), and the List actions (`_list_action` 5420). For each one, name the record that holds its request id today. Put this table in `docs/as-built/review-links.md`.
3. Use a receipt that exists. Examples: `PageFeedback.request`, the Go ledger, `ReviewSaveAttempts`, the New item request.
4. Queue moves have no receipt today: `org_chart.save` (`org_chart.py:341`) for `queue-move`, `queue-top` and `queue-bottom`. Write the order first and the request id last, with the receipt form of the List store ("List request receipt: ", `list_records.py`). Do not add a record field. If a field is necessary, stop and tell workqueue. A move, a top priority, a tag or a setting sets a value, so a repeat gives the same value while no later request ran. Phase 4 point 4 keeps that order, and these actions need no more proof than the present value.
5. `queue-start` changes the item first and saves the feedback second. A repeat after the first write must complete the feedback and must not start the item again.
6. The save of an item and its owner message are two steps (steps 19 and 20 of sdlc). If the program stops between them, the message is lost today. Give `Partly` for this state of each action that sends an owner message. Phase 4 completes the message.

**Files:**
- `scripts/review_links/save_receipts.py` — new: the receipt check
- `scripts/review_links/org_chart.py` — the request id goes with each queue action
- `scripts/production/the_list.py` — `move_before` and `queue_item` accept a request id and save its receipt
- `scripts/review_links/test_save_receipts.py`, `scripts/review_links/test_org_chart.py` — tests
- `docs/as-built/review-links.md` — the receipt table

**Workers:** 2 writers
- `impl` — `save_receipts.py`, `test_save_receipts.py`, the as-built text; hub: none
- `test` — opens as impl: `org_chart.py`, `the_list.py`, `test_org_chart.py`

**State:** request receipts in the List records

**Constraints from prior phases:** none

**Acceptance gate:** For each action in the table, a test applies the same request two times and finds one result. For `queue-start`, a test stops between the two writes and repeats. The changed test files pass.

### Phase 4 — The server stores the words first  · status: todo

**Depends on:** Phase 3

#### Work Order

**Goal:** The server answers "saved" after the request is on the disk, and a server stop loses no request.

**Spec:** Rules 1, 2, 4 and 10 of the save design, verbatim:

> 1. **The server stores first.** A save writes the request id, the item, the action and the words to disk before any check of the text or the item. The server answers "saved" only after the file and its folder are synced to the disk. This stops ways 1, 2, 9 and 10.
> 2. **The action follows.** The server applies each stored request in order, once for each request id. A List stop delays only this part.
> 4. **A restart loses nothing.** The request file stays until the action is recorded as done. After a restart, the server checks the request id in the record, then completes the action. This stops way 4.
> 10. **Each case leaves a record.** The server records each stored request, its result and each time that rule 3 applied. The page reports each delay after it connects again.

1. The store is `send_hold.Holds` with the folder `.review-link-holds` (agreed with code-off, Dec 22). Do not make a second store.
2. `hold_post` (`serve.py:6095`) stores the request before `validate_list`, the scheduled item check and each other check of the text or the item. The address check, the page token check and the size limit stay before the store. A stale token from another server start does not occur (`38bfb5d2af`).
3. `_send` (`send_hold.py`) writes `REPLAY_GUARD_RESPONSE` over the request before the replay today. Replace this. Write a new state `applying` that keeps the path, headers, body, request id and due time. Write the result only after the action is recorded.
4. `recover()` reads each `applying` file, asks `save_receipts` (Phase 3), and then gives the saved result, completes the missing part, or applies the action. The missing part includes the owner message of steps 19 and 20 of sdlc. It is sent one time. `recover()` makes one attempt for every `applying` file before the server applies any other request of the same group (List paths, or `OTHER_POST_PATHS`): some receipts are the present value, and a later request must not run before the repeat. A request that still fails holds only its own item, and a List stop does not hold the paths outside the List. `MAY_HAVE_LEFT` and `HoldReplayInterrupted` have no use after this. Remove them. A file of the old guard form can exist at the first start: read it as today.
5. Order: requests of one item apply in the order of their due times. `_drain_list` keeps its order after a List stop. A path in `OTHER_POST_PATHS` takes no List admission.
6. The same request id with other words: keep the first request and store the other words as a second request with a derived id. Both sets of words are kept.
7. A result stays until the page confirms that it has it. A result that no page confirms stays for `save.result_keep_days` (new key in `config/review_links.conf`, value 30). It replaces `RESULT_KEEP_SECONDS`.
8. A request during a server restart (`HoldsStopped`) is stored, and the new process applies it. The answer "The console is restarting. Send again." is not used.
9. Write one line for each request to a record file in the server store folder: time with zone, request id, item, action, state (stored, applied, kept by rule 3, undone), and delay in seconds. Do not write the words or the page token.
10. A failed write of the request file gives status 503 with the code `console_down`. Phase 9 uses this code.
11. Three commands save an item and then send its owner messages, so a stop between the two loses the messages. The facts are gaps B, C and D of `/home/natepiano/rust/hanadocs/showrunners/workqueue/lost-owner-messages.md`. Gap A belongs to sneezy.
    - B: `the_list.py add` loses "You are the producer of item N", the producer name to the item owner, and "Start L<n>". The message "Start L<n>" comes with step 20 of sdlc (`17e9ce2c35`), which is not on main on Dec 22. Include it when step 20 is on main.
    - C: `the_list.py update` with a new producer loses the first two messages of B. A repeat finds no change and sends nothing.
    - D: `new_item.py` loses the assignment messages of a Scheduled item (`_save_scheduled`). The page form is safe.
12. For each of the three, use the pattern of `deliver_start_notice`: save each message as `PageFeedback` in the same write as the item, send it with its request as the key, then mark it sent. `list_page.recover_pending` sends each unsent message again at the server start. Keep the words, the recipients and the urgent mark of today. Add only new values of `PageFeedback.action`, and no record field. Show no entry for these messages to nate that he does not see today.

**Files:**
- `scripts/production/the_list.py`, `scripts/production/list_records.py`, `scripts/review_links/new_item.py` — the saved messages of `add`, `update` and a Scheduled item
- `scripts/review_links/list_page.py` — `recover_pending` sends them again
- `scripts/production/test_assignment_messages.py` — new: tests of gaps B, C and D
- `scripts/review_links/send_hold.py` — states, store, recovery, result time, and the receipt types `Done`, `NotDone`, `Partly`
- `scripts/review_links/save_receipts.py` — uses the receipt types of `send_hold.py`
- `scripts/review_links/save_log.py` — new: the record of each request
- `scripts/review_links/serve.py` — `hold_post`, `save_for_list_release`, `hold_admission_refusal`, `hold_result`, `held_response`, start recovery
- `config/review_links.conf`, `scripts/review_links/test_review_links_conf.py` — the new key
- `scripts/review_links/images.py`, `review_page.py`, `test_images.py`, `test_serve_studio.py`, `review_links_test_support.py` — remove the uses of `MAY_HAVE_LEFT` and the old guard names
- `scripts/review_links/test_send_hold.py`, `scripts/review_links/test_serve_actions.py` — tests
- `docs/as-built/review-links.md` — the states of a stored request

**Workers:** 3 writers
- `impl` — `send_hold.py`, `save_log.py`, `test_send_hold.py`, config and its test; hub: `send_hold.py`
- `test` — opens as impl after Phase 3 is in the tree: `serve.py`, `save_receipts.py`, `images.py`, `review_page.py`, their tests, `test_serve_actions.py`, the as-built text; removes the text alias `MAY_HAVE_LEFT` last
- `impl2` — points 11 and 12: `the_list.py`, `list_records.py`, `new_item.py`, `list_page.py`, `test_assignment_messages.py`

**State:** request files, result files, the save record, and the assignment messages in the List records

**Constraints from prior phases:** `save_receipts` gives `Done`, `NotDone` or `Partly` for each action.

**Acceptance gate:** A test ends the server with SIGKILL at each step: after the store, in `applying`, after the List write, before the message, and before the result write. After each restart, each set of words is present once and each action is done once. Tests cover ways 1, 2, 4, 9 and 10, an old guard file, an Undo before the action, and a queue move that stops before its receipt while a second move waits: the second move is last. For each of gaps B, C and D, a test stops the command after the save, runs the start recovery two times, and finds each message sent one time. The changed test files pass.

### Phase 5 — An action that no longer fits keeps its words  · status: todo

**Depends on:** Phase 4

#### Work Order

**Goal:** nate sees his words and the reason when an action was not applied, and the producer gets the words.

**Spec:** Rule 3 of the save design, verbatim:

> 3. **An action that no longer fits keeps its words.** Examples: the item is closed, or the question changed. The words go into the conversation of the item as nate's message, and to its producer, with the button that nate pressed. The server does not perform the old action. An old Go never approves a changed ask. The item shows nate that the action was not applied, and why, beside his words. A changed ask stays open for him.

1. Make a new module `scripts/review_links/unapplied_saves.py`. When an apply raises the "no longer fits" kind of refusal, it saves the words as nate's message on the item and sends them to its producer. The message names the button. It uses the request id, so a repeat makes one message.
2. The refusals of this kind today include `list_page.save_go` ("This ask is no longer open.", 5126), `save_go_no` ("This request is no longer open.", 5181), and the checks at `list_page.py` 1274, 2830, 4697 and `the_list.py` 493, 532, 5070, 5455. The line numbers of the design are older than main. Find each site by its text. Give these refusals one exception type. Do not decide by the text of an error.
3. A disk error, a busy lock or an unreadable setting is not of this kind. The request stays stored and the server applies it again later (way 6). The time between tries is `save.retry_seconds` (new key, value 5).
4. A Go stores the identity of the ask that nate saw. The apply compares it with the present ask. A difference is of this kind, also when an ask is open.
5. Save what the item shows in the server store folder, one file for each item: action, time, reason, time of the change, words. The next answer of nate on the present ask removes it. This makes no new record field.
6. View 1, approved by nate on Dec 22 at 15:34 +07: http://100.103.14.30:8765/images/3d1c3011ff1c/image.png. In the row of "STOPS WORK NOW", below "The change needs your Go.", show a note with an amber bar at its left: "**Your Go at 09:20 was not applied.** The request changed at 09:19: it now includes the new alert. You wrote: “Also add the free space of the Mac.”" The pill "Waiting for your Go", the wait time, the buttons Go and No, and "Ask a question" stay in the row. Show the same note in the item. Each time follows the rule of the page for the zone.
7. The reason text comes from the ask data: the time of the change, and the words that the producer gave for the change if they exist. Without such words, the note says only "The request changed at <time>."
8. A closed item with no open ask shows the note in its conversation.

**Files:**
- `scripts/review_links/unapplied_saves.py` — new: keep, show, remove
- `scripts/review_links/list_page.py` — the exception type in the save path, the note in the item
- `scripts/production/the_list.py` — the exception type at its refusals
- `scripts/review_links/for_you_page.py` — the note in the row
- `scripts/review_links/serve.py` — the connection at the apply
- `scripts/review_links/test_unapplied_saves.py`, `scripts/review_links/test_for_you_page.py` — tests

**Workers:** 2 writers
- `impl` — `unapplied_saves.py`, `the_list.py`, `list_page.py`, `serve.py`, `test_unapplied_saves.py`; hub: `serve.py`
- `test` — opens as impl: `for_you_page.py`, `test_for_you_page.py`, a Firefox picture of the row for the check against the approved picture

**State:** one note file for each item, one message on the item

**Constraints from prior phases:** Stored requests have the state `applying` until their result is recorded. The save record has a state for rule 3.

**Acceptance gate:** Tests cover a closed item, a changed question, a changed ask with a Go, a repeat of the same request, and a disk error that applies later. No test finds a performed old action. The picture of the row agrees with the approved picture in words and layout. The changed test files pass.

### Phase 6 — The browser keeps the words until the server has them  · status: todo

**Depends on:** Phase 5

#### Work Order

**Goal:** A page sleep, reload or lost answer loses no words, and nate sees no "Not saved" text.

**Spec:** Rules 6 and 8 of the save design, verbatim:

> 6. **The page keeps the words until the server has them.** The browser stores them, sends the same request id again until the server confirms, and continues after a sleep or a reload. A result has no 10 minute limit. This stops ways 5 and 8.
> 8. **The boxes prevent a bad input.** A button is off while a required box is blank. Long text is stored in full. A new item gets a short title from its words, by the rule of List 5902.

1. Put the script in a new module `scripts/review_links/save_outbox.py`. `heldFetch` (`HELD_SEND_SCRIPT`, `page_frame.py`) uses it. Keep the Undo display and its times.
2. Before the first send, store the request id, path, body, item name, button name and time in `localStorage`. Remove the entry after the server confirms its result, or after an Undo.
3. Send again after 1, 2, 5, 10 and then each 15 seconds, on `online`, on `pageshow`, and when the page becomes visible. There is no last try. `RETRY_LIMIT_MS` and the limit of 30 failures have no use after this. Two tabs can send the same id; the server applies it once.
4. After a reload, the outer console frame sends all entries that remain, also when their page is not open.
5. These calls post without the store today. Move each call that carries words or an answer to it: `list_page.py` 7379, 9293, 9949, 10368, 10882, 12247; `for_you_page.py` 537; `new_item_dialog.py` 2384; `review_page.py` 4188, 4655. A call that must not wait for Undo uses a zero wait time.
6. Settings, Alerts, Accounts and `pause_actions.py` 132 change a setting and carry no words for an item. They use the same store with the present value check of the server.
7. Remove the display of "Not saved", "No answer in N s. The save can still finish." and the save report store `console-page-save-reports` where the outbox covers the call. The texts are in `page_frame.py`, `list_page.py`, `review_page.py`, `change_page.py`, `images.py`, `settings_page.py`, `alerts_page.py` and `accounts_page.py`. While an entry waits, show the present display of a pressed action that is sent, with the words and no error text. Do not show "saved" before the server confirms (rule 1). Add no new word (workqueue, Dec 22).
8. The page reports the delay of each entry after the send succeeds. The server adds it to the save record.
9. A button is off while its required box is blank. No page limits the length of typed words. The title rule of List 5902 is on main; prove it with a title source of 319 characters.
10. If `localStorage` is full or not available, send at once and keep the words in the box until the server confirms.

**Files:**
- `scripts/review_links/save_outbox.py` — new: the browser store and the sends
- `scripts/review_links/page_frame.py` — the connection and the removed texts
- `scripts/review_links/console.py` — the send of remaining entries
- `scripts/review_links/list_page.py`, `review_page.py`, `change_page.py`, `new_item_dialog.py`, `for_you_page.py`, `images.py`, `settings_page.py`, `alerts_page.py`, `accounts_page.py`, `pause_actions.py` — the calls and the removed texts
- `scripts/review_links/test_save_outbox.py` — new Firefox tests
- `scripts/review_links/test_page_save_report.py`, `scripts/review_links/test_page_frame.py` — changed cases

**Workers:** 2 writers
- `impl` — `save_outbox.py`, `page_frame.py`, `console.py`, `test_save_outbox.py`, `test_page_frame.py`, `test_page_save_report.py`; hub: `page_frame.py`
- `test` — opens as impl: the page files

**State:** browser entries in `localStorage`

**Constraints from prior phases:** The server stores first, keeps each result until a page confirms it, and never applies one request id two times. An action that no longer fits gives a success answer.

**Acceptance gate:** Firefox tests cover a lost request, a lost answer, a reload, a closed page, a server that is down for a longer time than the old limit, two tabs, and an Undo. In each case the words are present once. A test reads the scripts of all pages and finds no "Not saved" text for a stored call. The changed test files pass.

### Phase 7 — Pictures do not stop the words  · status: todo

**Depends on:** Phase 6

#### Work Order

**Goal:** A picture that fails never delays or loses the words that are with it.

**Spec:** Rule 7 of the save design, verbatim:

> 7. **Pictures are separate.** The words are stored even if a picture is not. The browser sends the picture again. A picture that cannot be read is named in the message to the producer. This stops way 7.

1. The outbox stores pictures in IndexedDB, with the request id and the picture number. The words request names the pictures that belong to it.
2. The server stores the words and answers. The browser sends each picture with its own id until the server confirms.
3. The action does not wait for pictures. When a picture arrives later, the server adds it to the same message or item once.
4. A picture that the server cannot read, or that has a refused type or size, gets a line with its name and the reason in the message to the producer. nate sees his words as saved.
5. The refusals today are in `pasted_image.py` 291, `images.py` 1353, 1572, 1640 and `serve.py` 3579 to 3595. The line numbers are of an older main.

**Files:**
- `scripts/review_links/save_outbox.py` — the picture store and sends
- `scripts/review_links/picture_saves.py` — new: receive, join, name a bad picture
- `scripts/review_links/pasted_image.py`, `images.py`, `new_item_dialog.py` — use the separate send
- `scripts/review_links/serve.py` — the route
- `scripts/review_links/test_picture_saves.py`, `scripts/review_links/test_pasted_image.py` — tests

**Workers:** 2 writers
- `impl` — `picture_saves.py`, `serve.py`, `pasted_image.py`, `images.py`, `test_picture_saves.py`; hub: `serve.py`
- `test` — opens as impl: `save_outbox.py`, `new_item_dialog.py`, `test_pasted_image.py`

**State:** stored pictures, browser pictures in IndexedDB

**Constraints from prior phases:** `save_outbox.py` owns the browser entries and their repeat times. The server keeps each result until a page confirms it.

**Acceptance gate:** Tests cover an unreadable picture, a refused size, a lost picture request, a server stop between words and picture, and a repeat of the picture. The words are present once and at once. The changed test files pass.

### Phase 8 — The last false save errors  · status: todo

**Depends on:** Phase 7

#### Work Order

**Goal:** A confirmed message, a new List stop token and a server start give no false error, and the full save proof passes.

**Spec:**

1. **A lost delivery result.** The message of a review goes out, but the disk refuses the write of the delivery result. The page then shows a false "Review save failed" alert, and the alert stays after a restart. Commit `50c7997465` repairs this in `change_page.deliver_with_outcome` and `ReviewSaveAttempts` (`serve.py:1287`). Take its behavior and its test: a confirmed send stays confirmed, the saved intent stays, and the recovery clears the failure.
2. **A stale New item token in a List stop.** Take the commit `d1a8970a24` (`serve.py` +3, `test_serve_studio.py` +26). It gives the code `stale_token`. Do not merge its branch: its parent is an old 5B tip.
3. **Server start.** A page that opens before the first Review build waits and then opens by itself. `ReviewSnapshotCache.get` (`review_page.py`, near 2025) waits 15 s, and then the Review route in `serve.py` answers 503. The first build took more than 15 s at 16 of 172 starts; the maximum was 58 s. While the first build runs, answer with a page that loads the same address again each 2 s. Use the loading view of the console frame if it has one. If it has none, make one dark desktop picture and send its path to workqueue; build this view after simone's look. The rest of the phase does not wait. A JSON or body request gets the code `starting`, and its script tries again. A build that failed gives its present error.
4. **Full proof.** Add `scripts/review_links/save_proof.py`. It runs on a sealed copy and does each way 1 to 10 of the design once.

**Files:**
- `scripts/review_links/change_page.py`, `scripts/review_links/serve.py` — points 1 to 3
- `scripts/review_links/review_page.py` — a separate result for "the first build runs"
- `scripts/review_links/page_frame.py` — the retry for `starting`
- `scripts/review_links/save_proof.py` — new: the proof on a sealed copy
- `scripts/review_links/test_serve.py`, `scripts/review_links/test_serve_studio.py`, `scripts/review_links/test_review_page_snapshots.py` — tests
- `docs/as-built/review-links.md` — the ten rules as they are built

**Workers:** 2 writers
- `impl` — `serve.py`, `change_page.py`, `review_page.py`, `page_frame.py` and the three test files; hub: `serve.py`
- `test` — opens as impl: `save_proof.py`, the as-built text

**State:** delivery results

**Constraints from prior phases:** The ten rules except rule 9 are built. Phase 4 has the SIGKILL points. Phase 5 has the note. Phase 7 has the separate pictures.

**Acceptance gate:** The tests of points 1 to 3 pass. `save_proof.py` on a fresh sealed copy shows PASS for each way 1 to 10, and each set of words is present once. The full test passes on the tip with main merged.

### Phase 9 — The page of a console that is down  · status: todo

**Depends on:** Phase 6

#### Work Order

**Goal:** When the console is down, nate sees one page that keeps his last press and opens again by itself.

**Spec:** Rule 9 of the save design, verbatim:

> 9. **The only visible failure is a console that is down.** If the server does not answer or cannot write to its disk, the whole page shows one line that the console is down. The box keeps the words. The page sends them when the console returns. builds gets an alert at once.

View 2, approved by nate on Dec 22 at 15:35 +07: http://100.103.14.30:8765/images/3fce61604f9a/image.png. It fills the page of the console frame and has these parts:

- Title: "The Studio"
- "The console is down since 12:41 +07"
- "You do not need to do anything. This page opens again by itself."
- Repair: "**builds** gets an alert at once and repairs it."
- Your last press: "**Go** on “Show the disk page and its new alert”, with your words, at 12:41 +07. This browser keeps it and sends it when the console is back."
- Still down at 12:56 +07: "Ask in the **builds** tab in Herdr. That tab works without the console."

1. Put the view in a new module `scripts/review_links/console_down.py`. `console.py` loads it with the frame, so it needs no server when it shows. It replaces the use of `#page-unavailable` (`console.py:1237`) for this cause.
2. Add the GET path `/console/health`. It writes and syncs one small fixed file in the hold folder, then answers 200. A failed write answers 503 with the code `console_down`.
3. Show the view when no answer, or the code `console_down`, continues for `console_down.after_seconds` (new key, value 10). A normal server restart keeps its socket, so its requests wait and do not show the view.
4. While the view shows, read `/console/health` each `frame_retry_seconds`. After an answer 200, send the stored entries and then show the page as it was, with its boxes and position.
5. The time after "Still down at" is the down time plus `console_down.ask_minutes` (new key, value 15). The value 15 is a choice of code-on, not of nate.
6. "Your last press" comes from the browser store: button name, item name, words or not, time. With no stored entry, leave this part out.
7. Limit: the view can show only in a tab that loaded the console before. A new tab gets the error page of the browser, because the server gives no page then.

**Files:**
- `scripts/review_links/console_down.py` — new: the view and its script
- `scripts/review_links/console.py` — the connection
- `scripts/review_links/serve.py` — `/console/health`
- `config/review_links.conf`, `scripts/review_links/test_review_links_conf.py` — the two keys
- `scripts/review_links/test_console_down.py` — new Firefox tests

**Workers:** 2 writers
- `impl` — `console_down.py`, `console.py`, `test_console_down.py`; hub: `console.py`
- `test` — opens as impl: `serve.py`, config and its test, a picture of the view for the check against the approved picture

**State:** one health file in the hold folder

**Constraints from prior phases:** `save_outbox.py` holds the entries with item name, button name and time. The code `console_down` exists for a failed request write.

**Acceptance gate:** Firefox tests cover a stopped server, a disk that refuses writes, a short restart with no view, and the return with a stored Go that applies once. The picture agrees with the approved picture in words and layout. The changed test files pass.

### Phase 10 — builds gets an alert when the console is down  · status: todo

**Depends on:** Phase 9

#### Work Order

**Goal:** A program outside the page server tells builds that the console is down.

**Spec:** nate's approval of view 2 includes this alert.

1. Add `scripts/review_links/console_watch.py`. It reads `/console/health` with a short timeout, keeps one state file, and exits.
2. The notifier tick starts it. `session-notifier.timer` runs `scripts/message/notifier.sh tick` each 15 s, so no system change is necessary. A notifier job has a shortest interval of one minute, so call the watch directly in `cmd_tick`, in the background, only on the machine that runs the page server. Read the name of that machine from the config. Do not write a host name in the code (workqueue, Dec 22). It must not hold the tick lock or delay the tick.
3. The console is down when the reads fail for `console_down.alert_after_seconds` (new key, value 30). Then send one alert with `--urgent` to the receiver in `console_down.alert_recipient` (new key, value `builds`). One outage gives one alert. A failed send stays in the state file, and the next tick sends it again.
4. The text names the time with its zone, the cause (no answer, or the disk refuses writes), and the state of `review-links.service`. When the console returns, the state clears with no message.
5. Add the row to `scripts/alerts/registry.py` with the next free number: name "Console down", cause "The console does not answer or cannot save", recipient builds, repeat once for each outage, clears when the console answers.

**Files:**
- `scripts/review_links/console_watch.py` — new: the watch
- `scripts/message/notifier.sh` — the start in `cmd_tick`
- `scripts/alerts/registry.py` — the alert row
- `config/review_links.conf`, `scripts/review_links/test_review_links_conf.py` — the two keys
- `scripts/review_links/test_console_watch.py` — new tests
- `docs/as-built/review-links.md`, `docs/as-built/session-notifier.md` — the watch

**Workers:** 2 writers
- `impl` — `console_watch.py`, `test_console_watch.py`, config and its test
- `test` — opens as impl: `notifier.sh`, `registry.py`, the as-built text

**State:** one state file of the watch

**Constraints from prior phases:** `/console/health` answers 200, or 503 with `console_down`. The view says "builds gets an alert at once".

**Acceptance gate:** Tests with a fake server and a fake send cover one outage, a short restart with no alert, a failed send, a return, and a second outage. The tick returns before a slow read ends. The alert tests and the notifier tests pass.

### Phase 11 — For you carries the last Review actions  · status: todo

**Depends on:** Phase 8

#### Work Order

**Goal:** For you shows all that nate needs for a command or a rebuild, so the Review page is not necessary for actions.

**Spec:** List 2287, Phase 2, functions 1 and 22 of its table. Use the existing Clear action. Carry over only the parts that For you does not show today: command context, rebuild history or links, requester detail, completion and evidence. The Review card is in `review_page.py` (near 1852). For you shows the command and the requester (`for_you_page.py`, near 105) and records Done on Clear (`for_you.py`, near 429). First compare a regular card and a rebuild card on a sealed copy and list the missing parts. Then add only those parts. Do not copy code: move a shared builder to one place. If the result shows a new thing to nate, send one dark desktop picture to workqueue before the merge.

**Files:**
- `scripts/review_links/for_you_page.py` — the missing parts
- `scripts/review_links/for_you.py` — completion and evidence data
- `scripts/review_links/test_for_you_page.py`, `scripts/review_links/test_serve.py` — tests
- `docs/as-built/for-you.md` — the card parts

**Workers:** 1 writer. The page and its data change together.
- `impl` — all files

**State:** none

**Constraints from prior phases:** Each Clear goes through the browser store and has a receipt. List 5907 is on main and set the present rows of `for_you_page.py`.

**Acceptance gate:** On a sealed copy, a regular card and a rebuild card show each part of the Review card, and Clear completes each one once. The changed test files pass.

### Phase 12 — Shared routes for a moved family  · status: todo

**Depends on:** Phase 11 and step 13 on main, for the merge only

#### Work Order

**Goal:** One setting for each family decides if an old key opens the old record or the List item.

**Spec:** Step 14A. The code exists on `code-on-wq14a` at `2033101e4e` (`59e5079ed1` step 13, `d7241dbca5` 14A). Merge main into it before the first test. Where the branch and main differ in step 13 code, main is correct.

1. `family_routes.family_of(key)` and `is_moved(key)` read the setting of the family for each request. The settings are `source` and `moved` in `.routes.json` of the List folder (`list_settings.Family`, `Route`).
2. An old Review form of a moved record: nate's words must not get an error. The stored request goes through rule 3 (Phase 5): the words go to the item. The branch refuses this form with a text that names the item. Replace the refusal for a request that carries words.
3. An interrupted request of a moved family recovers through the same route.
4. The backup of the List stop must hold `.routes.json` and give it back. `scripts/list_stop/test_list_stop.py` (near line 289) names this path. Prove it with a real backup and restore of a moved route. Change `backup.py` only if that proof fails.

**Files:**
- `scripts/review_links/family_routes.py`, `scripts/review_links/test_family_routes.py` — the family of a key
- `scripts/production/list_settings.py` — the route setting
- `scripts/production/obsolete_records.py`, `scripts/review_links/item_links.py` — the old key map
- `scripts/review_links/serve.py`, `review_page.py`, `review_items.py`, `review_actions.py`, `list_page.py`, `decision_items.py` — the connection
- `scripts/list_stop/test_list_stop.py` — the backup and restore of `.routes.json`; `scripts/list_stop/backup.py` only if the proof fails
- `scripts/production/test_obsolete_records.py`, `scripts/production/test_list_format.py`, `scripts/review_links/test_serve_studio.py` — tests

**Workers:** 2 writers
- `impl` — `serve.py`, the `review_links` files and their tests; hub: `serve.py`
- `test` — opens as impl: the `production` and `list_stop` files and their tests

**State:** `.routes.json`

**Constraints from prior phases:** An action that no longer fits keeps its words (`unapplied_saves.py`). Each action has a receipt.

**Acceptance gate:** Tests cover each family with each route value, an unknown key, an old form with words, and an interrupted request. With each route at `source`, no page changes. The changed test files pass.

### Phase 13 — The question move is proved  · status: todo

**Depends on:** Phase 12

#### Work Order

**Goal:** The tool moves the questions in a sealed copy, recovers from a stop, and restores the old data.

**Spec:** Step 14B. The code is in `d90a41edd6` and `2033101e4e`. The contract is `sdlc-question-move-contract.md`.

1. Run `scripts/production/family_move_proof.py questions` with `scripts/list_copy/list_copy.py run`. It covers an interrupted move, the recovery, the full move and the FAIL cases of the check.
2. Find why `plan questions` counts 917 old files and the contract counts 914. Correct the tool or the contract. Then correct the count in the text that is wrong.
3. Write unit tests for `family_move.py`, `answer_sources.moved_question` and `the_list.save_moved_history`.
4. Write one test for each writer in section 6 of the contract, with the route at `moved`. The write goes to the item, or the function finds no open question. No old file changes.
5. `the_list.save_moved_history` does not change the state, type, owner, queue place, marks or updated time of an item. It sends no message.
6. An old file saves its first time with no zone. `moved_question` reads it in the zone of its first log entry. Keep this and test it.
7. Describe the move tool in `docs/as-built/the-list.md`.

**Files:**
- `scripts/production/family_move.py`, `family_move_proof.py`, `the_list.py`, `update_registration.py`, `investigation.py`, `scripts/review_links/answer_sources.py` — repairs that the proof shows
- `scripts/production/test_family_move.py` — new: tool and history tests
- `scripts/production/test_question_writers_moved.py` — new: the writer tests
- `scripts/review_links/test_answer_sources.py` — the record read
- `docs/as-built/the-list.md` — the move tool

**Workers:** 2 writers
- `impl` — `family_move.py`, `family_move_proof.py`, `answer_sources.py`, `test_family_move.py`, `test_answer_sources.py`, the as-built text
- `test` — opens as impl: `update_registration.py`, `the_list.py`, `investigation.py`, `test_question_writers_moved.py`

**State:** `family-moves/questions.json`, item history, `.routes.json`

**Constraints from prior phases:** `is_moved` reads the route for each request. The sealed copy holds the workqueue document. The server gives its loaded revision, which the handover facts of a release use.

**Acceptance gate:** The proof exits 0 on a fresh sealed copy. The count difference has a stated cause. Each writer of section 6 has a passing test. The full test passes on the tip with main merged.

### Phase 14 — The investigations move  · status: todo

**Depends on:** Phase 13 and the release of the questions

#### Work Order

**Goal:** The tool can move the investigations, and Studio does each action of an investigation.

**Spec:** Step 14C, with functions 1 to 7 and 21 of the List 2287 table.

1. Write the move contract in the form of the plan v7: Source, Destination, Fields, History, Old link, Writers, Release, Way back. Put it beside the question contract. simone checks it.
2. Use the new destination map that phases makes after the live join of step 13. `step14_rule.md`, rule 1: each of the 15 records opens the item that the join gave it. Build no special rule.
3. Add the row `Family.INVESTIGATIONS` to `FAMILY_MOVES`, with its `records` and `read` functions. Make the result type of `read` general if the question type does not fit. Do not add a second move path.
4. With the route at `moved`, each writer of an investigation file writes to the item. Test each one.
5. Studio finds the records by type, status, owner, List number and old number. The report and the study or code workflow act in the item.
6. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/investigation-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `investigation.py`, `obsolete_records.py` — the move and the writers
- `scripts/review_links/review_items.py`, `review_actions.py`, `list_page.py` — the actions in Studio
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_actions.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/investigations.json`, item history, `.routes.json`

**Constraints from prior phases:** One row in `FAMILY_MOVES` adds a family. A moved old form keeps its words. The question release is done.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. Each old link opens its item. Each action works from Studio on the copy. The full test passes.

### Phase 15 — The proposals move  · status: todo

**Depends on:** Phase 14 and the release of the investigations

#### Work Order

**Goal:** The tool can move the proposals, and Studio does each action of a proposal.

**Spec:** Step 14D, with function 19 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.PROPOSALS` to `FAMILY_MOVES`. The writers are in `proposal_issue.py` and `decision_items.py`. Test each one with the route at `moved`.
3. The buttons of the study workflow take the place of Approve and Decline (nate, Dec 4). Prove each button on a moved proposal.
4. An owner change and a close keep their history.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/proposal-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `proposal_issue.py` — the move and the writers
- `scripts/review_links/decision_items.py`, `review_items.py`, `review_actions.py`, `list_page.py` — the actions in Studio
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_actions.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/proposals.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form as the investigations.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. Each study button works on a moved proposal on the copy. The full test passes.

### Phase 16 — The efficiency lines move  · status: todo

**Depends on:** Phase 15 and the release of the proposals

#### Work Order

**Goal:** The tool can move the efficiency lines, with their proof and results.

**Spec:** Step 14E, with function 20 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.EFFICIENCY` to `FAMILY_MOVES`. The source is `nightly-review/ledger.md`. A record is a line and not a file, so its checksum is of the line.
3. `step14_rule.md`, rule 3: lines 6, 7, 34 and 35, counted from 0, stay out of the move. Their addresses keep the answer 404.
4. Keep the records, the proof and the results. Use the approved change of a line into a Proposal, and the cull, from List 1103. `decision_items.py` files and records the decision today.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/efficiency-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `obsolete_records.py` — the move
- `scripts/review_links/decision_items.py`, `review_items.py`, `list_page.py` — the writers and the actions in Studio
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_items.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/efficiency.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form. A moved proposal uses the study buttons.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. The four lines answer 404. The full test passes.

### Phase 17 — The changes move  · status: todo

**Depends on:** Phase 16 and the release of the efficiency lines

#### Work Order

**Goal:** The tool can move the change records, and Studio does each action of a change.

**Spec:** Step 14F, with function 12 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.CHANGES` to `FAMILY_MOVES`. The key form is `<owner>/C<number>`. The writers are in `change_review.py`, `change_page.py` and `change_browser.py`. Test each one with the route at `moved`.
3. `step14_rule.md`, rule 2: a withdrawn change opens the item in the Item column of its row. C4136 has an empty column; its commit `ab8b2583a7` names L5698. For a later withdrawn change with no other destination, use the column. An empty column shows the stored change, read only.
4. Keep the proof, the pictures, the checks, the questions and the feedback of each change.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/change-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `change_review.py`, `old_changes.py` — the move and the writers
- `scripts/review_links/change_page.py`, `change_browser.py`, `item_links.py`, `list_page.py` — the writers and the actions in Studio
- `scripts/production/test_family_move.py`, `scripts/review_links/test_change_page.py`, `scripts/review_links/test_list_page_changes.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/changes.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form as the other families.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. C4129 to C4136 open the items of the rule. The full test passes.

### Phase 18 — Old addresses open Studio  · status: todo

**Depends on:** Phase 17 and the release of the changes

#### Work Order

**Goal:** Each old Review address opens the correct place in Studio, and work in flight completes.

**Spec:** Step 15, List 2287 Phase 3, functions 6, 7, 24, 25 and 27 to 33.

| Old address or request | Result |
| --- | --- |
| Review query, fragment or console wrapper with a selected record | Open the verified Studio item, if filed. Otherwise open the shared card by full key. Use the old owner or source context to resolve a short ID. Show a clear error for an ambiguous or missing record. |
| Review, Changes, Questions or Investigations filter link | Open Studio with the equivalent supported type, owner, state, search, sort and selection. Translate a linked set with the key map. Skip obsolete filters when the new model gives them no meaning. |
| Old evidence or action link with a key | Use the same item or card resolution. Keep new action notices on For you. |
| Old JSON or body request | Keep the required response until its callers move. Move card, inline question and filed lookup reads to their supported endpoints. Retire the old index and version reads after the caller check. |
| Old accepted save or Undo hold | The stored request completes. A fresh old form keeps its words through rule 3. |

1. Put the translation in a new module `scripts/review_links/old_addresses.py`.
2. The server cannot read a fragment. Keep one small redirect document of the same origin for old fragments, with the present key resolver.
3. Prove the filter map with saved Review bookmarks, sent notices and saved action pushes.
4. List each caller of the old read endpoints for Phase 20.

**Files:**
- `scripts/review_links/old_addresses.py`, `scripts/review_links/test_old_addresses.py` — new
- `scripts/review_links/serve.py`, `console.py`, `review_page.py` — the connection
- `scripts/review_links/review_actions.py`, `list_page.py`, `change_page.py` — callers
- `scripts/review_links/test_serve.py`, `scripts/review_links/test_console.py` — route tests

**Workers:** 2 writers
- `impl` — `old_addresses.py`, `serve.py`, `console.py`, `review_page.py` and the new tests; hub: `serve.py`
- `test` — opens as impl: `review_actions.py`, `list_page.py`, `change_page.py`, `test_serve.py`, `test_console.py`

**State:** none

**Constraints from prior phases:** Each family has the route `moved`. The old key map gives one item, a stored record or 404.

**Acceptance gate:** Tests cover each row of the table and a server restart between an old save and its apply. On a sealed copy, a set of real old links opens its items. The changed test files pass.

### Phase 19 — No tool makes an old number  · status: todo

**Depends on:** Phase 18

#### Work Order

**Goal:** A new question, investigation, proposal, efficiency line or change gets only a List number.

**Spec:** Step 16: the tools stop making I, C, Q, P and E numbers.

1. The present makers are `change_review.next_number` (898, and its uses near 1412 and 2156), `old_changes.py` 276, `investigation.py` 551 and 564, `proposal_issue.py` 548, 607, 635, 1278 and 1295, `record_store.next_id` 1583, and `list_records.UnallocatedQuestions` 1343. Find the maker of an E number before the change.
2. Each tool files its record as a List item and prints the List number. Its command and arguments stay, so no agent text must change its call. Correct each text that names an old number form as the result.
3. The merge gate files each visible change on its item. It makes no C number.
4. The reader of old numbers stays. An old number never gets a new meaning.
5. Remove each maker that has no caller.

**Files:**
- `scripts/production/change_review.py`, `old_changes.py`, `investigation.py`, `proposal_issue.py`, `record_store.py`, `list_records.py`, `gate.py` — the makers and callers
- `scripts/production/test_old_numbers_end.py` — new: one test for each former family
- `docs/as-built/change-review.md`, `docs/as-built/the-list.md` — the numbers

**Workers:** 2 writers
- `impl` — `change_review.py`, `old_changes.py`, `gate.py`, `docs/as-built/change-review.md`
- `test` — opens as impl: `investigation.py`, `proposal_issue.py`, `record_store.py`, `list_records.py`, `test_old_numbers_end.py`, `docs/as-built/the-list.md`; hub: `record_store.py`

**State:** List items

**Constraints from prior phases:** All five families are moved, and old numbers open through the key map.

**Acceptance gate:** One test for each former family makes a record and finds only a List number. A search in `scripts/` finds no maker of an old number. The full test passes.

### Phase 20 — The Review page is removed  · status: todo

**Depends on:** Phase 19 and step 34B on main

#### Work Order

**Goal:** The console has no Review page, and each old link still opens its place.

**Spec:** Step 35, List 2287 Phase 4, functions 11, 23, 24, 29, 31, 32 and 34. Remove only the Review shell, its menu entry in `config/console.conf` and the endpoints that only it uses. Keep the shared cards, the receipts and the old GET redirects. Studio carries the attention mark; compare the counts before the removal. Move a browser test of a shared part to the page that has it now. Remove a test of the old shell. Keep the authorization tests. `herdr/test_deny_rule_reach.py` names the old POST; correct it.

**Files:**
- `config/console.conf`, `scripts/review_links/console.py` — the menu entry and the attention mark
- `scripts/review_links/serve.py`, `scripts/review_links/review_page.py` — the shell and its endpoints
- `scripts/review_links/test_console.py`, `test_review_page.py`, `test_review_page_filters.py`, `test_review_repairs.py`, `test_for_you_page.py`, `scripts/herdr/test_deny_rule_reach.py` — tests
- `docs/as-built/review-links.md` — the pages of the console

**Workers:** 2 writers
- `impl` — `serve.py`, `review_page.py`, `console.py`, `config/console.conf`, the as-built text; hub: `serve.py`
- `test` — opens as impl: the test files

**State:** none

**Constraints from prior phases:** `old_addresses.py` translates each old address. Phase 18 gives the list of callers of the old endpoints.

**Acceptance gate:** On a sealed copy, each former Review action works in Studio or For you, and each old link of Phase 18 opens its place. The menu has no Review entry. The full test passes.

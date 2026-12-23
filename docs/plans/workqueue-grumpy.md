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

A sealed copy holds the production document of workqueue at its path. The staff file selects the live documents of the local showrunners (List 3016), so `config/list_copy.conf` has no row for this document.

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

#### As-built

`save_receipts.check(path, headers, body, request_id) -> Receipt` tells from the records if the server already did a held request. It sends no message and changes no record.

- `Done(...)`: the action is recorded. It has the HTTP status and the JSON fields of the response.
- `NotDone`: no record proves the action.
- `Partly(...)`: the record changed and a later step is missing, such as the owner message. It names the step.

The table "Receipts for held saves" in `docs/as-built/review-links.md` names the record and the key of each action of a page.

`queue_item` and `move_before` of `the_list.py` accept a `PageRequest`. They write the queue order first and the request in the item log last, in one List change. `queue-start` changes the item first and saves the `PageFeedback` second. A repeat completes the feedback and does not start the item again. `PageRequest.action` has three new values: `queue-move`, `queue-top` and `queue-bottom`. The List actions that main added have receipts too: `answer-question`, `turn-into`, `choose-mockup`, `work-on-now` and `add-to-queue`.

**Files:**
- `scripts/review_links/save_receipts.py` — the check
- `scripts/review_links/org_chart.py` — the request ID of each queue action
- `scripts/production/the_list.py`, `scripts/production/list_records.py` — the queue receipts
- `scripts/review_links/test_save_receipts.py`, `test_save_receipts_after_stop.py`, `test_org_chart.py` — tests
- `docs/as-built/review-links.md` — the receipt table

**Binds later work:** Ask the check before each repeat. A new action of a page needs a row in the table and an answer of the check. A record that moves to another store keeps its request IDs.

**Gotchas:** A tag, a setting, a top priority and a work item conversion have only the present value as proof, so a later request can remove it. The live handlers refuse some repeats, for example a second work item conversion. Review and Studio saves use an attempt ID that can differ from the ID of the held request.

### Phase 4 — The server stores the words first  · status: done

#### As-built

The server writes each save to the disk before it checks the text or the item. `Holds` in `send_hold.py` is the one store, in the folder `.review-link-holds`. A request file stays until the record shows the action. After a restart, `recover()` asks `save_receipts.check` for each request, then gives the saved result, completes the missing step, or applies the action one time.

Requests for the same item or the same shared value apply in the order of their due times. Shared values are the queue order of an owner, the top priority of a producer and one setting. A List stop holds only the List requests. The same request ID with other words makes a second request with a derived ID. A result stays until the page confirms it, or for `save.result_keep_days` (30) without a confirmation. Go, No, a save with no Undo time, the Kill of the Builds page and the change browser use the same store.

`the_list.py add`, `the_list.py update` and a Scheduled item of `new_item.py` save their owner messages as `PageFeedback` in the same write as the item. `list_page.recover_pending` sends each unsent message at the server start.

**Files:**
- `scripts/review_links/send_hold.py` — the store, the recovery and the receipt types `Done`, `NotDone`, `Partly`
- `scripts/review_links/save_log.py` — one line for each state of a request in `.review-link-save-log.jsonl`
- `scripts/review_links/serve.py`, `save_receipts.py` — the connection and the receipts
- `scripts/production/the_list.py`, `list_records.py`, `scripts/review_links/new_item.py`, `list_page.py` — the saved owner messages
- `scripts/review_links/go_ledger.py`, `change_browser.py`, `scripts/build_queue/kill_action.py` — the receipts of Go, the change browser and a Kill
- `scripts/production/test_assignment_messages.py`, `scripts/review_links/test_send_hold.py`, `test_save_receipts.py`, `test_save_receipts_after_stop.py` — tests
- `docs/as-built/review-links.md` — the section "Undo after Send"

**Binds later work:** A new save action uses `Holds` and has a receipt. A failed write of the request file gives status 503 with the code `console_down`. A read of a result does not confirm it.

**Gotchas:** The save record holds no words and no page token. A server stop between the state write and its log line loses that log line only; the request file stays correct.

**Ruled out:** A second store. A guard response over the request file before the action, because a stop then loses the request.

### Phase 5 — An action that no longer fits keeps its words  · status: done

#### As-built

An action that no longer fits keeps its words. `unapplied_saves.keep` writes one note file for each request in `.review-link-unapplied`, and `finish` saves the words on the item as a message of nate and sends them to its producer. The message names the button. It does not answer, open or reopen a question, and it does not change the state of the item. The server does not perform the old action, and an old Go does not approve a changed ask.

The row in For you and the item show "Your <button> at <time> was not applied.", the reason, the time of the change and the words. The next answer of nate on the present ask removes the note. A closed item shows the note in its conversation.

A disk error, a busy lock or an unreadable setting is not of this kind. The request stays stored, and the server applies it again after `save.retry_seconds` (5).

**Files:**
- `scripts/review_links/unapplied_saves.py` — `Note`, `keep`, `finish`, `note_html`, `clear`, `clear_review`
- `scripts/production/the_list.py`, `scripts/review_links/list_page.py`, `review_actions.py`, `review_page.py` — the exception type at each refusal
- `scripts/review_links/for_you_page.py` — the note in the row
- `scripts/review_links/test_unapplied_saves.py`, `test_for_you_page.py` — tests

**Binds later work:** A refusal of a changed or closed item uses the exception type at its source, not the text of an error. The response has `kept: true` and `applied: false`.

**Gotchas:** The key of the message is the request ID, so a repeat makes one message. For a record that is gone and names no owner, the List producer gets the words.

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
6. Settings, Alerts, Accounts and `pause_actions.py` 132 change a setting and carry no words for an item. They use the same store. The recovery reads the saved value, or the saved pause state for Pause and Resume. Account moves, retries and login reads keep their own commands and their progress display. Each new stored action gets a row in the receipt table.
7. Remove the display of "Not saved", "No answer in N s. The save can still finish." and the save report store `console-page-save-reports` where the outbox covers the call. The texts are in `page_frame.py`, `list_page.py`, `review_page.py`, `change_page.py`, `images.py`, `settings_page.py`, `alerts_page.py` and `accounts_page.py`. While an entry waits, show the present display of a pressed action that is sent, with the words and no error text. Do not show "saved" before the server confirms (rule 1). Add no new word (workqueue, Dec 22).
8. The page reports the delay of each entry after the send succeeds. The server adds it to the save record once. The entry keeps its request ID and its first press time through a reload. The page reads the final result, then confirms it, then removes the entry.
9. A button is off while its required box is blank. No page limits the length of typed words. The title rule of List 5902 is on main; prove it with a title source of 319 characters.
10. If `localStorage` is full or not available, send at once and keep the words in the box until the server confirms.
11. The outer frame gets the time of the first failed send and the code `console_down` from the outbox. Phase 9 uses both.

**Files:**
- `scripts/review_links/save_outbox.py` — new: the browser store and the sends
- `scripts/review_links/page_frame.py` — the connection and the removed texts
- `scripts/review_links/console.py` — the send of remaining entries
- `scripts/review_links/list_page.py`, `review_page.py`, `change_page.py`, `new_item_dialog.py`, `for_you_page.py`, `images.py`, `settings_page.py`, `alerts_page.py`, `accounts_page.py`, `pause_actions.py` — the calls and the removed texts
- `scripts/review_links/serve.py`, `save_receipts.py`, `send_hold.py`, `test_save_receipts.py`, `test_send_hold.py`, `docs/as-built/review-links.md` — the settings saves and their receipts
- `scripts/review_links/test_save_outbox.py` — new Firefox tests
- `scripts/review_links/test_page_save_report.py`, `scripts/review_links/test_page_frame.py` — changed cases

**Workers:** 2 writers
- `impl` — `save_outbox.py`, `page_frame.py`, `console.py`, `test_save_outbox.py`, `test_page_frame.py`, `test_page_save_report.py`, `serve.py`, `save_receipts.py`, `send_hold.py`, their tests, the receipt table; hub: `page_frame.py`
- `test` — opens as impl: the page files and `pause_actions.py`

**State:** browser entries in `localStorage`

**Constraints from prior phases:** The server stores first, keeps each result until a page confirms it, and never applies one request id two times. An action that no longer fits gives a success answer. A save with no Undo time also goes through the store. When the outer frame repeats a save, it keeps the content type, the action headers, the request ID and the query. The server tells pending, undone, missing and completed results apart.

**Acceptance gate:** Firefox tests cover a lost request, a lost answer, a reload, a closed page, a server that is down for a longer time than the old limit, two tabs, and an Undo. In each case the words are present once. A test reads the scripts of all pages and finds no "Not saved" text for a stored call. The changed test files pass.

### Phase 7 — Pictures do not stop the words  · status: todo

**Depends on:** Phase 6

#### Work Order

**Goal:** A picture that fails never delays or loses the words that are with it.

**Spec:** Rule 7 of the save design, verbatim:

> 7. **Pictures are separate.** The words are stored even if a picture is not. The browser sends the picture again. A picture that cannot be read is named in the message to the producer. This stops way 7.

1. The New item dialog already keeps its draft pictures in IndexedDB. Use that store for all pictures, with the request id and the picture number. The words request names the pictures that belong to it.
2. The browser sends the words before it reads or sends a picture. The server stores the words and answers. The identity of a filing includes picture fingerprints today (`review_submissions.py`); a picture that arrives later must not change the identity of a filed request, and the receipts of older drafts stay valid. The browser sends each picture with its own id until the server confirms.
3. The action does not wait for pictures. When a picture arrives later, the server adds it to the same message or item once.
4. A picture that the server cannot read, or that has a refused type or size, gets a line with its name and the reason in the message to the producer. nate sees his words as saved.
5. The refusals today are in `pasted_image.py` 291, `images.py` 1353, 1572, 1640 and `serve.py` 3579 to 3595. The line numbers are of an older main.

**Files:**
- `scripts/review_links/save_outbox.py` — the picture store and sends
- `scripts/review_links/picture_saves.py` — new: receive, join, name a bad picture
- `scripts/review_links/pasted_image.py`, `images.py`, `new_item_dialog.py` — use the separate send
- `scripts/review_links/review_submissions.py`, `test_review_submissions.py` — the identity of a filing
- `scripts/review_links/serve.py` — the route
- `scripts/review_links/test_picture_saves.py`, `scripts/review_links/test_pasted_image.py` — tests

**Workers:** 2 writers
- `impl` — `picture_saves.py`, `serve.py`, `pasted_image.py`, `images.py`, `review_submissions.py`, `test_review_submissions.py`, `test_picture_saves.py`; hub: `serve.py`
- `test` — opens as impl: `save_outbox.py`, `new_item_dialog.py`, `test_pasted_image.py`

**State:** stored pictures, browser pictures in IndexedDB

**Constraints from prior phases:** `save_outbox.py` owns the browser entries and their repeat times. The server keeps each result until a page confirms it.

**Acceptance gate:** Tests cover an unreadable picture, a refused size, a lost picture request, a server stop between words and picture, and a repeat of the picture. The words are present once and at once. The changed test files pass.

### Phase 8 — The last false save errors  · status: todo

**Depends on:** Phase 7

#### Work Order

**Goal:** A confirmed message, a new List stop token and a server start give no false error, and the full save proof passes.

**Spec:**

1. **A lost delivery result.** The message of a review goes out, but the disk refuses the write of the delivery result. The page then shows a false "Review save failed" alert, and the alert stays after a restart. Commit `50c7997465` repairs this in `change_page.deliver_with_outcome` and `ReviewSaveAttempts` (`serve.py:1287`). Take its behavior and its test into the present code. The fixture is `review_save_fault_fixture` in `review_links_test_support.py` now: a confirmed send stays confirmed, the saved intent stays, and the recovery clears the failure.
2. **A stale New item token in a List stop.** Take the commit `d1a8970a24` (`serve.py` +3, `test_serve_studio.py` +26). It gives the code `stale_token`. Put it into the token check that Phase 4 keeps. The request ID stays when the browser renews the token. Do not merge its branch: its parent is an old 5B tip.
3. **Server start.** A page that opens before the first Review build waits, as on main. The Review page gets no loading view (nate and simone, Dec 23: the Review page goes away). A JSON or body request of the Studio gets the code `starting`, and its script tries again. A build that failed gives its present error.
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
3. A slow server is not a console that is down (simone, Dec 22). A page request with no answer proves nothing: it only starts a read of `/console/health`. These results count as down:
   - A refused or broken connection, or the code `console_down`, on each health read for `console_down.after_seconds` (new key, value 10).
   - A connected health read with no answer for `console_down.no_answer_seconds` (new key, value 60). The count of `after_seconds` starts at the end of this time (workqueue, Dec 22). Start a second read then, and keep the first one open.

   Each answer 200 of `/console/health`, also a late one, shows that the server is alive and clears the count. Do not cancel a connected health read before `no_answer_seconds`. A normal server restart keeps its socket, so its requests wait and do not show the view.
4. While the view shows, read `/console/health` each `frame_retry_seconds`. After an answer 200, send the stored entries and then show the page as it was, with its boxes and position.
5. The time after "Still down at" is the down time plus `console_down.ask_minutes` (new key, value 15). The value 15 is a choice of code-on, not of nate.
6. "Your last press" comes from the browser store: button name, item name, words or not, time. With no stored entry, leave this part out.
7. Limit: the view can show only in a tab that loaded the console before. A new tab gets the error page of the browser, because the server gives no page then.

**Files:**
- `scripts/review_links/console_down.py` — new: the view and its script
- `scripts/review_links/console.py` — the connection
- `scripts/review_links/serve.py` — `/console/health`
- `config/review_links.conf`, `scripts/review_links/test_review_links_conf.py` — the three keys
- `scripts/review_links/test_console_down.py` — new Firefox tests

**Workers:** 2 writers
- `impl` — `console_down.py`, `console.py`, `test_console_down.py`; hub: `console.py`
- `test` — opens as impl: `serve.py`, config and its test, a picture of the view for the check against the approved picture

**State:** one health file in the hold folder

**Constraints from prior phases:** `save_outbox.py` holds the entries with item name, button name and time. The code `console_down` exists for a failed request write. The outer frame gets the outage time and the cause from the outbox. A pending apply or a List stop is not a console that is down. Phase 10 is complete on `grumpy-p10`: `console_watch.py` reads 200, 503 with `console_down`, and 404 of an older server.

**Acceptance gate:** Firefox tests cover a stopped server, a disk that refuses writes, a short restart with no view, a server that is alive and answers page requests and health reads after 20 seconds with no view, and the return with a stored Go that applies once. The picture agrees with the approved picture in words and layout. The changed test files pass.

### Phase 10 — builds gets an alert when the console is down  · status: todo

**Depends on:** Phase 9

#### Work Order

**Goal:** A program outside the page server tells builds that the console is down.

**Spec:** nate's approval of view 2 includes this alert.

1. Add `scripts/review_links/console_watch.py`. It reads `/console/health` with the time limit `console_down.no_answer_seconds`, keeps one state file, and exits. A lock lets only one watch run at a time.
2. The notifier tick starts it. `session-notifier.timer` runs `scripts/message/notifier.sh tick` each 15 s, so no system change is necessary. A notifier job has a shortest interval of one minute, so call the watch directly in `cmd_tick`, in the background, only on the machine that runs the page server. Read the name of that machine from the config. Do not write a host name in the code (workqueue, Dec 22). It must not hold the tick lock or delay the tick.
3. The rule for a slow server is the rule of Phase 9 point 3. The console is down when refused or broken connections, or the code `console_down`, continue for `console_down.alert_after_seconds` (new key, value 30), or when one connected read gets no answer for `console_down.no_answer_seconds`. A late answer 200 clears the state. Then send one alert with `--urgent` to the receiver in `console_down.alert_recipient` (new key, value `builds`). One outage gives one alert. A failed send stays in the state file, and the next tick sends it again.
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

**Acceptance gate:** Tests with a fake server and a fake send cover one outage, a short restart with no alert, a server that answers after 20 seconds with no alert, a failed send, a return, and a second outage. The tick returns before a slow read ends. The alert tests and the notifier tests pass.

### Phase 11 — For you carries the last Review actions  · status: todo

**Depends on:** Phase 8

#### Work Order

**Goal:** For you shows all that nate needs for a command or a rebuild, so the Review page is not necessary for actions.

**Spec:** List 2287, Phase 2, functions 1 and 22 of its table. Use the existing Clear action. Carry over only the parts that For you does not show today: command context, rebuild history or links, requester detail, completion and evidence. The Review card gets its details from `review_page.for_you_details`. For you shows the command, the reason, the place and the completion text (`for_you_page.py`, near 329). Clear is `for_you.clear_card`, and it has a receipt. First compare a regular card and a rebuild card on a sealed copy and list the missing parts. Then add only those parts. Do not copy code: move a shared builder to one place. If the result shows a new thing to nate, send one dark desktop picture to workqueue before the merge.

**Files:**
- `scripts/review_links/for_you_page.py` — the missing parts
- `scripts/review_links/for_you.py` — completion and evidence data
- `scripts/review_links/review_page.py` — the shared builder of the details
- `scripts/review_links/test_for_you_page.py`, `scripts/review_links/test_serve.py` — tests
- `docs/as-built/for-you.md` — the card parts

**Workers:** 1 writer. The page and its data change together.
- `impl` — all files

**State:** none

**Constraints from prior phases:** Each Clear goes through the browser store and has a receipt. List 5907 is on main and set the present rows of `for_you_page.py`.

**Acceptance gate:** On a sealed copy, a regular card and a rebuild card show each part of the Review card, and Clear completes each one once. The changed test files pass.

### Phase 12 — Shared routes for a moved family  · status: done

#### As-built

One setting for each family decides if an old key opens the old record or the List item. `family_routes.family_of(key)` names the family, and `is_moved(key)` reads the setting in `.routes.json` for each request. The values are `source` and `moved`. The backup of the List stop holds the file and gives it back.

`moved_saves.py` saves an old form of a moved record for each family. A record with an item gets one message with the button, the old link and the words, and the owner of the item gets it. The item keeps its state, marks, owner and queue place. A closed record with no item makes a New item with the same facts. The request ID is the key, so a second send gives the same result. The reply gives `studio_url` of the item.

An interrupted request reads its original receipt first. It keeps its request, attempt and delivery IDs through the move and the restore.

**Files:**
- `scripts/review_links/family_routes.py`, `moved_saves.py`, `test_family_routes.py`, `test_moved_saves.py` — the family of a key and the save of an old form
- `scripts/production/list_settings.py` — `Family`, `Route`, the route file
- `scripts/production/obsolete_records.py`, `scripts/review_links/item_links.py` — the map of the old keys
- `scripts/review_links/serve.py`, `review_page.py`, `review_items.py`, `review_actions.py`, `list_page.py`, `decision_items.py`, `save_receipts.py`, `review_submissions.py` — the connection
- `scripts/list_stop/test_list_stop.py` — the backup and the restore of a moved route

**Binds later work:** A family uses `moved_saves.py` for its old forms and adds no second path. Only `family_move.py release` changes a route to `moved`.

**Gotchas:** The Review snapshot can show the old card after the move. `moved_saves.destination` reads the saved plan of the move first.

**Ruled out:** A refusal of an old form, because it loses the words of nate.

### Phase 13 — The question move is proved  · status: done

#### As-built

`scripts/production/family_move.py` moves one record family into its List items in a List stop. Its commands are `plan`, `map`, `move`, `check` and `release`. The move takes an approved map and refuses a difference from the present files. It backs up the stores, adds the missing exchanges, registrations and number links, then checks the sources, destinations, history, links and inventory. It leaves the stop in `switched` with the route at `source`. The old files stay unchanged.

The question family has a row in `FAMILY_MOVES`. It covers each `issues/question-*.md` file in hanadocs and each Markdown file in the `questions` folder of each owner, also a file without a Review number. A closed question with no item stays in its old file. An open question with no item stops the move.

`family_move_proof.py` proves the move in a sealed copy: stops at each point, the recovery, the restore, the planned faults, the forms that wait during a stop, and the old forms after the release.

**Files:**
- `scripts/production/family_move.py`, `family_move_proof.py`, `test_family_move.py` — the tool, its proof and tests
- `scripts/production/test_question_writers_moved.py` — each question writer with the route at `moved`
- `scripts/production/the_list.py`, `update_registration.py`, `investigation.py`, `scripts/review_links/answer_sources.py` — `save_moved_history` and the writers
- `docs/as-built/the-list.md` — "Move old questions to List items" and "Add a record family"

**Binds later work:** One row in `FAMILY_MOVES` adds a family. `save_moved_history` changes no state, type, owner, queue place, mark or updated time, and it sends no message. A plain `list_stop.py release` leaves the route at `source`.

**Gotchas:** Some old files have times with no zone. The tool uses the open time of the item, then the zone of the first log entry, then a saved time with the same clock reading. Without these, the time stays unrecorded. The proof log has planned FAIL lines; the exit code gives the result.

### Phase 14 — The investigations move  · status: todo

**Depends on:** Phase 13 and the release of the questions

#### Work Order

**Goal:** The tool can move the investigations, and Studio does each action of an investigation.

**Spec:** Step 14C, with functions 1 to 7 and 21 of the List 2287 table.

1. Write the move contract in the form of the plan v7: Source, Destination, Fields, History, Old link, Writers, Release, Way back. Put it beside the question contract. simone checks it.
2. Use the new destination map that phases makes after the live join of step 13. `step14_rule.md`, rule 1: each of the 15 records opens the item that the join gave it. Build no special rule.
3. Add the row `Family.INVESTIGATIONS` to `FAMILY_MOVES`, with its `records` and `read` functions. `FamilyMove`, `the_list.save_moved_history` and the proof use question exchanges and the registration today. Give each family its own source identity, checksum, history type and save. Keep the registration and the number link in the question part, and name the state of a family with no registration. Do not add a second move path.
4. With the route at `moved`, each writer of an investigation file writes to the item. Test each one.
5. Studio finds the records by type, status, owner, List number and old number. The report and the study or code workflow act in the item.
6. Extend `family_move_proof.py` to this family.
7. Put this rule for the bug records in the contract (simone, Dec 22): "A bug record is part of the investigations family. Its List item is the record. The item keeps its state, owner and queue place. The old record stays stored and unchanged, reads as closed after the release, and its old link opens the item from the map. A bug record with no item in the final map stops the move before the first write." It covers each bug record of the store with no `list_destination`: 74 open, 37 answer ready and 15 read on Dec 22. A record with two items opens its open item (morty/I82 opens L495). Move or close none of them before the release. Test the rule with an open record, a read record, a record with two items and a record with no item.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/investigation-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `investigation.py`, `obsolete_records.py`, `the_list.py`, `list_records.py` — the move and the writers. A new record field goes to workqueue first
- `scripts/review_links/review_items.py`, `review_actions.py`, `list_page.py` — the actions in Studio
- `scripts/review_links/save_receipts.py`, `review_submissions.py`, `test_save_receipts.py`, `test_review_submissions.py`, `docs/as-built/review-links.md` — the receipts of the family
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_actions.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/investigations.json`, item history, `.routes.json`

**Constraints from prior phases:** One row in `FAMILY_MOVES` adds a family. A moved old form keeps its words. The question release is done. The question part of the move tool stays valid. The request IDs, submission names, attempts, delivery keys and results of the family stay the same, and their receipts read the moved item.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. Each old link opens its item. Each action works from Studio on the copy. The full test passes. A completed request keeps its result across the move and the restore, and a partial request sends only its missing message.

### Phase 15 — The proposals move  · status: todo

**Owner:** bashful (14D and 14E as one work), not grumpy (workqueue, Dec 22). grumpy changes `serve.py` and `review_actions.py` for it on request.

**Depends on:** Phase 14 and the release of the investigations

#### Work Order

**Goal:** The tool can move the proposals, and Studio does each action of a proposal.

**Spec:** Step 14D, with function 19 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.PROPOSALS` to `FAMILY_MOVES`. The writers are in `proposal_issue.py` and `decision_items.py`. Test each one with the route at `moved`.
3. The buttons of the study workflow take the place of Approve and Decline (nate, Dec 4). Prove each button on a moved proposal.
4. An owner change and a close keep their history. `the_list._record_decision` and `decision_items.py` write both to the old proposal today; with the route at `moved` they write to the item.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/proposal-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `proposal_issue.py`, `the_list.py` — the move and the writers
- `scripts/review_links/decision_items.py`, `review_items.py`, `review_actions.py`, `list_page.py` — the actions in Studio
- `scripts/review_links/save_receipts.py`, `review_submissions.py`, `test_save_receipts.py`, `test_review_submissions.py`, `docs/as-built/review-links.md` — the receipts of the family
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_actions.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/proposals.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form as the investigations. The request IDs, submission names, attempts, delivery keys and results of the family stay the same, and their receipts read the moved item.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. Each study button works on a moved proposal on the copy. The full test passes. A completed request keeps its result across the move and the restore, and a partial request sends only its missing message.

### Phase 16 — The efficiency lines move  · status: todo

**Owner:** bashful (14D and 14E as one work), not grumpy (workqueue, Dec 22). grumpy changes `serve.py` and `review_actions.py` for it on request.

**Depends on:** Phase 15 and the release of the proposals

#### Work Order

**Goal:** The tool can move the efficiency lines, with their proof and results.

**Spec:** Step 14E, with function 20 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.EFFICIENCY` to `FAMILY_MOVES`. The source is `nightly-review/ledger.md`. A record is a line and not a file, so its identity is the ledger path and the line number from 0, and its checksum is of the line. The plan, the check and the recovery use the same checksum. The E number stays for old links.
3. `step14_rule.md`, rule 3: lines 6, 7, 34 and 35, counted from 0, stay out of the move. Their addresses keep the answer 404.
4. Keep the records, the proof and the results. Use the approved change of a line into a Proposal, and the cull, from List 1103. `decision_items.py`, `the_list._record_decision` and `scripts/nightly_review/candidates.py` write the ledger today. With the route at `moved` they write to the item.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/efficiency-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `obsolete_records.py`, `the_list.py`, `scripts/nightly_review/candidates.py` — the move and the writers
- `scripts/review_links/decision_items.py`, `efficiency_reviews.py`, `review_items.py`, `list_page.py` — the writers and the actions in Studio
- `scripts/review_links/save_receipts.py`, `review_submissions.py`, `test_save_receipts.py`, `test_review_submissions.py`, `docs/as-built/review-links.md` — the receipts of the family
- `scripts/production/test_family_move.py`, `scripts/review_links/test_review_items.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/efficiency.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form. A moved proposal uses the study buttons. The request IDs, submission names, attempts, delivery keys and results of the family stay the same, and their receipts read the moved item.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. The four lines answer 404. The full test passes. A completed request keeps its result across the move and the restore, and a partial request sends only its missing message.

### Phase 17 — The changes move  · status: todo

**Owner:** dopey (14F), not grumpy (workqueue, Dec 22). grumpy changes `serve.py` and `review_actions.py` for it on request.

**Depends on:** Phase 16 and the release of the efficiency lines

#### Work Order

**Goal:** The tool can move the change records, and Studio does each action of a change.

**Spec:** Step 14F, with function 12 of the List 2287 table.

1. Write the move contract in the same form. simone checks it.
2. Add the row `Family.CHANGES` to `FAMILY_MOVES`. The key form is `<owner>/C<number>`. The writers are in `change_review.py`, `change_page.py` and `change_browser.py`. Test each one with the route at `moved`. Many changes are in one file, so use the checksum of the row that `obsolete_records.py` already makes. Keep one history for each change when more than one change opens the same item.
3. `step14_rule.md`, rule 2: a withdrawn change opens the item in the Item column of its row. C4136 has an empty column; its commit `ab8b2583a7` names L5698. For a later withdrawn change with no other destination, use the column. An empty column shows the stored change, read only.
4. Keep the proof, the pictures, the checks, the questions and the feedback of each change.
5. Extend `family_move_proof.py` to this family.

**Files:**
- `/home/natepiano/rust/hanadocs/showrunners/workqueue/change-move-contract.md` — new
- `scripts/production/family_move.py`, `family_move_proof.py`, `change_review.py`, `old_changes.py`, `obsolete_records.py` — the move and the writers
- `scripts/review_links/change_page.py`, `change_browser.py`, `item_links.py`, `list_page.py` — the writers and the actions in Studio
- `scripts/review_links/save_receipts.py`, `review_submissions.py`, `test_save_receipts.py`, `test_review_submissions.py`, `docs/as-built/review-links.md` — the receipts of the family
- `scripts/production/test_family_move.py`, `scripts/review_links/test_change_page.py`, `scripts/review_links/test_list_page_changes.py` — tests

**Workers:** 2 writers
- `impl` — the `production` files and the contract
- `test` — opens as impl: the `review_links` files

**State:** `family-moves/changes.json`, item history, `.routes.json`

**Constraints from prior phases:** The same tool, proof and contract form as the other families. The request IDs, submission names, attempts, delivery keys and results of the family stay the same, and their receipts read the moved item.

**Acceptance gate:** The proof for this family exits 0 on a fresh sealed copy, with an interrupted move and a restore. C4129 to C4136 open the items of the rule. The full test passes. A completed request keeps its result across the move and the restore, and a partial request sends only its missing message.

### Phase 18 — Old addresses open Studio  · status: todo

**Owner:** sleepy (step 15), not grumpy (workqueue, Dec 22). grumpy changes `serve.py` and `review_actions.py` for it on request.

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
5. For you reads an inline question and sends its answer through the Review path today (`for_you_page.py`, `scripts/for_you/action.py`). Move both to the card route of Studio. The signed form, the result, the receipt and the Undo stay as they are.

**Files:**
- `scripts/review_links/old_addresses.py`, `scripts/review_links/test_old_addresses.py` — new
- `scripts/review_links/serve.py`, `console.py`, `review_page.py` — the connection
- `scripts/review_links/review_actions.py`, `list_page.py`, `change_page.py`, `for_you_page.py`, `scripts/for_you/action.py` — callers
- `scripts/review_links/test_serve.py`, `test_console.py`, `test_for_you_page.py`, `test_serve_actions.py`, `test_serve_studio.py` — route tests

**Workers:** 2 writers
- `impl` — `old_addresses.py`, `serve.py`, `console.py`, `review_page.py` and the new tests; hub: `serve.py`
- `test` — opens as impl: `review_actions.py`, `list_page.py`, `change_page.py`, `for_you_page.py`, `scripts/for_you/action.py` and the route tests

**State:** none

**Constraints from prior phases:** Each family has the route `moved`. The old key map gives one item, a stored record or 404.

**Acceptance gate:** Tests cover each row of the table and a server restart between an old save and its apply. On a sealed copy, a set of real old links opens its items. The changed test files pass.

### Phase 19 — No tool makes an old number  · status: todo

**Owner:** sleepy (step 16), not grumpy (workqueue, Dec 22). grumpy changes `serve.py` and `review_actions.py` for it on request.

**Depends on:** Phase 18

#### Work Order

**Goal:** A new question, investigation, proposal, efficiency line or change gets only a List number.

**Spec:** Step 16: the tools stop making I, C, Q, P and E numbers.

1. The present makers are `change_review.next_number` (898, and its uses near 1412 and 2156), `old_changes.py` 276, `investigation.py` 551 and 564, `proposal_issue.py` 548, 607, 635, 1278 and 1295, `record_store.next_id` 1583, and `list_records.UnallocatedQuestions` 1343. `update_registration.py` makes question numbers. `review_items.py` makes an E number from the position in the ledger, and `decision_items.py` and `scripts/nightly_review/candidates.py` use it. The local question numbers inside a conversation, the delivery keys and the receipts stay.
2. Each tool files its record as a List item and prints the List number. Its command and arguments stay, so no agent text must change its call. Correct each text that names an old number form as the result.
3. The merge gate files each visible change on its item. It makes no C number.
4. The reader of old numbers stays. An old number never gets a new meaning.
5. Remove each maker that has no caller.

**Files:**
- `scripts/production/change_review.py`, `old_changes.py`, `investigation.py`, `proposal_issue.py`, `record_store.py`, `list_records.py`, `update_registration.py`, `gate.py`, `scripts/review_links/review_items.py`, `decision_items.py`, `scripts/nightly_review/candidates.py` — the makers and callers
- `scripts/production/test_old_numbers_end.py` — new: one test for each former family
- `docs/as-built/change-review.md`, `docs/as-built/the-list.md` — the numbers

**Workers:** 2 writers
- `impl` — `change_review.py`, `old_changes.py`, `gate.py`, `docs/as-built/change-review.md`
- `test` — opens as impl: `investigation.py`, `proposal_issue.py`, `record_store.py`, `list_records.py`, `update_registration.py`, `review_items.py`, `decision_items.py`, `candidates.py`, `test_old_numbers_end.py`, `docs/as-built/the-list.md`; hub: `record_store.py`

**State:** List items

**Constraints from prior phases:** All five families are moved, and old numbers open through the key map.

**Acceptance gate:** One test for each former family makes a record and finds only a List number. A search in `scripts/` finds no maker of a public I, C, Q, P or E number. The full test passes.

### Phase 20 — The Review page is removed  · status: todo

**Depends on:** Phase 19 and step 34B on main

#### Work Order

**Goal:** The console has no Review page, and each old link still opens its place.

**Spec:** Step 35, List 2287 Phase 4, functions 11, 23, 24, 29, 31, 32 and 34. Remove only the Review shell, its menu entry in `config/console.conf` and the endpoints that only it uses. Keep the shared cards, the receipts and the old GET redirects. Studio carries the attention mark; compare the counts before the removal. Move a browser test of a shared part to the page that has it now. Remove a test of the old shell. Keep the authorization tests. `herdr/test_deny_rule_reach.py` names the old POST; correct it.

Remove the commands `/next efficiency` and `/next proposal` (simone, Dec 23). After Phases 15 and 16 both always show 0, because their cards are on the List. Before this code, workqueue confirms with simone that the approval of nate covers these two commands.

Remove the command `scripts/production/old_changes.py` and its test (simone, Dec 23). First move its constant `WHOLE_ITEM` to `scripts/review_links/list_page.py`: `on_main_cell` reads it for the rows that the command made. Keep the two `on_main_cell` cases of `test_old_changes.py` in `test_list_page.py`. Take its row out of `docs/as-built/staff-accessors.md`.

**Files:**
- `scripts/production/old_changes.py`, `scripts/production/test_old_changes.py` — removed
- `scripts/review_links/list_page.py`, `scripts/review_links/test_list_page.py`, `docs/as-built/staff-accessors.md` — the constant, its cases and the row
- `commands/next.md`, `scripts/production/next_item.py` and `scripts/production/test_next_item.py` — the two commands
- `config/console.conf`, `scripts/review_links/console.py` — the menu entry and the attention mark
- `scripts/review_links/serve.py`, `scripts/review_links/review_page.py` — the shell and its endpoints
- `scripts/review_links/test_console.py`, `test_review_page.py`, `test_review_page_filters.py`, `test_review_repairs.py`, `test_for_you_page.py`, `test_serve_actions.py`, `test_serve_studio.py`, `scripts/herdr/test_deny_rule_reach.py` — tests
- `docs/as-built/review-links.md` — the pages of the console

**Workers:** 2 writers
- `impl` — `serve.py`, `review_page.py`, `console.py`, `config/console.conf`, `commands/next.md`, `next_item.py`, `old_changes.py`, `list_page.py`, the as-built texts; hub: `serve.py`
- `test` — opens as impl: the test files

**State:** none

**Constraints from prior phases:** `old_addresses.py` translates each old address. Phase 18 gives the list of callers of the old endpoints.

**Acceptance gate:** On a sealed copy, each former Review action works in Studio or For you, and each old link of Phase 18 opens its place. The menu has no Review entry. The full test passes. For you answers a refusal question without the Review page. An old accepted save and its Undo complete.

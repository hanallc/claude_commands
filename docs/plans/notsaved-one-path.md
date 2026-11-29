# One Not saved path for List 587

## 1. Rule

Every page update uses the List 495 save report, one Not saved line, and one automatic Bug per cause for morty.
The page keeps its native receipt. Check that receipt after a lost or unreadable reply, before retry or Bug filing.
Use the page receipt to confirm the exact request. The current value alone does not identify the request.

## 2. Attempt record

Extend `ReviewSaveAttempts` in place as `SaveAttempts`. Keep one `SaveAttempt` for each attempt ID.

| Field | Domain type and meaning |
| --- | --- |
| `page` | `PageId`, a registered page slug such as `studio` or `review`. Use the handler's page for embedded forms. |
| `action` | `ActionKind`, a registered action slug within that page, such as `read`. |
| `item` | `ItemIdentity`, the page's canonical key for the target. Use a fixed registered key for page-wide writes. |
| `attempt` | `AttemptId`, 32 lowercase hex digits from 16 random bytes. Reuse it for the same request and hold replay. |
| `words` | `SubmittedWords(text)` or `NoWords`. Preserve the text as submitted, including line breaks. |
| `receipt` | `NativeReceipt(request_key)` or `NoSaveAdmitted`. The handler supplies the opaque request key. |
| `request_digest` | `AdmittedPayloadDigest(sha256)` or `NoSaveAdmitted`. Bind the ID to the original body, including target revision. |
| `hold` | `HeldSend(hold_id)` or `DirectSave`. The server assigns the hold ID. |
| `outcome` | `SaveOutcome`, the tagged union below. |

Store attempts in the existing private `.review-link-save-attempts/<first two digits>/<attempt>.json` under the server store.
Persist `pending` by atomic write and sync before the first page write or hold admission. Refuse admission if this fails.
Attach the existing hold ID to held attempts. Keep the attempt after the hold result expires.
Record `undone` in the attempt before the hold store deletes the Undo result.
Keep the List 495 reader for old records in this directory. Use its existing receipt and hold resolution for those records.
Finish the attempt from the page receipt. Use that receipt after restart if the final attempt write failed.
Serialize admission and outcome changes for each ID. Reject a change to the page, action, item, or admitted payload.
Release the attempt lock during a native receipt read. Check the attempt again before recording the result.

| Outcome tag | Meaning |
| --- | --- |
| `saved` | The receipt confirms the requested write. `words_saved` states if it confirms the submitted words. |
| `refused` | The handler or receipt proves that some or all of the write failed. The result carries a safe `reason` and the native retry policy. |
| `missing` | No request can still write under this attempt ID. Store a missing mark before reporting this result. |
| `pending` | A live write, hold, or delivery can still resolve. Keep the attempt and check again. |
| `unknown` | The receipt cannot yet prove a result. Keep the attempt and check again. |
| `undone` | `send_hold` confirms Undo. Restore the draft. |
| `delivery_failed` | The receipt confirms the save. `part` is `SavedPart` with value `delivery` or `screenshot`. |

For a New item screenshot failure, set `saved_item=SavedItem(key)` in `DeliveryFailed` when calling `finish`.
Return the same saved key from the native receipt. Use it as Bug evidence without the draft words.

Report `missing` only after the admission check and an authoritative absence check. A missing mark blocks a late POST for that ID.
An admitted attempt with no live writer and no proof stays `unknown`. A receipt read error also leaves it `unknown`.
For a partial save, the receipt must identify the committed work. Restrict retry to the remaining work.
Branches Delete uses one attempt and a fixed page-wide item key. Return `saved` if all branches are deleted.
Return `refused` if the receipt confirms that no branches were deleted. A partial delete returns `refused` with `retry=save`.
Name the kept branches in the server reason and Bug evidence. Retry only those branches with a new attempt.

## 3. Browser API

Call `savePageAction(request, view)`, which returns `Promise<SaveOutcome>` for the current result.

- `request` has `{page, action, item, token, words, url, post, readReply, retry}`.
- `words` is `{kind: "words", text}` or `{kind: "no_words"}`. `token` authorizes reports for this target and action.
- `post(url, headers) -> Promise<Response>` sends the captured payload. Use `fetch` or the existing `heldFetch`.
- `readReply(response)` returns a validated `SaveOutcome` or `{kind: "check_receipt"}`. An unreadable reply requires a receipt check.
- `retry(kind, attempt, retrySave)` runs the page's retry. Use `retrySave(request, view)` for the same draft, or use the saved receipt key for delivery.
- `view` has `{notice, onOutcome}`. Render in `notice` and call `onOutcome(result)` when the result changes.

Set `X-Review-Save-Attempt` on the native POST. Keep the same ID through transport retries and hold replay.
Send the report on refusal, delivery failure, or an uncertain reply. Treat `SendUndone` as `undone`.
An HTTP error alone cannot prove that the save failed.
Store the receipt-check body and the last confirmed outcome, reason, and Bug in localStorage for each attempt.
Give each submitted edit a `draftId`, including an action without words. Use the same ID for its retries.
Give each separate submission and its edits a new ID, even when the words match.
Review and Studio share a Review report queue in the top window. Each view supplies its own display and retry operations.

Restore retained words and actions after reload. Keep the words available to copy.
Every Retry checks the receipt before it can send. A failed or inconclusive check keeps the last confirmed result.
Choose one operation from the current receipt and the adapter's supported operations.
Use the normal save operation when the receipt permits a save. A missing optional-words request can use this operation.
Use a delivery operation when a receipt confirms a delivery failure and supplies a retry path.
Register generic page adapters with `savePageAction.registerRestore(page, action, retry)`.
The handler receives `retry({page, action, item, attempt, words, body}, kind, retrySave)` after a receipt check.
Return `false` if preparation fails. Keep the draft and the existing status.
For a Review save retry from Studio, load the current card and check its action and recipients.
Use the saved request for delivery retries.
Review sends optional words through the card's send callback, including from the Review draft list.
Use the existing card controls, status, and completion for these retries.
Bind Retry to the latest attempt for the original delivery. Keep a newer edit separate.
Response delivery retries from Studio and the Review draft list require no form.
Send response feedback through `/console/review-delivery-retry`.
Send optional action words through the original Review route with `feedback_retry=1`.
Keep the original signed request fields for optional action words, including the revision and applicable Later value.
Recognize `feedback_retry=1` in stored `reviewDraft.feedbackRetry` when a receipt reports `missing` or `refused`.

Use IndexedDB to serialize retry admission across windows. Store the successor before its POST.
Response delivery reuses the attempt ID. Store a separate admission ID for each POST.
Release a Response delivery admission only when its ID matches. Check the stored version before receipt writes and cleanup.
When IndexedDB fails, apply a receipt to the current view and keep the shared report and admission intact.
Admit no retries until IndexedDB recovers. On recovery, recheck the receipt before writing the result or releasing the lease.
Keep a cancellation pending while IndexedDB is unavailable.
After the lock recovers, cancel the staged successor only if its stored version matches.
Keep Retry on the predecessor when cancellation removes the successor.
Restore an attempt from the current stored report or a receipt.
Keep staged attempts hidden until the POST ends or a receipt confirms their state.
Keep the earlier draft while the successor is unknown. Check the successor before another native send.
Use a confirmed result to transfer the draft to the successor. Keep an earlier attempt's unfinished Bug report.
Keep the native HTTP status for card errors. A successful native Review reply requires an answer and a words result.
Use a server receipt to resolve an uncertain native reply.
Stop automatic checks for each attempt when its own result needs no Bug or identifies a published, closed, or removed Bug.
Check unfinished reports on reload and reconnect. Use a delay of at most 30 seconds between checks.
Keep the draft after Undo or a save that leaves its words unsent. Open an unsent draft in its card.
Send again after Undo as a new attempt.
End draft retention when a receipt confirms the draft's words or the user discards it.
Store a Discard marker by draft ID outside the attempt records. Keep the draft and the existing status if the write fails.
Read the marker before restoring words, writing a result, or admitting Retry.
Tell the attached views about Discard. Keep the marker after report cleanup.
Continue receipt checks and Bug reporting for discarded drafts. Keep newer edits independent.

Use one status line at the action or in its draft entry when the action closes. Include actions without words.
Review keeps its card status line and the separate `Not saved.` line in its open draft list.
Show `Not saved.` on confirmed failure. With a Bug, show `Not saved. Bug N is filed.`
Link the Bug number to its Studio item and use the console overlay where available. Keep the reason with the draft.
Use `Not saved: The save outcome is not known yet.` after an uncertain reply while the check remains unresolved.
Keep the existing Undo display while a hold is pending.
Use `Saved. Delivery failed.` for `part=delivery` and `Saved. Screenshot failed.` for `part=screenshot`.
Add the same Bug sentence when available. For a New item screenshot failure, report with the attempt's draft key.
Show `Retry` only when the result permits it. Check the prior receipt again on Retry and follow its current result.
For a save retry, call `retrySave` with the retained draft and a valid form. This call makes a new attempt ID.
A delivery retry uses the existing page route and saved receipt key. It cannot repeat the write.
Set `retry=delivery` for a screenshot only if the page can retry the screenshot without a second save. Otherwise use `retry=none`.
Successful saves stay silent. Undo keeps the existing Undo feedback and files no Bug.

## 4. Server API

Extend `POST /console/review-save-failure`. Use same-origin, authenticated, URL-encoded requests with one value per field.
Send `page`, `action`, `item`, `token`, `failure_attempt`, and `words_kind`. Send `words` only for `words_kind=words`.
Use `words_kind=no_words` for an action without words. `failure_attempt` is the `AttemptId` of the submitted request.
Verify the report token for the exact page, action, and item before reading the attempt. Keep native POST authorization and revision checks.
Use the recorded words for an admitted attempt. Use submitted report words only for a signed missing attempt, within the page's limits.
Use server reasons for Bug filing. For `missing`, use `The server has no record of this save.`

Return JSON with the following fields. Use `bug={label, href}` for an open Bug and `bug=null` while publication is incomplete.
Add `state=closed` to a closed Bug. Use `state=removed` and an empty `href` when the published List file is absent.
Keep the Bug number in both final states. Preserve the save outcome, failed part, and retry policy, including for legacy Review delivery.

| HTTP | Reply fields |
| --- | --- |
| 200 | `outcome=saved`, `words_saved` |
| 200 | `outcome=refused` or `missing`, `reason`, `retry` (`save` or `none`), `bug` |
| 200 | `outcome=delivery_failed`, `part` (`delivery` or `screenshot`), `words_saved`, `reason`, `retry` (`delivery` or `none`), `bug` |
| 200 | `outcome=unknown` or `undone` |
| 202 | `outcome=pending` |
| 400, 403, 409, 503 | `reason` for bad fields, denied access, mismatched attempt, or unavailable report. No Bug. |

Accept the old Review fields `row`, `token`, `failure_attempt`, `feedback`, and `reason` on the same route during adoption.
Keep the old Review reply format for those callers, including delivery errors in a `saved` reply.
Record `part=delivery` for Review delivery failures.

At setup call `SaveAttempts.register(page, action, authorize, read_receipt, word_limit=limit)` once for each action.
Use the page's limit on the number of characters for `limit`.
The page issues the report token. Reuse a native token if its authorization covers this report scope.
`authorize(item, token) -> bool` checks report access without requiring that the pre-save revision is still current.
`read_receipt(attempt: SaveAttempt) -> SaveOutcome` checks the exact native request and delivery. It performs no save or send.
For a native POST, enter `SaveAttempts.processing(attempt)` after authorization. It admits the write or returns the recorded outcome.
Call `SaveAttempts.finish(attempt, outcome)` with the result.
The report calls `SaveAttempts.outcome(page, action, item, attempt_id, words)` with the verified scope.
Resolve the receipt or persist the missing mark in the same store that admits the POST.
For each held POST path, call `SaveAttempts.register_hold(path, read_request)`.
The reader takes the body bytes and media type. Return `HeldSaveRequest(page, action, item, words, receipt, token)`.
Return `HeldSaveForm.UNREGISTERED` for a form outside the shared path.
The server records the attempt and hold ID before it admits the hold. It binds the digest to the original body bytes.
Record `refused` before replying if the hold file write fails before publication.
The replay carries the attempt ID and hold ID in `X-Review-Save-Attempt` and `X-Undo-Request`.
Process the replay with the same attempt and `from_hold=True`. Use `send_hold` for Undo.

Generalize `review_actions.file_review_save_bug(failure, keeper, members)` in place.
Pass `PageSaveFailure(page, action, item, reason, words, attempt)` and the verified morty keeper and staff snapshot.
Key the cause by canonical page and exact server reason, as in List 495. Record action and item as evidence.
Reuse the existing Bug, List reservation, and attempt key under the keeper lock. Record a repeat at most once per failed attempt.
Reuse an open List item for the cause, including a reopened item. Reuse its Bug while List publication is pending.
The saved native destination or the publication mark proves that publication completed.
A missing file at that destination ends the check.
Keep the Bug for a repeated report of the same failure after closure or removal.
A new attempt ID or a new delivery failure ID can file a new Bug after closure or removal.
Return the native POST result before filing. Confirm the receipt again before filing a Bug for a failed or missing save.
If filing fails, leave the line without a number. A report can recover the same reservation when publication completes.
Treat a filing failure as part of the original report. It cannot start another Bug.

## 5. Page adoption

1. Register the page and action. Keep its native route, authorization, and target identity.
2. Bind the native request key to the attempt before the write. Map its exact receipt to `SaveOutcome`.
3. Call `savePageAction` from the existing form. Use its status line and keep the page's draft and success behavior.
4. Verify refusal, lost replies before and after the write, restart, Undo where applicable, delivery retry, and repeated reports.

**Studio Mark read with words.** Register `studio/read` with `item=<keeper>/L123`.
Use the signed List `request` as the receipt key. Keep the seen update and the words in the native POST.
Keep `mark_read_edit` and its `PageRequest(request, "read", words)`. Check the saved request or `PageFeedback` for that key.
An exact receipt confirms Mark read even if a newer answer is unread. Check the saved notice for the delivery result.
If only delivery failed, use the existing Retry words path. Never mark a newer answer read as part of that retry.

## 6. Ownership

The page owns authorization, validation, the write, the native receipt, delivery, and draft and success behavior.
The shared path owns attempt admission, receipt checks after lost replies, the report queue, the status line, and Bug filing.

## 7. Modules

- `scripts/review_links/save_attempts.py` takes `ReviewSaveAttempts` and its shared record types from `serve.py`.
- `serve.py` keeps the one report route. Page modules supply the adapters. Review keeps its response delivery adapter.
- `page_frame.py` exports `savePageAction`. Move the common parts of `saveReviewAction` and `createReviewSaveReports` there.
- `review_submissions.py` defines `PageSaveFailure` from `ReviewSaveFailure`. `review_actions.py` keeps `file_review_save_bug`.

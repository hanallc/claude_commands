# For you actions

The action store holds steps that only the user can perform now.
Questions and changes remain ordinary Review items.
Open actions show as rows that stop work now in Studio Needs me (List 3193).

`UserAction` is the typed record in `scripts/for_you/action.py`.
Each action uses `~/.local/state/for-you/actions/<uuid>.json` on the console host.
`FOR_YOU_ACTIONS_DIR` selects a fixture folder.
One lock covers deduplication and each atomic file replacement.
Done and withdrawn records remain on disk.

File an action with this command.

```sh
scripts/lib/py -m scripts.for_you.action add \
  --title "The release needs your go" --command Go --tab Release \
  --you-approve "The team can publish the approved image changes." \
  --after-go "The team runs the release checks and publishes the changes if the checks pass." \
  --if-nothing "The release waits while other work continues." \
  --machine natedev --cwd /home/natepiano --requested-by sdlc \
  --reason "Only you can give the release the go." --waits "The release" \
  --concerns admin-console --dedupe-key release-go
```

The add refuses tab directions in the command and sentences that fail the text check.
The three sentences get one refusal by the model in total. After it, only the fixed text rules refuse a sentence.
The Needs me row shows the three sentences above Clear.
When the action names a tab, the row shows its name above the command.
Older actions without the three sentences show their reason.

### Command and rebuild details

`for_you_page.action_details` makes the facts and the rebuild history.
The row shows the request time with its zone.
A time that has no local date shows “Not recorded”.
The reason shows its links and commands.
**Then** explains how the row closes.
When a tab instruction replaces the location, the facts show the machine and working directory.
Command rows show the requester roles. **Stops** names the waiting work.

**Why** lists each rebuild request with its reason, requester and local time.
The row also shows the comparison and a notice if the running revision is unknown.
**Rebuild details** opens the Rebuilds page.

Clear uses the same saved request and receipt as before.
The action store records “Cleared in For you.” as completion evidence.
Clear records the rebuild occurrence and leaves the rebuild requests in place.

### Who requested the action

`ForYouRow.__post_init__` resolves the sender and item for actions, refusal questions, rebuilds and Go requests.
The page shares one staff snapshot and producer map. Count reads skip the producer map.
`for_you_page.card` adds the same sender, item and time block after each layout builds its controls.

Each row shows the requester and how long the request waits. This includes refusal questions and Go requests.
The console resolves a staff ID, a session ID or a unique name against staff records.

- A producer request shows the producer.
- A showrunner request shows the showrunner and producer.
- A unit request shows the unit, showrunner and producer. A worker request starts at its unit.

The unit’s producer mapping takes priority over the showrunner’s mapping.
For a service or an unknown requester, **Asked by** shows the saved name or **Not recorded**.
The **Item** number opens the linked Studio item in a dialog.
Studio distinguishes a failed Go delivery from a message that the sender keeps for later delivery.
Only a failed delivery shows “Not sent”.
Studio Needs me shows open Go requests as Go rows. The sender line includes the mapped producer. The item link opens the request’s item.

### Filing an action

The filer prints the action key and the Needs me URL.
The filer never executes the stored command.
The filer uses the requester and dedupe key to find an open action.
A requester alias can match a stored requester.
The filer updates a changed card and keeps its key, requester, and creation time.
An identical request keeps the existing record.

The refusal scan runs every minute on natedev.
It sends a notice to the unit and its showrunner for each new refusal.
If the permission check refuses a response to the unit's pending refusal, the scan keeps the denial with the original refusal.
It records the time, tool, command and reason. It sends no further notices or reminders for that refusal.
Leave the card open for review. Do nothing more.
One hour after the first notice, the scan checks whether the unit recorded a resume or filed a question.
If the unit made no response attempt, the scan sends one reminder to the unit and its showrunner.
For older notices without a time, the hour starts at the first scan after the update.
Only the unit can file the question for Nate.
Both messages give the command, the reason for the refusal, the refusal ID, and the commands for the unit.
A Tool line names the tool when it is not Bash.
A cut line follows the command when the command is cut.
The scan releases its locks before it sends messages.
The stall watch also reports unresolved permission stops through its existing report.

Run `env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions pending` from the staff session to list refusal IDs.
The unit uses `resumed <refusal-id>` when work continued without the refused action.
This closes each open card that has that refusal ID and records "work resumed".
Use `resumed --all` to close all the unit's refusal cards.
That command also covers refusals through the current time that the scan has yet to read.

A refusal that stops work goes first to the unit's showrunner, which unblocks the unit (List 5663).
The unit files a card only when the action itself waits for Nate and nothing else is left.
The card waits in the Studio; no push goes with it.
Run the following command from the staff session.

```sh
env -C ~/.claude ~/.claude/scripts/lib/py -m scripts.production.refused_actions file <refusal-id> \
  --question "<question?>" --action "<action>" --why "<why>" \
  --answer "<answer>: <effect>" --answer "<answer>: <effect>"
```

The card title asks one question. The paragraph below it gives why the unit tried the action, then the action.
Each answer button sends its label to the unit. The text below the button gives the effect.
Write the question, the action, the why and each effect as plain sentences.
Refused command is closed by default. Open it to see the permission check reason, the tool and the command.
Copy copies the command. The command and the reason show nowhere else on the card.
A card filed before the card fields keeps its command in the same closed detail.
Review and the Studio question card, log row and answered card also keep the command in the closed detail.
`--stopped` and `--cause` are older names of `--action` and `--why`. Filing accepts both names.
The scan cuts a command after `refusal_command_chars` characters or `refusal_command_lines` lines in `config/stall_watch.conf`.
The defaults are 2000 characters and 40 lines.
A cut command shows "The command is cut. N more characters are not shown." below Refused command (with "1 more character is" for one), also when the section is closed.
Below the answers, the Needs me row shows the requester, the linked item, the request time and **Close item**.
Ask question and Later open the right control on the Studio card.
Escape closes the dialog and restores focus to the control in the Needs me row.
The `owner.default` setting in `config/console.conf` assigns standalone questions to `sdlc`.

Filing refuses a second card while a card for the refusal is open.
Filing refuses a card after a card for the refusal has an answer, or after nate closed it.
After a withdrawal by the unit or its producer, the unit can file a new card.

### Refusal answer index

The Needs me rows and count polls read `.refusal-answer-deliveries` in the Review store.
Each entry belongs to one question and delivery. It stores the format version, the `sending` or `failed` state, and the delivery and closeout revisions.
The polls check both revisions from file metadata and leave both records unopened.
A failed card stays visible and requests its error text separately. The server checks the revisions and reads that card's closeout.

Studio updates the index when it saves a refusal answer or changes its delivery or closeout. It removes the entry when delivery completes.
The server clears the scan marker at startup and sets it after it checks existing deliveries and records any repairs.
It logs unreadable records, queues repairs, and continues the scan.
A missing marker or a pending repair makes the refusal count partial.
Background repair retries pending work and checks for restored records and stale or missing entries.

A pending answer restored while the server runs appears after the next background repair pass.
A file change in the Review store starts this pass at the next five-second check.

### Unreadable refusal questions

Filing stops when it cannot read the saved question or an older question that can cover the refusal.
The showrunner gets a refusal notice with the file path.
The filing command also prints the path and the read error to stderr.

On natedev, the default folder is `~/.local/state/showrunner/<owner-id>/questions/`.
If set, `SHOWRUNNER_STATE_DIR` replaces `~/.local/state/showrunner/`.
Check `questions/archive/` and `<owner-id>/archive/` for archived questions.
The file name starts with `question-<asker-id>-refusal-`.

1. Use the path and read error to identify the file.
2. Check that the file is a regular file or has a readable link target.
3. Restore read access to the file and search access to its parent directories if permissions are the cause.
4. Restore a damaged file from backup, or move a known obsolete file outside the question and archive folders.
5. Run the same `refused_actions file` command again from the staff session.

### Refusal scan state

The watch starts when the job or a command first reads a member state without a cutoff.
The scan reads local Claude main and helper transcripts.
The scan matches refusals by staff ID and tool-use ID across sessions.
The refusal ID keeps the staff ID, original session ID, and tool-use ID.
If a new session copies a helper transcript, the scan skips resumed calls.
It updates pending refusals without sending a second notice.
The staff registry retains the outgoing session at each handoff until the scan saves it.
The unit can use refusal IDs from its earlier sessions.
The archive decoder keeps its output between passes while the scan rotates through transcripts.
The decoder releases its slot after two minutes without new bytes.
Later tool results and status messages leave the refusal pending.
`config/stall_watch.conf` sets the scan budget.

Read all retained records with `scripts/lib/py -m scripts.for_you.action list --json`.
Withdraw an action with the following command:

```sh
scripts/lib/py -m scripts.for_you.action withdraw \
  --id action/<uuid> --requested-by sdlc --reason "The request is obsolete."
```

Withdrawal checks the supplied requester against the stored requester.
This local command uses the same trust boundary as other local filers.
The Clear route checks Tailscale access and validates the signed request.
Clear rejects an action if its saved revision differs from the card the user saw.
An update to the decision or tab gives the card a new revision.
The Clear route returns its result in JSON.
The CLI provides no completion command.

`scripts/review_links/for_you.py` returns a `ForYouSnapshot` with typed `ForYouRow` values.
It groups rebuild needs into one row per machine.
The status line on each machine refreshes the comparison cache for its local review server.
Each Needs me row shows the distinct requesters and each distinct nonempty reason.
If all reasons are empty, the row shows the comparison summary when available.
The row shows the rebuild command, its location, Copy and Clear.
Only a rebuild row has a Rebuild details link beside Clear.
Use Tab to select the link and Enter to open Rebuilds in the outer console.
The link keeps the row open.
A comparison without a request shows **Found by the system check**.
An old time without a UTC offset uses UTC.
The Rebuilds page shows `No reason given` for a request without a reason.
The card uses the oldest open request for its age.
Without a request, the card uses the time when the system check first found the rebuild need.
A new comparison card gets a new time.
The requests stay open until the background refresh or the clear command confirms completion.
Completed requests appear on Rebuild details in order of completion, newest first.
Staff names replace known staff IDs for display.
`rebuild.cwd.natedev` and `rebuild.cwd.mac` supply each target machine's rebuild working directory.
The reader preserves `~/` for expansion on the target machine.
`rebuild.repo` remains the evaluation repository.
The reader creates no second rebuild store.
Clear hides a rebuild card for its current expected system path.
A change to that path can show a new card.

A stale comparison or failed machine probe cannot prove completion.
The cache records each machine's probe outcome, last running path, and last evaluated path.
A cache without the per-machine fields adds no rebuilds and becomes due for refresh.
Each evaluated path includes its revision.
An older revision's path gives an unknown comparison and preserves any saved rebuild need.
`UnavailableSource` identifies each failed source.
`KnownOpenCount` counts each open machine row and each open agent action once.
`UnavailableOpenCount` has no count.
If the action store read fails and there is no saved action count, the server returns `available: false` and omits the count.

The shell reads `/console/for-you.json` through the shared reader.
The response gives the Needs me count and identifies unavailable sources.
The Studio menu entry and the phone header show one Needs me count (List 3193).
See the Studio count rules in `review-links.md`.
A row that stops work now leaves the count at the press, and stays out until a new read confirms the result.
The collapsed desktop rail keeps the icon and badge.
The phone header link opens the Studio at `#show=needs-me`.
A `?page=for-you` link opens Needs me and keeps the saved locations of other pages.
Links to individual action and rebuild cards open Needs me.
Without a card key, a Review link with `type=for-you` opens Review with Type All and the requested state.
The default state is Open.
The Needs me rows that stop work now show each open action.
Copy writes the command to the clipboard and leaves the action open.
Unavailable sources names each source once and shows “At least one record could not be read.”
The server logs the full reason on stderr.
Long lines wrap at the row width. A complete read hides the notice.
The group shows Retry when a read fails.
If a store fails, Studio keeps its visible rows from that store and updates the other rows.
If the staff read fails, Studio keeps its Go rows.
The next successful read replaces the rows from that source.
The group names each unreadable refusal item.
The Go rows and the console count use the same List projections.
For a missing projection, both read the full record. A damaged record leaves the other Go rows visible.
A partial read keeps earlier Go rows. If the request has closed, Go reports that it sent nothing.
The readable rows stay, and the count is partial.

The shell uses `page_refresh_seconds` for timed reads.
It pauses the timer while the tab is hidden.
It reads when the tab becomes visible or the window gains focus.
A same-origin page frame can send `for-you-completed` after completion.
The shell accepts that message from its page frames and passes it to the Studio.
If a read is in progress, the shell reads again when it ends.
A refresh preserves focused commands and text selections.

Before the first count, the badge shows no number.
An unknown comparison leaves each readable request and usable comparison in the count.
A transport failure keeps the latest complete count and marks it stale.
A zero count hides the badge.
Studio hides the empty group unless it shows a source failure, a notice or a delivery confirmation.

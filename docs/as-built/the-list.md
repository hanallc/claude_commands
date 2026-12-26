# The List

Each new change uses only the L number of its List item.
The List saves the change text in the first report or in `later_reports`.
The same key identifies its facts in `record_details`.

The List tracks work that needs more than one action.
Each item has a number, owner, producer, and state.
The owner is a showrunner, a unit or a producer (List 1114).
A unit or showrunner can use `the_list.py update` on its own item (List 1674).
It can change only the latest status, next step and ETA.
The List checks the saved owner under the write lock and names the caller in the log.

The Mac runs List, question, investigation, proposal, change, efficiency, picture and unit queue record commands on natedev.
Each command carries the caller’s session ID and starts in the folder `/`, so a relative path finds no file.
natedev cannot read a file of the Mac. Copy the file to natedev first and give its path there.
A process with its own `STAFF_FILE` runs these commands locally on either machine.
The Mac keeps `fire-scheduled`, `plan_tool.py save` without `--item`, the reply to a New item that the Mac sent, local Git and document checks, pane checks, and the registration, timer, log and question migration commands.
`plan_tool.py save` without `--item` takes its numbers from the List of the Mac, so natedev can give the same number to a different item.
A production with its document on the Mac cannot ask a question, because natedev reads the document path on its own disk.
natedev also cannot demote a showrunner with its document, checkout and pane on the Mac.
An open press on the Mac sends no alert, because the alert writes records. The Mac sends the press again, and its log shows the first failure.
The console of the Mac shows the Studio, the questions, the pictures and Settings of natedev, and saves there.
The Mac also keeps a copy of the theme and the Undo time for its own pages, for example Accounts and Builds.
If natedev does not answer, the command prints the error and exits with a nonzero code.
If the Mac cannot connect to natedev, the command ends after the short connect limit and says that nothing was sent.
For one minute after that, each command gives the same answer at once (`peer.not_reached_seconds`).
After the time limit, or when the connection breaks, the result is not known. Read the record before you repeat the command.
It leaves local records unchanged.
The session start text, the stop hook, the units table and `plan_tool.py format` ask natedev for the work of an owner.
When natedev is off, the session start text and the stop hook show nothing and use the short connect limit.
A rename on the Mac changes the unit names in the List and the queues, and the name of the change list, on natedev.
The Mac keeps the old name in its rename notice until natedev has the new name. The next rename run finishes the work.
A wrap on the Mac first moves the open filings on natedev. Then it removes the local state.
A fast track on the Mac saves its delivery and its changes on natedev before main moves. natedev gets the commit from the Mac copy.
The style tools of the Mac send each decision write to natedev.
A decision that natedev makes comes to the Mac with the notes. Until then the finding stays held, and the next run adds it.
See [Unit work queue](showrunner-automation.md#unit-work-queue).
`item_steps.py` sends each step of a Mac unit to natedev. `style_item.py` sends the ticket count from the Mac ledger.
If this send fails, the unit tool prints the error and continues.

## The cull report and the New list

Run these commands from the repository root. Keep the reports outside the List store.

1. Create the cull report.

   ```sh
   scripts/lib/py scripts/production/cull_report.py cull --next ~/.claude/docs/plans --asked asked.txt --words words.txt --out cull.md
   ```

2. Read each item or plan line.
3. Enter `keep as a Proposal` or `close` in each Answer cell.
4. Enter the reason in the same row.
5. Check the report.

   ```sh
   scripts/lib/py scripts/production/cull_report.py check cull.md
   ```

6. Create the New list.

   ```sh
   scripts/lib/py scripts/production/cull_report.py new --out new.md
   ```

The cull counts each item outside Closed. It compares the totals with the counts from Dec 5.
A Proposal with the `efficiency` tag counts in both totals. It has one row under Proposals.
The report counts Proposals that nate requested but gives them no rows.
Two moves saved nate as the requester of each Proposal that they made: `moved from Review` and `efficiency ledger`.
These saved requesters prove nothing, thus each of these Proposals has a row with `requester not known`.
When the original record shows that nate asked, put the item number and the words of the record on one line of the `--asked` file.
The report then gives the item no row. It shows the words above the tables.
When nate only answered questions about the Proposal, put the line in the `--words` file.
The item keeps its row, and the Requester cell shows the words.

Supply `--next` once for each folder. The tool reads lines that start with `- [ ]` in each `*-next.md` file.
Git blame supplies the author time for each line. Outside Git, the tool uses the file modification time.
The reports show the time in nate's zone. Age counts full days since the item opened or the line changed.
An item without an opening time shows `Unknown`.

Keep the counts and source comments when you edit the report.
The check names missing rows and incomplete decisions. It returns 1 for errors and 0 for a complete report.
The New list groups New items by owner and excludes Questions.
Neither command changes the List. A failed read leaves the previous report intact.

## List pages

Each List page calls `workflow.read()` once per build.
It uses the words in `config/workflow.conf` for each state, mark and type that it shows.
Records, `data-` attributes, form values, search keys and script maps keep their fixed values.

The List flushes records to disk but replaces rebuildable index entries atomically without a disk flush.
The live server serves pages while a background worker repairs the index.
The Delivered page keeps drafts until the first complete scan.
The fixture server repairs the index before it serves pages.

The time zone and any allowance stamp must match.
The reader skips the record for a version 19 entry with the current record stamp.
For a version 19 entry with a different stamp, the reader compares the record's SHA-256 with the saved revision.
If they match, it reuses the entry with the new stamp.
Version 19 names the New items that wait for a first answer and the open questions on changes.
Each new version makes the background worker build every older entry again from its record.
Until then, a page shows an entry of version 14 or later if its stamp or its saved revision matches the record.
The saved unread mark must also agree with the Studio unread time. The open card draws its detail again after the repair.
For an entry before version 14, the reader builds the row from the record.
The row stores delivery IDs for answers. Studio checks the Go ledger for their current status when it displays an open item.
The reader caches the result until the record or the entry changes.
For a stale row, the reader builds the display from the record.
The worker updates each entry under a separate lock. It reuses the data of a version 19 entry with a matching revision.

Writers take the question owner lock first, then the destination lock, then the List lock.
A writer that already holds the destination lock tries the owner lock without waiting.
A List message save takes its question locks before the owner lock.
A close of a staff question or a Studio refusal takes the locks of the Changes before the owner lock, also when the item has no Change.
Turn into takes them in the same way for a Studio refusal.
These are the Review delivery lock, the Review folder lock and the image lock, in this order, as a page action takes them.
A writer that holds an owner lock tries a question lock without waiting.
A writer with only the List lock takes the owner lock second, also without waiting.
If the owner lock is busy, the error names the item and owner and asks the caller to retry.

If the configured List folder has no such item, an owner update uses a unique legacy folder that holds it.
The owner update counts links to the same folder once.
It reads and saves the item with the physical folder's keeper.
When no keeper's List folder is the physical folder, it keeps the keeper whose link it followed.
The owner cannot select a folder with `--keeper`.
The owner can set `--title` one time, on an item that nate filed with New item.
If a log entry has a title that differs from the filed title, the List refuses the full update.
An owner or producer update marks a work item unread.
On a Question, a field update from the owner or producer leaves the unread mark and unread updates unchanged.
The List sends no message for this update.
The item producer can also update the other fields that `the_list.py update` permits for producers.
Morty can update any item with its full set of update fields.
Producers and Morty must use `--keeper` to update an item in a legacy folder.
Use `the_list.py update --description "<text>"` to save the Description as the item's producer or Morty (List 2272).
The command trims the text and refuses an empty Description.
The CLI checks the text and uses the character limit for the latest status.
Studio and the CLI save line breaks as LF.
The CLI checks that the encoded Studio form can hold the saved Description and a one-character replacement.
The update logs the producer's name or Morty's `--source`.
Only nate can change a Description that he saved in Studio.
Before the first save, Description shows the report words or the words that filed the item.
The words of a published change are not report words.
A List CLI `add` or `update` draft gets one refusal in total, over all fields of the item.
Each caller has its own draft, so the save of another caller does not clear the refusal.
A refusal by a length limit, a fixed text rule or the model counts as that refusal.
That refusal names the findings of all sent fields. Each finding starts with its field name.
Its end names the length limit of each text field and each fixed rule, so the corrected call can keep them. A limit that cannot be read is left out.
After the refusal, later calls skip model review for all fields of the item.
A successful `update` clears the refusals of the fields it sends. A refused field that the call omits keeps its refusal.
Each new item of a caller has its own `add` draft, and the title identifies it.
An `add` with another title skips model review if it shares a text with a refused draft.
It also skips review if the owner, unit, type, requester and related items match within `refused_add.settings_keep_minutes` minutes of that draft’s last refusal.
Settings without a refusal time do not match. Text matches have no time limit.
A save or refusal with another title takes only the shared texts. The earlier draft keeps its settings while any text remains.
A successful `add` clears all refusals of the draft with its title.
After one refusal, `add` and `update` skip the three-sentence rule. All other fixed rules and length limits apply on every call.
After model feedback, repeat `/new_item`, List `add`, or Change `add` with the same or revised words.
For Change `add` with an explicit `--request-id`, keep that ID on the repeat.
The New item page and `/new_item` keep nate's words as the description. They skip the title limit and text review for his words.
For a session's own words, `/new_item` skips both checks for a Bug, Enhancement or Feature.
For other types, the model sees the title once. A refusal includes the title findings, the model findings, the title limit and the fixed rules.
A fixed-rule refusal also gives the model feedback, so one edit can fix all findings. The next call that keeps the limits and rules saves.
The sentence count reads a quoted screen text as one word, so a "?" inside the quote ends no sentence.
The fixed text rules and length limits apply on each call. A successful save clears the refusal.
A model refusal also names every fixed rule, so a second refusal of the edited draft names no new rule.
An `ask` draft gets one refusal too. That refusal names the findings of the question, each choice answer, `--then`, `--stops` and the command limit.
For a choice, it also names a different Needs me sentence on the item.
When a new `ask` repeats a what, why or stops text of an earlier ask on the item, the model gives no finding on that text. New words get the review one time.
Review answers use the saved item and exchange as the draft identity.
Image captions, change text, nightly candidates, and For You decision text also use the shared check.
The image caption check covers the title, Look for lines, picture names, and all three review answers together.
Only the linked List number can appear in the caption.
The List commands save the unit name when `add` or `update` receives a known unit staff ID.
The List keeps any other unit text as written.
Studio and List show the staff name for a stored unit ID when the staff snapshot has that row.
With the new model, an After link changes no mark. Blocked means that the next step names work without an item.
A new After link to an open item moves a Working item to place 1 in its owner's queue.
The List clears the work group. This rule includes Tasks.
The page and `update --blocked-by 531:Delivered` use the same rule.
An explicit Working state in the update keeps a Working Bug in that state.
A link to a completed item leaves the state unchanged. A Question keeps its state.
A waiting Task stays Queued when its type changes.
A change to Task removes Blocked only when links alone explain the mark.
If the same edit changes the next step and keeps Blocked, the mark stays.
With the old model, an open After link can set Blocked. The end of the wait clears it.
The old model starts an item when only completed After links hold it.
A start delay sends that item to Scheduled. Both models clear the delay when the last After link goes.

With the new model, `scripts/production/followers.py` checks each wait.
Each dependency of a Task counts, with any condition. Other items must have only After links.
Questions do not follow other items.
The wait ends when the last item before it enters Delivered or Closed.
Closing a Delivered item keeps its delivery time. If the log has no change, the List uses the close time.
A later link change or manual move to Queued excludes an earlier end.
The new model omits unchanged `blocked_by` values from the update log.
A move to Queued at the end of the wait keeps that end until the List saves the notice.
Removing the last open dependency also ends the wait in the same write.
The start notice lists finished items as done and identifies removed links to open items.

- An item loses Blocked when After links alone explain the mark. Its owner gets the notice.
- When the next step names other work, a Queued item keeps Blocked and gets no notice until its owner removes the mark.
- A Queued Task without Blocked starts at once. A start delay sends it to Scheduled.
  With a `not_before` time and a start delay, it starts at the later time. The start clears both.
- If the links remain, the scheduled job checks the Task after the owner removes Blocked.
  The job moves the Task to Scheduled for a future `not_before` time. Otherwise it starts the Task at once.
  The job clears `not_before` in both cases.
- If the owner removes the last link while Blocked remains, the Task stays Queued.
  The owner removes Blocked and starts the Task like other Queued work.
- Other Queued items keep their places.
- A Working item with Blocked moves to the end of its owner's queue.
- A New item stays New and gets no message.

When an item does not start, the List adds the delay to the time of the change. It saves the later of that time and `not_before` in `not_before`.
It clears `start_delay_hours`.
**Work on now** clears Paused and Blocked. A later end leaves the item Working.

The List saves a `follower-start` notice with the result and then sends it to the owner.
A close, a Turn into, the filing of an answer source and a read on the page send it after they release their own locks, also if they fail after the write. A lock of their caller can still be held.
A missing owner prevents the notice. A hold prevents it only if the item stays Queued.
A Task that starts or becomes Scheduled gets its notice even if it has a mark.
The message names the items before it and gives the state or start time.
A pending notice keeps its key for a retry. The new model keeps the sent notice in the log.
The notice ends when the sender delivers it, or skips a repeat because an earlier copy arrived.
A kept or queued copy, a refusal, a failure or no answer leaves it pending (List 6107).
The page hides the sent notice and its links.
A repeat of close can handle a missed end without a second message.
A failed follower edit does not stop the List from checking the other followers.

When you open an item, Studio shows its Sequence. The heading gives the step number, the number of steps and the plan number, if any.
For an item of a Plan, the heading also gives the closed count, for example “14 of 31 closed”. It counts all items of the Plan, also those outside the Sequence.
`plan_state.PlanIndex` collects member numbers and closed counts in one pass over the List index.
In the new model, an item detail also reads the members of each Plan in the Sequence.
The frame scrolls in both directions. It opens at the current item and grows to a maximum height of 640 pixels.
A refresh keeps the scroll position and the stack setting. A new opening starts at the current item.

The stack on the left counts the items in consecutive completed steps from step 1.
A step is complete when each visible item is Delivered or Closed. A missing item keeps the step open.
The first incomplete step shows “now”. Later completed steps stay in place.
Press the stack to show or hide its steps. It opens automatically if it contains the current item.

Each card shows the item number, owner, title, state badges and type icon when available.
In the new model, the Plan card uses the state that `plan_state.counted` calculates for the row.
That state sets the badge and color and determines whether the Plan completes its part of the step.
In the old model, the card uses the saved state.
An active card shows its ETA or “No ETA yet”. Each time includes the zone.
The current item keeps its start delay control when it has an After link and remains open.
Other cards show their delays, waits and checks when applicable.
With the new model, a New, Queued or Blocked card shows **After item 531** or **After items 371 and 372** while it waits.
With the old model, a Blocked or Paused card, or a card with a start delay, shows **Waits for item 531** or its delay.

Focus a step or point to it to show its two + buttons.
Use + in the label to add an item in parallel. Use + on the arrow to add an item after the step.
Focus a card or point to it to show Unlink. Touch screens show these controls without a hover.
Unlink hides the item during the Undo period. The stack excludes hidden items.

The Sequence uses the connected group of After and Related links.
An After link is a `blocked_by` entry with the condition Delivered.
A Related link is a `related_to` entry.
Each After link places the waiting item in a later step.
An item with only Related links joins the step of its nearest item with an After link.
A group with only Related links has one step.
`the_list.save_sequence_add` saves links on the added item.
Add after sets an After link to each item in the selected step.
Add in parallel checks that the new item and all items in the selected step will share that step.
It saves a Related link to a readable item in that step.
`the_list.save_sequence_unlink` removes the links to and from the removed item.
If removal splits a group, a readable item gets Related links to keep its other members in the group.
The writes check the links shown by the page.
Each changed record keeps its request receipt for a retry.
If an unlink write fails, the List tries to restore every record it tried to write before it releases the lock.
The error names each record the List could not restore.

Bug, Enhancement, Feature, Investigation, Change, and Validation use one report workflow.
The report type names the work in the List details.
The details keep the user's words and the source evidence.
The item shows when it entered its current state.

Studio reuses each producer's availability check for `list.producer_availability_seconds`.
A session change requires a new check.
A page waits a maximum of 0.5 seconds for a new check, then it shows the last known answer.
A question on a linked work card uses the same conversation as a question on the List item.
The List saves the words and the recipient before delivery.
The recipient uses `the_list.py answer` with the item, keeper and question ID.
The same command takes the ID of a waiting question on a change that the item holds.
The same command answers what nate sent from New item: a question, a Bug, an Investigation or a Proposal. The ID is the one that the order and the message show. It needs no password. The saved author is the agent that ran the command. Without an active List producer there is no List item, and the message has the `change_page.py answer-question` command with the full key. That command uses the same check. Each agent on the route of the New item can answer it. An agent that had the New item can also answer it after the route changes. The command refuses each other agent. The agent that nate asked is the assignee that nate chose in New item, or else the owner of the native record. The route of each kind starts at the asked agent. If the item has another assignee now, that assignee is first and the asked agent is second. The owner of the native record is next, because it is the producer that nate sent the item to. If the asked agent is that owner, the producer of the asked agent in the producer map is next. The holder of the duty `missing-agent-questions` is last. An agent that is not at work has no place on the route. The List producer takes the last place when no one, or more than one agent, holds the duty. The first saved answer stays. A second agent gets a refusal that names the agent that answered. A question on the item can have the same ID as a question from New item. The answer goes to the question that is open. When both are open, an agent that can answer the question from New item answers it first. A repeat of that answer saves nothing more. When two questions have the same ID, the output of the command names the question that got the answer.
Each follow-up of nate on a report has its own ID: `<id>-2`, then `<id>-3`. A follow-up of a question on the List is a List question, for example `Q1`. A command that names an answered wait saves nothing. A question on the card of a report replaces the report, and the refusal names the ID of that question while it is open. After its answer, the report gets no answer command. An unknown ID gets the ID of each open wait, on an item in any state.
A refusal of an answer prints the reason, the words of the answer and the command for each open wait. When no wait is open, it says so. A caller with no staff row gets the same output. When the item cannot be read, the output has the command that was refused.
When the Mac gets no reply from natedev, the output also has the words and the command.
The conversation gives the recipient the turn until the reply arrives.
An open question on another card can keep the turn with its recipient.

Ask checks live availability before it saves a new question.
It uses the producer when available and the List producer otherwise.
Ask a follow-up sends to the item owner. If the owner is unavailable, it sends to the List producer.
Mark read with words and Tell use the same recipient in the same box.
A question stays Working while it waits for the reply.
These agents can answer a question on a List item: the saved recipient, the assignee of the item, the producer of the item and the List producer. The command refuses each other agent.
These agents can answer a question on a change:

- each saved recipient of a question on a change of the same List item
- the unit in the Producer cell, its showrunner and its producer
- the agent that has the change on its card
- each agent that nate asked to check the change
- the assignee and the producer of its List item
- the List producer

Each command for an answer on a change uses this check. The saved author is the agent that ran the command.

A question of Nate with no answer sends two urgent orders. This applies to a question on a List item and a question on an open change. What nate sent from New item goes along its route: a question, a Bug, an Investigation and a Proposal use the same agents, the same times, the same retry and the same Late mark. The points below about a question from New item apply to all four kinds.

- The first order goes to the agent that the page names, after `question_answer.owner_minutes`. This agent is the saved recipient of the question.
- The second order goes `question_answer.producer_minutes` after the first one. For a question on a List item, the producer of the item gets it. If the producer had the first order, the assignee of the item gets the second one.
- For a change, the first order goes to the saved recipient. If there is no saved recipient, or if it is not at work, the producer of the List item gets the first order. If that producer is not at work, the List producer gets it.
- For a change, the second order goes to the unit in the Producer cell, because that unit knows the change. If the unit is retired or exited, its showrunner gets the order.
- For a change, there is only the first order when both orders have the same agent, or when no unit is at work. After the second wait, the job then writes the receipt of the second order and sends nothing. So the question shows Late, and a unit that is at work again later gets no order.
- The wait on a change starts at the hand-over time of the question. Each new question has this time. If the time is absent or bad, the question is old: the first order goes at once and its text shows no time.
- For a question from New item, the first agent of the route gets one order after `question_answer.owner_minutes`. After `question_answer.producer_minutes` more with no answer, the question goes on to the next agent of the route. Each later agent also has `question_answer.producer_minutes`. The last agent keeps the question.
- A question from New item goes on at once when its present agent is not available: the agent has no place on the route, or two checks find its session stopped. A session that natedev cannot check counts as live. An agent that left the staff has no place on the route.
- After an owner change of the item, the new assignee is the first agent of the route of what nate sent from New item. The agent that nate asked stays second. A wait that runs keeps its start time. If the asked agent or an earlier assignee has the question, the new assignee gets an order at once and has its own wait. The question then goes on to the agents that did not have it. If an agent after the asked agent has the question, the new assignee gets no order, but it can answer. When nate chose no assignee, the asked agent is the producer that got the item. So the new assignee gets an order at once when that producer has the question.
- When a question from New item goes on, the next agent gets one order. The order says why the question went on, for example that the item has a new owner, and it has the full question and the answer command. The question never goes back to an agent that had it. If the present agent has no place on the route, the first agent of the route that did not have the question gets it.
- The job tries a failed order for a question from New item again at each run, until the order is delivered or the question goes on. A pending result counts as a failed send. When the wait of an agent ends, the question goes on, also when its order was not delivered. The last agent has no next agent, so the job tries its order until it is delivered or the question has an answer. When the delivery of one order stays unconfirmed, `send.py` sends no more copies after `delivery_tries` attempts (`config/review_links.conf`). Each later try then gives a failed result.
- After the second order, the item shows Late until the question has an answer. This is also true for a question on a change of the item, after the changes moved to the List. A row on the List page reads the IDs of these questions from `waiting_change_question_ids` in its saved projection. A question from New item shows Late when it goes on because of no answer, or when the wait of its present agent ends after an earlier agent was not available. It also shows Late when nate asked the only agent of the route and the wait after its order ends. The wait of an agent starts at the first try of its order, and it starts again when the order is delivered. So the item also shows Late when each send fails. A row on the List page reads the waiting question IDs from `waiting_question_ids` in its saved projection, and the agent that nate asked from `asked_agent`.
- An answered or withdrawn question gets no order. A question on a List item gets no order when the item is closed or parked.
- While an agent has an open question to nate on the item, what nate sent from New item gets no order and does not show Late, because the turn is with nate. Only a question that the agent asked after nate sent the question or the report counts. The record of a staff question has its time in whole minutes, so one from the same minute also counts. An older one is other work: it stops no order, and its answer starts no new wait. A choice also counts as such a question. Found work, a Go and an approval do not count. The page still names the present agent. For a Bug, an Investigation or a Proposal, the Waiting reason on its card names that agent. When nate answers, or the agent withdraws the question, the present agent has its full wait again from that time, and the item is not Late. An order that was not delivered before that time does not count. Its agent gets the order after the new wait. When the item gets a new owner before that wait ends, the new owner also gets its order after that wait.
- The route of a Bug, an Investigation and a Proposal starts at Dec 25 2026 17:00 +07. A report that nate sent before that time gets no order and does not show Late, because the agents already had it. A Proposal file has only its day. A day before the day of the List item counts as the start of that day. The route also reads the open time of the List item, so a report added to an item from before the start gets no order. An answer to an older report still saves. A question has no start time.
- Only the four kinds get orders. An Enhancement, a Feature or a Task gets no order and no Late, but the same command answers it.
- The orders for a Bug, an Investigation or a Proposal stop when an agent took the item. An agent took it when it has a first answer, or when its state is not New. A Proposal that has a decision gets no order. An item that nate did not request gets no order. A follow-up on a report gives no order. A report gets no order when nate asked a List question on its card, because that question replaces the report and gets its own orders.
- The order names the kind. For a Bug, an Investigation or a Proposal it also says how to answer: with the result or a decision, and with no receipt. It says that the first answer ends the wait, and that the state Working or Queued takes the item. The first message of these kinds has the same text before its command when the report is on the List (`_REPORT_ANSWER_GUIDE`). The copy to the assignee also has it when the copy has the command. A question, a follow-up on a report and a report with no List item do not have this text. A report with no List item has no state to set.
- A question on a change gets no order when the change has a verdict or its List item is parked.
- **Send feedback** on a linked change returns the whole item to **Working** with **No ETA yet**.
  The next step says “The team answers your feedback.”
  The saved ETA replaces any retired ETA value. The reminder job reads **No ETA yet**.
  The item log holds a `change-feedback` request receipt for each press.
  Only the newest feedback still with the team can cause urgent orders for a finish time.
  A press does not count if the change later gets a verdict or someone withdraws it.
  When a change reopens, a copy of an earlier verdict does not end the feedback.
  The owner gets the first order after `question_answer.owner_minutes`.
  The producer gets the second order `question_answer.producer_minutes` after the first order.
  If the owner is unavailable, the List producer gets the first order.
  The job uses the List question rules for the second agent, including when one agent has both roles.
  The job keeps receipts in `.question-reminders` and adds no Late mark.
  A queued item still gets orders. A parked item gets no order.
  A date or time for the ETA ends the orders for that press, even if the team clears the ETA later.
  Delivery, closure, a verdict or withdrawal also ends the orders.
  Feedback without an item receipt causes no state change and no order.
- A change with no List item, or with an item that cannot be read, still gets both orders. The first one then goes to the producer of the unit in the producer map, else to the List producer.
- A fault in the change read does not stop the orders for List items. A damaged conversation stops only the orders of its own item.
- `.question-reminders/<item>-<question id>-<owner or producer>` in the List folder records each sent order for a question on a List item or a change. The name with `owner` is for the first order, and the name with `producer` is for the second order. A change uses the number of its List item. A change with no item uses its key, for example `linus-C12`.
- `.question-reminders/<item>-<question id>-route` records a question from New item: the time when the wait of its present agent started, `late` or `waiting`, and the agents of the question in order. While the order to the present agent is not delivered, a second line has the reason for the order. If this file is absent, the job makes it from the owner, producer and next-agent receipts of the question. The owner receipt is for the order to the producer that nate sent the question to. If the job cannot read this file, or its time is in the future, the job does the same. With no such receipts, the question starts its route again. The key of an order names the question and the agent, so `send.py` drops a second copy of an order that it delivered. If the job cannot write a file of the question, it reports the fault and sends the order that is due. The question cannot go further along its route, and the item cannot start to show Late, until the job can write the file.
- When `.routes.json` has `changes` as moved, the job does not read the change tables. The move keeps the question ID and puts the question in the conversation of the same item. The receipt name stays the same, so no second order comes after the move. The job then reads each open question on a change from that conversation. An answer, a cancel or a verdict ends its orders. A parked item gets none. A close of the item gives each of its open changes a verdict, and that ends their questions. A question that still waits on a change of a Closed item keeps its orders. The job copies the receipts also when the change has no unit at work. If a change had no item in its table, its receipts have the change key. The job copies them to the name of the item, so no second order comes.

The producer starts work in Working.
After testing, the producer sets Delivered and records one line on how to check the result.
The Delivered chip shows those instructions with **Works** and **Not fixed**.
**Works** sets Closed with the closing words `Works` and writes the fixed Done status.
How is the repair instruction. When is the time the item became Delivered. Proof is the time nate pressed Works.
A record from before item 941 reads Repaired as Delivered and Done as Closed at its last update.
**Not fixed** sets Working and sends the user's words to the owner and producer.
A producer records Not fixed said outside the Studio with `the_list.py not-fixed`. The latest status quotes the user's words.

With the changes route at `moved`, a Change report holds the publication text.
The item stores the link in `reviews` and the change details in `record_details` under the same key.
The details include the check, picture ID, urgency, original producer and verdict.
The optional `routing_producer` field supplies the Producer cell after a transfer of responsibility.
The `earlier_verdicts` field keeps each previous pair of verdict words and date once.
The `earlier_validations` field keeps all the facts for each previous validation attempt by ID.
The `result` field of a validation keeps the words of a failed check.
Each new change stores the full merge hash, request ID and original entry number.
The writer uses these values to resume a publication after an interruption.
Reports from one request share a submission scope.
The report kind and key identify each report.
The item log keeps review events by key.
Review reads verdicts from the details and the item log.
A receipt and its verdict identify one attempt, even when Review also recorded that attempt.
An unchecked or failed change keeps the item open when nate finishes another report.
The item keeps questions and replies in filed exchanges and the conversation.
The producer of the item is the recipient of a waiting change question. The conversation turn follows the usual List rule.
Each validation keeps its own attempt ID and result. A repeat of a validation gives that saved result.
**Ask showrunner to check** goes to an open item that holds the change or an earlier check request for it.
If no such item is open, the request files a new item for the showrunner. The Closed item keeps the change.
The new item has the title **Check the change "<title of the change>"**. An open item keeps its title.
A completed publication deletes the file of its own request. An older file of the same request stays with the mark `complete`.
A transfer moves the report, details, link, events, exchanges and read marks together.
A join or rename keeps the original key and list name for retries.
A withdrawal keeps the history and destination.
If a merge never reaches main, Review withdraws its eligible changes and keeps their links, reports, details and history.
Review keeps a change with a verdict or a pending verdict message.
The old changes command writes nothing on this route.

With the changes route at `source`, Review files a Change when the user sends feedback or returns the change to a team.
**Ask showrunner to check** files a Validation with the showrunner as owner.
The native record keeps the reply and the source log.
Standalone change review links file the same reports.
Review files a **Does not work** report before it saves the verdict.
Review files on the item that holds the review key.
On the source route, a close records a decline for an open Efficiency or Proposal report.
A new owner records an approval. A failed record write leaves the saved item intact and prints a warning.
On the moved proposal route, a close and an owner change affect only the List item.
Neither action changes the proposal approval.

If no item holds the key, Review uses the `Item` cell when it names an open item.
If the cell has no open item, Review uses an open report for the same change or creates an item.
When Review adds a report to an item, it keeps the New, Working, and Closed states.
An item in any other state moves to Working.
A retry updates the Change report with the same source key.
If List filing fails, the user can submit the verdict again.
The current review key identifies the report across retries.
A change review row stores its primary List item number in its Item cell.
The change review writer saves the row key in that item's `reviews` field.
A List link assigns a change review row key to one item.
The same List write removes that key from other items.
Report filing keeps existing review links on their items.
When a Review action files on the new holder, it updates the saved `Item` cell.
A join records that it moved the List links for an old key.
Publication can then reuse a link added after the join.
The link can point to an open or Closed item.
The item in the `Item` cell records the user's **Does not work** words in its log.
An item with a report for another source keeps that report.
A report for the same row stays on its original item. With the changes on the List, a check request is the exception: it goes only to an open item.
When a join moves a change row, it updates the review key used for its reports and verdicts.
It also updates the keys in each "Linked reviews" and "Unlinked reviews" log event.
The Studio shows such an event in plain words from `history_links.py`, without the key and the source.
It names the title of the change, the different item that holds the record, or the kind of the record.
A history line keeps the old title of a linked item until the next load of the page.
Plain log notes keep their old text.
Each report keeps its original evidence key in storage.
Destination rows keep their numbers in a join, so an old destination key never names another change.
A source row takes a new number when the destination used that number.
A dropped duplicate row gives its number to the retained row.
A join keeps a same-title row as its own row when either row is the evidence of a List report.
Then each report shows only its own reply and check result.
A reply or verdict command written before a join follows `joined_rows` to the moved row.
If a join drops a duplicate row, it uses the holder of the retained row's original key.
If the retained row's original key has no holder, the joined row has no holder.
The retained row keeps its own `Item` cell.
The join skips unreadable List records with no known link to the joined rows.
If an unreadable item names any joined row in its review links, the join stops before it saves any changes.
The add request ID follows the row through a join.
The `unlink` command can remove the review key from the item in the `Item` cell.
The backfill reports proposed item links without writing files.
When standalone Review files a report, it clears the **Needs me** mark.
A **Delivered** item moves to **Working**.
If the verdict save fails, the next attempt updates the report with the new verdict words.
A failed validation shows the validator's words under **Validation result** on the item with the Validation report.
The item with the report shows its reply regardless of the review link location.

The Studio shows a **Changes** section after **Done when** on an open item with linked changes.
The section counts **Works** verdicts and changes closed by the backfill.
A withdrawn change has no row in the section and no part in its count. The item log keeps the change and its withdrawal.
If the page reads each linked change as a withdrawn change of the item, the section shows only "Each change was withdrawn."
An unread answer of a withdrawn change shows as a reply of the item with the title of the change. **Mark read** clears it.
**Mark read** saves the read mark of each moved change in the item with the same write.
Both verdicts stay available while a change waits for a reply.
A verdict ends a pending showrunner check.
An open question can still receive its reply after either verdict.
**Works** closes the change and keeps the List item in its current state.
A close command and an answer of nate that closes a question save **Works** on each linked change without a verdict.
A withdrawn question gives no verdict, so its changes still ask for a check.
When the item holds its changes, the List saves the verdicts and the close in one write.
For change tables, the List checks that the item is still closed before it saves the verdicts.
The change log shows `nate` for a Studio close or a page answer.
When an agent records his answer in a session, the log shows `nate, recorded by <agent name>`.
When an agent closes an item directly, the log shows the agent name.
The writer releases the locks in the outermost scope before it clears checks and scratch folders.
If one verdict or cleanup fails, the List reports the cause and continues with the next change.
The item stays closed.
**Does not work** keeps the change open and returns the List item to **Working**.
The next step says “The team repairs the change.”
Both actions set the next step in the same write, even when the item is already **Working**.
A retry keeps any next step that the team wrote after the press.
If a save stops after the verdict, recovery keeps any next step that the team wrote after that verdict.
Both actions record the removal of **Needs me** separately from the next step.
If only an **After** link blocks the item, the **Blocked** mark clears when the dependency ends.
The List shows a failed standalone Review verdict as an open change.
A verdict preserves the linked change's image and other row fields.
Each new **Does not work** verdict sends the user's words to the item owner and producer, even when the words repeat.
Each verdict record sends the words once.
The linked item dialog updates the selected thumb, the count of closed changes, and the item state after the save.
While the dialog is open, List refreshes update its Changes section and keep the current draft.
The change card keeps each question and shows its answer below it, including questions from older logs.
A follow-up preserves the earlier exchange and its saved read state.
An unread change answer marks the change and the List item with **New answer**.
An unparked item appears under **Answers** until the user selects **Mark read** on the item.
**Mark read** reads the item's answers and the linked change answers shown on the item.
Reading a linked change answer keeps the item state and saves no next-step notice.
When a save fails with a refusal, the linked item dialog refreshes in place and keeps the draft.
After a title conflict, the next save uses the current title as its starting value.
A title states the work to do. A Bug title states the fix.
An Enhancement title states the new ability. Put results and details in the status.
The List checks new and changed titles against `max_chars.title`. The default limit is 200 characters.
New item makes the title from the first line with words.
New item saves the full text. The byte limit applies to the whole request.
The title limit is 100 characters for a Question and 120 for other types.
If the line exceeds the limit, the List ends the title at a full word and adds an ellipsis.
If no word fits, the List cuts the first word. The limit includes the ellipsis.
If nate chose a showrunner or a unit as the assignee, the New item message asks that assignee for a short summary title. If not, it asks the producer.
A Scheduled item uses the same title rule for its instruction. Its description and run keep the full instruction.
The start must be a valid future time. `--preview` checks the start and repeat without saving.

| Type | Bad title | Good title |
| --- | --- | --- |
| Bug | Bug: more than one start route exists for a Codex worker | Bug: allow only one start route for a Codex worker |
| Enhancement | Enhancement: the List shows only open items | Enhancement: add a filter for closed List items |

A Question that waits for nate offers **Mark read** when either source has an unread answer.
On an open item, the latest answer to a Studio question shows above **Latest status**, with its author, time, and text.
The answer stays visible after **Mark read**. The folded Log keeps the history.
The List refuses **Mark read** if a new answer arrives after the form loads.
A parked item with an unread change answer appears under **Needs me**.

The history move uses the same message writer and turn rule.
It keeps the original read marks and pending send IDs.
The List item keeps the source evidence in `question_history`.
The tool saves these records only in `question_history` as evidence.

- Review asks and outstanding history lines
- Answer receipts, feedback records and picture answer files
- Delivery metadata and the original Review logs

Each delivery question must match a separate Ask in the conversation.
The tool checks message IDs and slot IDs first. It compares words for older records without a matching ID.
Only an Answer or Reply to that Ask can confirm the answer.
The tool lists unresolved staff replies and conflicting exchange IDs in `failures.json`.
It skips the entire List item when a linked note fails this check.
It keeps a superseded original question in the conversation as a closed question.
A saved reply link proves the order of a single question and answer when the times are missing.
A record without a verified message order stays in the archive if the writer cannot save the item.
See the history move instructions in `review-links.md`.

Staff, Studio, refusal cards and the workflow scan use the List writer to create questions.
Each new question uses its List number (`L<number>`) for registration, submissions and replies.
The writer leaves the Q sequence unchanged. Each old Q number still identifies its original question.

The owner index at `list-question-links/<owner>/<question number>` contains the store owner and filename.
Review can record replies to existing questions in the recipient’s `unallocated-list` folder while the keeper is absent.
Review gives no public List receipt while the keeper is absent.
When the keeper returns, recovery publishes each conversation under one reserved List number and updates the old Q number link.
A retry keeps public messages and adds missing private messages.
If two copies disagree on a message, recovery reports the conflict and keeps both copies.
A registration with an invalid value does not stop recovery of other questions.
A registration without an `asked_by` field stops recovery of the remaining questions.
If the private question was withdrawn before publication ends, recovery keeps the open public copy.
Answer and withdraw check pending questions under the List lock.
The question queue saves the answer words before delivery.
Studio reads the pending question and replies from the conversation.
A reply with an Ask ID selects that Ask, even when another Ask has the same words.
Without an ID, the staff command checks all replies since the latest active Ask.
If several Asks have that reply, the command requires the Ask ID.
If none match, the command selects the latest open follow-up.
A read mark does not change the reply target. A repeat succeeds without another write.
A new Ask lets the command accept the same words again.
For old Q numbers, the command checks the legacy record and files a missing List item when it can verify the link.
List and Review reuse a saved send intent when the request has a stable ID.
Without a request ID, Review assigns a new ID and sends the List reply command.
When the turn is Nate's, the first question's direction selects Questions or Answered. Answered needs an unread reply.
When the turn is the owner's, the item shows who is answering.
For an open question from New item, this is the agent that has the order to answer now.
Records with an unresolved source binding still use the previous flow.
If a follow-up is pending, the command gives its words and who can answer it.
Studio actions can still save while a follow-up is pending.
A command close saves the name of the registered caller. Use `--source` to give a staff name or ID.
A reopen clears the closing words, time, and caller.
A closed question to nate reopens as **Answered** if it has a saved answer.
With the new model, an open question to nate starts in **Working** with **Needs me** and no step.
The old model starts it in **New**.
Without a saved answer, the question reopens in the start state of its model.
After nate asks a follow-up, the question is **Working** in both models.
Filing the same closed source again keeps the item open.
For both directions, Studio shows each question and answer once in the card or log.
If an update removes the Ask button during a send, Studio shows an error and keeps the draft.

`investigation.py file` files an Investigation on the List.
The List item is the investigation record. The command prints only `L<n>`.
The forms for an Investigation, Bug, Enhancement, Feature and Task use the same rule.
The report key is `investigation/<owner>/L<n>`.
The optional `record_details` header stores a JSON object by record key.
An investigation entry holds the waiting reason and the form submission, if present.
An interrupted command with the same words resumes the filing until it prints the ID.
`investigation.py remove --id I<n>` removes the entry from Review and keeps its native record as List evidence.
The owner or a parent in the staff chain can remove it. A parent supplies `--owner <staff ID>`.
The command leaves the List item unchanged for the owner or a parent.
Outside that chain, the requester can use the same command with the owner's staff ID.
The List must name the caller's staff ID as the requester.
The item must be New. The command refuses questions, scheduled items and items where nate wrote or made a page edit.
The command closes the List item with “Filed in error” and records the caller's name.
It then removes the Review entry. If that step fails, repeat the command.

The List stores `nate`, the fixed staff ID of the requester, or a filing session that has no staff row. It stores no name.
The reader refuses a name, and the refusal names the record, the value and `repair_list_requesters.py --write`.
Studio shows the staff name as plain text. The Added log records the same requester.
`the_list.py add` uses the staff member in the exported session as the default requester.
It refuses an exported session that has no current staff owner.
With no exported session, it defaults to `nate`. Use `--requested-by` to set another requester.
New change rows from a merge use the routed change owner. A manual change uses the staff caller.
The manual command refuses an unknown exported session. It files for nate when no session is set.
New staff question rows use the asker from the question record.
The New item window files for nate. The New item command files for the current staff session unless it uses `--for-nate`.
The command saves the requester with each new draft. A retry can still recover an older draft without a saved requester.

Run `the_list.py model-move` from the Morty session to see what the item model move (item 941) changes.
It is a dry run and writes no record. It counts the state renames and lists each open item that needs a check:
a Needs me item without a sentence, a Working item without an owner or ETA (a date or `No ETA yet`),
a Blocked item without item numbers, an Efficiency item without the tag `efficiency`, and each tag that goes away.

Run `the_list.py eta-move` from the Morty session to preview the ETA changes and requests.
Use `--write` to replace retired ETA words and missing Working ETAs with `No ETA yet`.
The move keeps marks and old log entries.
Before the move, routine edits keep retired ETA words in the record. The List shows them as `No ETA yet`.
Picture answers keep retired ETA words for the move.
An explicit ETA replaces the retired word in the record.
The move checks the current state of records saved with an old wait state.
The move asks for an ETA only on Working items without the Paused mark.
It groups requests by recipient and includes a `start` command for each item.
The producer receives the request when the owner has no active staff row.
The move reports a missing recipient and keeps its request pending.
A repeat run sends requests that the sender did not accept.

Clear Paused with `update --clear-mark Paused` or **Unpause** in Studio.
Without an explicit ETA, the tool saves `No ETA yet` and sends a request to the producer.
The request names the owner who gives the new ETA and includes an update command with `--keeper` and `--id`.
Studio includes the words from the box in the producer's notice.
Studio Unpause keeps the unread state.

Run `the_list.py move-review-waits` from the Morty session to move open Waiting and Validating Review records.
For a new List item, the command records the staff asker for a question to Nate and `nate` for a question from Nate.
The command retains the native record and adds `moved to List item <n>` to its log.
A repeat run uses the saved List number for an interrupted move.
The command checks the current state while it holds the source lock.
Native replies appear with the List report and stay out of Review counts and `/next`.

Studio shows readable List rows when a record fails to load.
The page names the unavailable source and offers **Retry**.
A refresh clears a failed action notice when the saved row changes or leaves the List.

## Words of the List

`config/workflow.conf` defines the words for states, marks and types.
Each List page reads the shown words once per build.
`scripts/production/workflow.py` uses the common config reader once per pass.
For example, `read().shown("marks", "needs_me")` reads `marks.needs_me.shown`.
If the live file is missing, the reader uses the repository file.
If a word is missing or blank, the reader uses the repository word.
It keeps the other live words.

## Workflow scan

The daily scan is on since the cutover of Dec 26.
The cutover ran `scripts/lib/py scripts/production/workflow_scan_job.py start` on the real List.
The old model leaves the scan due and sends no start notice.
With the new model, the first start creates one Scheduled item.
It runs first at the start time and repeats daily in nate's time zone.
Another start returns the same item.

The List folder holds `.workflow-scan.json`.
It records the Scheduled item number, first date, daily counts, affected items, Bug numbers, question, removal Task and end status.
The scheduler identifies the scan item by the source and title of its first log entry and by its repeat.
It loads the scan code only for this item, after all other Scheduled items and reminders, and holds no List lock.
A fault of the scan code or of the file goes to standard error. The scan stays due, and other Scheduled items still run.
If nate removes the repeat, the item becomes an ordinary Scheduled item and starts one time for its owner.
The job takes its own lock and sends no start notice.
`workflow_scan.limit_seconds` in `config/the_list.conf` allows 15 seconds for the whole job, including writes.
An earlier scheduler deadline takes priority.
If a lock is busy or time expires, the run stays due.
The job checks the time before each record and each write. It uses no signal.
An interrupted scan saves no result.

The job saves the scan result before it files items.
It saves each reserved List number before the item write.
After an interruption, the job reuses the reserved number for a Bug or Task.
If the question is missing, the job reserves a new number to avoid the previous exchange key.
The job resumes a saved result only for the same run number and day.
It settles all due dates through the scan date without counting missed days as clean.
It restores one run to the series allowance for each run it settles.

`workflow_scan.owner` in `config/the_list.conf` holds the staff ID of the owner of the scan, its Bugs and the removal Task.
Each cause gets one Bug with the affected item numbers.
The job adds new numbers to the Bug log.
If the cause returns after closure, the job reopens the same Bug.
The job records each completed cause so a retry skips it.
If a Bug read or write fails, the job reports the error and continues with other causes.
The run stays due, without an end decision, until each cause has its Bug.
A new day or a new run keeps the item numbers of each cause that has no Bug yet.

`scripts/production/workflow_scan.py` reads the numbered List records of one keeper.
`scan(keeper)` takes no List lock and writes no files.
It continues after a damaged record.
It skips readable Closed records and records that disappear before the read.

`workflow.read_rules()` reads the workflow for each type from `config/workflow.conf`.
It reads each workflow, even if no type selects it.
It applies local host overrides to marks and workflow rules.
The start states, steps and end states form separate sets.
`none` gives an empty set. A missing or blank end for Plan also gives an empty set.
`findings(items, rules)` uses these rules without reading a file or the clock.
It accepts Answered and Feature.

Each finding gives the item number, kind and cause.
The cause groups records with the same fault.
It uses fixed keys and contains no title or item number.
A change to a shown word leaves the cause unchanged.

| Kind | Condition | Cause |
| --- | --- | --- |
| `UNREADABLE` | `list_records.load` cannot read the record, even if its state is Closed. | `unreadable/<error class>` |
| `NO_TYPE` | `recorded_item_type` returns `NoItemType`. It ignores the title. | `no_type/none/none` |
| `STATE` | The item is New or Scheduled and the workflow omits that start state. | `state/<workflow>/<state>` |
| `STEP` | The workflow omits the step that `shown_step` returns. A Task also permits each code step. | `step/<workflow>/<step>` |
| `STEP_MISSING` | A Working item has no current step and its workflow has steps. | `step_missing/<workflow>/none` |
| `MARK` | The file omits the mark. An item without a type uses `none` for the workflow. | `mark/<workflow>/<mark>` |

### Clean days

`scripts/production/scan_days.py` uses dates in nate's time zone.
`with_result` adds the findings from all scans on each date.
A day counts once as clean if every scan that day finds zero faults.
`clean_days` counts clean days after the last day with a finding.
A day without a scan leaves the count unchanged.

The caller supplies the dates and the limits from `config/the_list.conf`.
`decide` applies the first rule that matches.

1. Return `REMOVE` when the count reaches `workflow_scan.clean_days` (14).
2. Return `ASK` after `workflow_scan.question_after_days` (30) days from the start if nobody has asked nate.
3. Return `CONTINUE` otherwise.

On `ASK`, the job files one question for nate through the staff question process.
The scan continues after the question.
On `REMOVE`, the job creates one Task to remove only the scan and report the result to nate.
It closes the Scheduled item with the Task number.

## Owner report

Run `~/.claude/scripts/lib/py scripts/production/owner_report.py` from the repository root.
The report reads the List and the staff file. It changes no records and proposes no owner.
It counts each open item once. It excludes Delivered and Closed items.

| Unit value | Count | Show the item |
| --- | --- | --- |
| Blank | empty | No |
| The owner's staff ID or current name | owner | No |
| A unit whose parent is the owner | own production | Yes |
| Another staff ID or a unit outside the owner's production | other unit | Yes |
| No unique match | not resolved | Yes |

The report tries the staff ID first, then the owner's current name, then the current name of a unit.
A unit name takes precedence over a worker name in the unit search.
If several units share a name, exactly one must have the owner as its parent for a match.

After the counts, the report groups items by producer and sorts each group by item number.
Each entry shows the title, owner, Unit value, match and Next step.
The producer reads the Next step to decide who does the work.

## List record format

The reader accepts Plan and Scheduled as item types and Waiting on question as a mark.
The old model keeps the previous menu and commands.
Each record keeps the Unit field. The format release does not change the active model.

The header omits empty fields.

- `part_of` names another item by its positive number.
- `design` has a value of needed, started, ready or skipped. A started design includes the run ID and start time.
- `working_count` defaults to zero. `not_before` holds an ISO time.
- `report` holds the first report. Each entry in `later_reports` uses the same format.
- The optional `record_details` header holds a JSON object by record key. Each update keeps it.
- A join keeps the original keys in the reports. The header `report_review_key` holds the current key of the first report.
- The header `later_report_review_keys` holds one string per later report. An empty string means the original key still applies.
- The writer omits this header if no later key changed. The reader rejects a different number of keys and reports.
- Each entry in `proofs` holds an ID, time, source, words and a link. The link can be empty.
- `sections` lists the heading and character count of each extra section between Done when and Log.

The first report that is not a published change sets the item type, description and Delivered check. Studio shows this report.
A published change is a Change report whose key is in `record_details` (`list_records.held_change_keys`).
Without another report, the item acts as an item without a report (`list_records.ask_report`).
The saved Studio row keeps the keys of the published changes, so the row and the full item give the same report.
The List rejects later reports without a first report.
The List searches all reports by key, scope or kind. An exact key takes priority over a shared scope.
Review uses the current key and submission scope for handoff. Saved links also keep the original key.
On the moved route, a failed change keeps its publication report and records the fault in the log.
A verdict cell with a later date than the fault replaces the fault.
On the source route, a failed change adds its report after the existing reports unless another item holds it.
On the source route, a linked failure with words adds a report only if the item already has a report.
On that route, a linked failure leaves a matching first report unchanged. It updates only the words of a matching later report.
An update replaces the report with the same kind and key in its original position.
The log keeps the verdicts in order. Review and Studio omit report words from their summary records.

Each delivery with proof saves the words, source and delivery time.
The item ID and delivery log position identify the proof. If that ID exists, the writer adds a unique numeric suffix.
The List normally refuses a repeat while the item remains Delivered.
With the new model, the same delivery on a Delivered Task or Scheduled item succeeds without a write.
This rule also applies while a repeat waits for its next run.
If the run changes during delivery, the List refuses the delivery.
A new delivery after a return to Working adds another proof.

Added and Updated entries can record the parent, design, Working count and earliest start time.
A removal uses JSON null except for `not_before`, which records the time.
The log also accepts Step started, Not before passed, Queue done and Plan approved.
Only a Working item has a current step. The first event with each event ID counts.
The latest start time for the current Working count selects the step. The last entry wins a tie.
The stored step keys are `design`, `writing`, `reviewing`, `testing`, `merging`, `proving`, `investigating`, `reporting` and `task_working`.
The unit board supplies the display words.

The new model adds one to `working_count` each time an item enters Working.
A type change in Working also starts a new count.
The same write records the first step.

- Code starts at `writing`.
- A study starts at `investigating`.
- A Task or Scheduled item starts at `task_working`.
- A Question or Plan has no first step.

A tool calls `the_list.record_step` with a `StepStarted` event.
For a retry, the tool uses the same event ID and start time.
The List checks the ID and saves a new event under one write lock.
It saves nothing if the item is not Working or if the event names a different Working count.
The step leaves the unread mark unchanged and sends no message.
The old model keeps the count and adds no step events.

With the new model, the List row shows the current step beside the Working pill.
The published page reads `ListSummary.step`. For a full record, the page calls `shown_step`.
The page uses `steps.<step>.shown` from `config/workflow.conf` and omits a word that repeats Working.
The row keeps the word in `data-step` even when a mark or question replaces the Working pill.
Each action reply supplies the current word or an empty string when the row needs no step.

A save keeps unknown header fields, extra sections, log fields, extra keys and unknown log entries.
The writer calculates section lengths, the scheduled check and question push fields again.
Studio hides unknown log entries.
Studio also hides an **Updated** entry when none of its saved fields belong to `DISPLAY_LOG_FIELDS`.
A partial display record cannot replace the full record.

The List folder can contain three settings files. Atomic writes keep unknown keys.
No command changes these settings in this release.

- `.model.json` selects old or new. The default is old.
  A switch to new saves the UTC time in `since`. Another write of new keeps that time.
- `.routes.json` selects source or moved for questions, investigations, proposals, efficiency and changes. Each family defaults to source.
  The server reads the route for each save, including a send after Undo.
  If a receipt proves an earlier save, the server completes any pending delivery and returns the original result.
  An open List question or refusal uses its usual action if the action still applies.
  Otherwise, the server saves nate's words, the button name and the old link as a message on the item.
  The owner receives the message. A closed item stays closed.
  For a closed record without an item, the server files a New item and sends it to the usual recipient.
  The reply links to the item. A repeat with the same request ID saves and sends nothing twice.
- A draft, a form proposal, a style decision or an improvement gets only an L number.
  The List stores a new proposal under `proposal/<owner>/L<n>`. A moved file keeps its original key.
  With the new model, a draft from an agent and a form from nate make a Proposal.
  A style decision and an improvement make an Enhancement. The agent is the requester of its own record.
  An approved style decision starts in Working at Writing.
  Both paths reach the item. The report holds the text. The keyed `record_details` entry holds ranking, approval, style and submission fields.
  The List supplies the state and closing words. Review messages go to `filed_exchanges`.
  An old Review form saves the action name and words as a message from nate.
- `family_move.py map proposals --out <map>` records each source checksum, destination and text group.
  `family_move.py move proposals --map <map>` compares the map under the List stop before writing.
  The move adds missing reports and replaces earlier text on open items. Closed items keep earlier reports.
  The check compares the item fields, queue places, file checksums and old links, including keys without files.
  The source route stays active until `family_move.py release proposals`. Before release, `list_stop.py recover` restores the backup.
- A new efficiency candidate gets only an L number. It keeps the `efficiency` tag.
  The new model gives it the type Enhancement and names the agent as requester. The old model gives it the type Proposal.
  The nightly command prints the L number and title. An old E number or key selects the same item.
  The command reads the queue from the items. The queue keeps the gain order and the pin.
  A deferred outcome keeps the item open with its waiting reason. Each other outcome closes the item.
  A repeat of a night report creates no second item. The ledger and its review file stay read only.
- `.sources/<owner staff id>.json` selects old or List. The default is old with an empty queue map.

At cutover, `cutover_plan.plan_changes` removes Blocked from Queued items when After links alone explain it.
This includes items that the cutover moves from Scheduled to Queued.
Every dependency must have the After condition.
An Updated entry with Blocked and `next_step` since the mark began identifies other work.
The List keeps the mark for that work. It keeps all links and other marks.
For `LINK_MARK`, the log records the remaining marks, the cutover time and the source.
The cutover report lists these items in number order under **Items that lose Blocked**.
Each line gives the number, title, After links and next step.
An empty section or next step reads **None.**

The queue map keeps rows in queue order.
Each row holds the row ID, words, item number or “not moved”, and the made and pending flags.
A moved row stays open until its item has a Queue done entry for that row ID.

When `/unit:queue` creates an item, the unit requests the work.
The title determines the type. A Proposal title gives a Queued Proposal.
For `--after`, the queue ignores work on main and items in Delivered or Closed.
If all referenced items have finished, the queue adds no link, mark or next step.
If the queue finds no item for unfinished work, it records the reference as words.

`reserve_numbers` reserves consecutive List numbers without creating items.
`add` accepts a `ReservedNumber` once. Unused numbers stay empty.
`wait_after` saves all After links together. A link leaves a Queued item in its queue and keeps its marks.
It rejects circles. A repeat adds no log entry.
A Queued item with only After links stays Queued when the last linked item finishes. In the new model, a Task without Blocked can start then.
For work without an item, it adds the words to the next step, marks the item Blocked and logs the change.

`end_queue_row` saves the Queue done entry and the item change together.
Opening a row starts the owner's Queued item. A start preserves the working count.
Removing a row closes only a New or Queued item that the row created and the owner still owns.
When only the entry changes, the item keeps its other fields and its unread mark.
A retry repairs the queue order without a second entry.

### Move the efficiency lines

1. Run `family_move.py map efficiency --out FILE` for approval.
2. Check the groups `has an item`, `new item` and `stored`.
3. Run `family_move.py move efficiency --map FILE` with the approved map.
4. Run `family_move.py check efficiency` before release.
5. Run `family_move.py release efficiency` for a release or `list_stop.py recover` for a restore.

The stop assigns a number to the approved open line without an item. A restore returns that number.
Finished lines without an item stay in the ledger. Old links open them for reading only.
Each item keeps its state and closing words. The move saves the full line and the Review history.
The check compares the source files, destinations, saved sends, history and inventory.

## Design work on a New item

The old model adds no design field and shows no new controls.
The new model uses the mockup choice for a New Bug, Enhancement or Feature.
The List reads the final mockup paragraph only for requests from nate in New item and `/new_item`.
An agent’s own words cannot select a mockup.
A New Plan needs a design unless the caller supplies an existing plan document.

Each design change keeps the unread state and saves the log entry in the same write.
The model setting does not affect later changes to a saved design.

- **Mockup first** sets the design to needed. **No mockup** changes needed or started to skipped.
- The owner uses `the_list.py design-take --id L42 --run R` to start a needed design.
- Needs me, Waiting on question, Blocked and Paused prevent a take or restart.
- A repeat by run R keeps the start time. A competing run receives the current run ID and start time.
- After R ends without a result, the owner uses `the_list.py design-restart --id L42 --ended R --run R2`.
- A new owner receives a needed design if the previous owner had started it. Other values stay the same.
- `images.py register` accepts `--design-run R` with `--list-item`. It links the picture before it updates the design.
- Only the current run can set ready and replace an earlier picture with the same title. A failed update keeps the picture and prints the `design-ready` command for a retry.
- **Send Feedback** changes ready to needed on a New item. Approval and questions keep the design.

With the new model, assigned New Bugs, Enhancements, Features, Investigations and Proposals show **Work on now** and **Add to queue**.
Queued items of these types show **Work on now**.
**Add to queue** puts the item last.
**Make top priority** starts the same items as **Work on now** before it moves the flag.
In the new model, `the_list.py top-priority` uses the calculated Plan state for its Closed check and its output.
A refused start keeps the old flag. A failed flag save leaves the item Working.
A retry of the same request reuses the start notice. The producer receives any words in the text box.
A New item with a design choice shows **Mockup first** and **No mockup** above the text box.
The filled chip shows the current choice. Select the other chip to change it. The setting disappears when work starts.
**Work on now** clears Paused and Blocked. A priority start keeps **Mark read** available.
The other page actions mark what nate saw as read.
The List saves Working and one pending start message together without a readiness check.
Both start buttons replace a retired ETA with No ETA yet.
A retry keeps the first message and recipient and completes any missing queue update.
The page saves each action in the background and shows errors on the item.
Neither action changes the design.

## Studies and Tasks in the new model

Investigations and Proposals start in New. An entry of a unit queue starts in Queued.
nate or an agent can request a Proposal.
Each study delivery needs a report URL or file path in its own proof.
The page links a web address and shows a file path as plain text.
Use `deliver` for studies, Tasks and Scheduled items. An update cannot set Delivered.
A Delivered study shows **Report** with the link.
The row offers **Close item** and a **Turn into ▾** menu at the right end.
A new Enhancement or Bug starts in New with the design set to needed.
It keeps the report, proofs, text and log.

A Task needs an owner. The List refuses New for a Task.
A Task and a Scheduled item have no mockup or work buttons.

- A unit queue adds a Task without dependencies at the end of the owner's queue.
  The Task stays Queued until the owner reaches its row with `done`.
- Outside a unit queue, a Task without open dependencies or a start time starts in Working with No ETA yet.
- A Task with any open dependency enters the end of the owner's queue.
  The List refuses a start time with an open dependency.
- When all dependencies finish or the owner removes the last one, the Task leaves the queue and starts.
  A delay sets a scheduled start instead. The List saves the owner notice with the start.
  At server start, Studio retries pending notices with the same key to prevent duplicate messages.
- A Task with a start time keeps its type and enters Scheduled.

Select **Scheduled** in **New item** to create a Scheduled item.
Enter the instruction in the words box.
Use the date, time, and repeat controls for the schedule.
The browser sends the local start, the IANA time zone, and the repeat rule with the instruction.
An empty rule gives one run.
**Edit schedule** uses the same controls.
The type filter shows the clock icon. **Start now** remains available.
The scheduled job starts the work and sends the owner a message.
If the message cannot arrive yet, the sender holds a copy. The run stays held until the copy arrives or the owner confirms with the run key.
If the copy does not arrive in the confirmation time, the producer gets one message. A producer who is the owner gets none.
When the item closes, a run ends if its instruction was sent, is held or is in the send.
The close does not withdraw the copy, so a held copy can arrive after the item is closed.
If a check saved the run but its send did not start before the close, the next check still sends the instruction, and the run waits for confirmation.
The producer can still get the start message of that run. A run that no check saved does not start.
Confirmation keeps the item Working. Delivery needs proof.
Each delivery saves the proof and status. A repeat returns to Scheduled until the next run.
The last delivery sets Delivered. Then nate can close the item.
When a repeat is Working, **Close item** asks which runs to close.
A reopened Task or Scheduled item starts again with No ETA yet unless it must wait for another item.
The List saves the item before it updates the queue order. An order error does not stop the other starts or messages.

## Earliest start time and missed waits

With the new model, nate, the producer or the owner can set, move or remove the time.
An owner can use `the_list.py update L42 --not-before 2026-12-23T09:00+07:00`.
The producer options and the owner and producer refusal messages include `--not-before`.
The time needs a UTC offset or a zone such as `[America/New_York]`.
Use `--not-before none` to set the time to the moment of the edit.

The header field `scheduled_check` includes the earliest start time of a Queued item with an owner.
The first scheduled check at or after that time sends the owner an “Item N can start” message.
If the item has no owner or leaves Queued, the check waits until both conditions apply again.
The message does not start work or clear marks.
A mark or an open After link does not prevent the message. The end of a wait has its own notice.

The job sends outside the List write lock with the key `not-before:N:T`. T is the saved ISO time.
A successful send or a skipped duplicate lets the job record `NotBeforePassed(T)`.
The job reads the item again under the lock and records the entry only if T still matches.
A failed send leaves the time due. The next turn uses the same key.
A new time has its own key and entry.

With `since`, the job reads each header before it sends messages.
It checks New, Queued and Working items whose links can all end.
In cursor order, it checks each due time and then repairs the wait for that item.
The job checks for an unhandled end before it takes the write lock and again under the lock.
It checks file stamps for Plan membership and reads changed headers again.
An unreadable header or member keeps the affected Plan open for this check.

New links and Task starts use the counted state of the Plan.
An approved Plan reaches Delivered when all members finish and at least one has a delivery.
The latest member completion gives the end time.
For a Closed Plan, the List uses the count at the close. Later changes to member states have no effect.
The log must show `PlanApproved` or a saved state other than New or Closed to prove approval.
If the Plan had no counted delivery at the close, the close ends the wait.
The job repairs only waits that ended after `since`. Without `since`, it skips repairs.
A direct close or delivery uses the same wait rules without that time limit.
If a stop interrupts a close before the followers change, the next turn can complete the change.
A Queued item that loses its last hold can then receive its notice.
The job resumes an interrupted scan on the next turn.

A pending `follower-start` notice sets `scheduled_check` to `ready` even if the last link has gone.
The job retries that notice with the saved key. This retry does not depend on `since`.
The job skips sent notices.
Each repair and each notice uses the scheduled send time limit within the job deadline.
A timeout leaves the notice pending. The job reports the failure and continues.

## Questions on a List item

The new model lets the owner or producer ask nate a question on an item with an owner. Closed items take no questions.
The List keeps these questions in `agent_questions`, separate from Go and approval requests.
The writer omits the field when the item has no questions.
Each item numbers its questions from W1.
The log records each question, answer and withdrawal.
The page omits local question and ask IDs from generated text, including the Log, latest status, retry previews and form replies.
Saved messages and commands for agents keep these IDs. The page preserves the words that people and agents write.
The Log entries show “<agent> asked · <words>”, “You answered · <answer>”, “Question withdrawn · <reason>” and “Ask withdrawn”.
The reply box uses “Your words” as its placeholder and accessible name.

- `the_list.py question L42 --words "Which page?" --work waits --request r1` asks a question.
- Use `--work continues` if the work can continue.
- The asker, owner or producer can use `the_list.py question-withdraw L42 --question W1 --reason "I found the page."`.
- Closing the item withdraws all open questions.

**Questions to me** shows questions to Nate and, with the new model, open work questions.
The List and Studio can use `list_page.has_question_to_me` with the row chip, parking status and open ask status.
The row chip accounts for unread replies to parked conversations.
Each box says whether the work waits.
Only an open waiting question adds **Waiting on question** to a New, Queued or Working item.
The mark stays until the last such question ends or the item leaves those states.
A filed question to nate marks a work item **Needs me**.
A question in `agent_questions` does not set **Needs me** or change the design.
**Ask question back** keeps the original question open. The owner at the time of each send gets the question.
**Answer** saves the answer and the message to the current owner together.
The List accepts an answer to an existing question even after a switch to the old model.

### Found work

While the plan is written, found work is a question to nate. After development starts, the agent files a New item and asks no question.
The item is a Proposal for work that is not minor, an Enhancement for an improvement of a thing that exists, or a Bug for a broken thing.
“Found work” in `docs/direct_plan_format.md` has the full rule. The command does not check the time.
The owner, producer or a worker of the owner can ask the question with this command.

```
the_list.py found-work L42 --title "Repair the link" --words "The link opens Help." --done-when "The link opens Studio." --item-type Bug --recommend "add: The page needs the link." --request r2
```

The command accepts Bug, Enhancement, Feature, Investigation and Task.
A repeat with the same request and inputs returns the same question.
Found work adds no mark. The box highlights the recommended answer.

- **Add it to this item** (`add`) tells the owner to do the work here. A Delivered item returns to Working.
- **Deny it** (`deny`) answers the question without a work change.
- **New item, work on now** (`start`) starts a related item with No ETA yet.
- **New item, add to queue** (`queue`) puts a related item last in the owner's queue.

**Add it to this item** keeps the reason in the answer log.
Code returns to `writing` and a study returns to `investigating`.
A Task returns to `writing` if the new work has a code type.
It also returns to `writing` if the current count includes `writing`, `reviewing`, `testing` or `merging`.
The `proving` step alone does not indicate code work.
Other Tasks return to `task_working`.
A return from a later step starts a new count.
If the item already shows the return step or `design`, the answer keeps the count and adds no step.

The related item keeps the owner and producer. It names nate as requester and skips New.
Its description holds the original words. Its status names the item and question that led to it.
A Bug, Enhancement or Feature starts with design needed. An Investigation or Task has no design field.
The List saves the answer in `.found-work-L42-W2` with the new number, choice, words and request ID.
After a stop, the next item change or server start finishes the saved answer with the same number.
A Sequence change and a message save under the List lock leave that saved answer for the next change or server start.
If an answer stops during an ordinary save that conflicts with it, the save finishes that answer and occurs one more time.
`the_list.py owner-move` and a save in an open lock scope do not do this. They give a refusal, and the next try works.
If the filing of an answered staff question meets this conflict in an open lock scope, it logs the conflict and does not try again.
The List removes the reservation after it saves the answer on L42.

### Turn into

**Turn into** keeps the item number, tags and open questions.
Start a Scheduled Question before you change its type.
An answered Question can become a Bug, Enhancement, Investigation, Proposal, Task or Plan.
This includes an old Closed Question that has only a filed answer.
The **Turn into ▾** menu for a Delivered Investigation or Proposal offers Bug, Enhancement and Plan.
An open Investigation, Proposal or Enhancement offers only Plan.
A Task starts in Working with the selected assignee. Other targets start in New.
A Plan belongs to the producer and needs a plan document first.
A Bug or Enhancement needs a mockup first.
An owner change sends a message to the former owner. A Queued item leaves its queue.

The menu changes only the selected item. The owner move can also turn a Feature or a Task into a Plan.
The owner move calls `make_plan` with the item numbers in sequence order.
An empty sequence leaves the Plan **New**.
For each item, including Delivered and Closed items, `make_plan` sets `part_of`.
In the same save, it removes any After link to the Plan and records the reason in the item log.
It keeps all other links. It clears the start delay if it removes the last After link.
When the Plan ends the last wait, an item loses Blocked only when After links alone explain the mark.
A Working item that waited for the Plan moves to the end of the owner's queue when the wait ends.
A Question keeps its state. The log records state and mark changes in an Updated entry before the removal note.
The conversion starts no work and sends no message to the item owner.
The final save sets the Plan to **Queued** and records the request and time in the log.
A Queued Plan takes no place in the owner's queue. `plan_state.counted` calculates the state that the List shows.
After a stop, repeat the same request with the same sequence.
The operation skips items that already name the Plan and have no After link to it.
It stops if the log shows completion for that request or the item is Closed or no longer a Plan.
Closing the Plan leaves its items unchanged.

The index stores the shown step, the parent Plan number, the delivery history flag and the Plan approval flag.
The delivery flag is true only if the item names a Plan and reached Delivered at least once.
The approval flag is true for a Plan in each state except New and Closed.
For a New Plan, the log must contain a Plan approval.
For a Closed Plan, the log must contain an approval or an earlier state other than New and Closed.
`plan_state.counted` can use these summaries without reading the item logs.

## Plan approval

`plan_document.save_document` stores the document path in `record_details["plan"]["document"]`.
It uses `~/` for paths under the home folder and an absolute path elsewhere.
The same write sets the design to ready only if the design still names the run.
`plan_document.document` expands `~` on the local machine and returns `NoDocument.ABSENT` when the item has no text path.
An owner move stores the document revision that it writes in `record_details["plan"]["moved_revision"]`.
`plan_document.awaits_press` is false for the moved revision and for the revision of the last press. The page then shows no buttons.
The buttons return after the next document change.
A press removes the moved revision. A later return to the moved text shows the buttons again.

With the new model, the List groups members by List folder and `part_of`.
For an approved, open Plan, `plan_state.counted` supplies the state, Needs me mark and count of closed items.
The row and the filters use the same state and marks. The count changes only the Needs me mark.
A counted delivery gives no New mark to the Plan. Each member keeps its own delivery key.
The Plan row shows no ETA or late reason.
An unapproved New Plan shows New without a count. A Closed Plan keeps its saved state.
The published page uses the member summaries from its scan.
The Items table of an open Plan shows each member with its number, title and state.
If the latest press is complete, the table also includes its items.
The server reads the Plan document once for each detail view.
The table and the active approval buttons use the same revision.
The table shows these items in Plan document order. Items that the document omits follow in number order.
If the document is absent or the page cannot read it as UTF-8, the table shows all items in number order.
The row version includes the local date and the file stamps of the Plan document and the latest press.
It also includes the revision and the Parked state of each member and of each item of the latest press.
So an open Plan panel follows each item that it lists, and a park time that ends also refreshes it.
Each List read therefore reads the press file of each open Plan. A damaged press file adds no items to the version.
The first refresh with a new local date updates the heading in an open Plan.
The page reads the document path from the Plan header and checks the file metadata.
A member change or a document edit updates the page without a write to the Plan.

The signed List action `approve-plan` respects the List stop. The page offers no Undo for approval.
The `revision` field names the saved document. The `words` field selects **Work on now** or **Add to queue**.
The action reads the saved text from `plan_approval.approved_text`. With the new model off, the action changes nothing and sends nothing.
An open press with the same request ID stays pending until the new model returns.

The caller holds List admission while `plan_approval.approve` applies one button to a revision.
The SHA-256 of the document text identifies the revision.

1. Save the text at `<state root>/<keeper>/approved-plans/<revision>.md`.
2. Save the open press before the first item changes.
3. Create each missing item at its reserved number with the state **Queued** and a link to the Plan.
   An item with After entries also gets the Blocked mark and the After words in its next step.
   Each present item also becomes part of the Plan, whatever its state.
   If the item waits for the Plan, the write removes that link and gives the reason in the log.
   This write starts no work. A Task that waited only for the Plan stays Queued without the Blocked mark, and the button starts it.
   A Task whose other After items are done is ready, so the scheduled job can start it with its start notice.
   An item that is part of a different Plan stays there, and the producer gets one line.
   A line that names the Plan itself gets no link. That line ends as a fault, and the producer gets one line.
4. Write the missing After links of each line whose item is New, Queued or Scheduled, no matter who made the item.
   An After entry that names the Plan itself gives no link and no Blocked mark, and the producer gets one line.
   The other links, the next step and the marks of the item stay.
   For an item that this Plan made, the write also removes the After words of step 3 and their Blocked mark.
   That mark stays when the item also waits for a different condition.
   When the next step of such an item is no longer the After words, the next step and the mark stay.
   The producer of the Plan then gets one line to remove Blocked if the item waits for nothing else.
   One revision writes a link one time. A link that a person removes after the press does not come back at the next press of that revision.
   A new revision can write it again.
   When a link is not possible, the producer gets one line and the item does not start. Examples are an item that does not exist and a circle of links.
   When a title in After has no item, an item that step 3 made keeps its place in the queue and stays Blocked. Each other item does not start.
5. Apply the button in document order.
6. Save each successful result after the item or queue change.
7. Record the revision and button in the Plan log when all items have results.
8. Save the final texts and the completion time.

**Work on now** starts each ready Queued item of any type.
The List checks the state, owner and readiness again under the write lock.
The press and the owner's queue use one readiness rule, `work_read.prepare`.
An approved Plan before the item counts by the state of its members.
If a member cannot be read, the item gets its place in the queue and does not start. The press does not try it again.
A Task waits for each of its links, whatever the condition of the link.
The current owner receives the start notice.
Items that must wait go first in each owner's queue, in document order.
A retry inserts each missing item after the nearest earlier item that the press placed in the same queue.
The retry uses that item's current position. Without an earlier item, the missing item goes first.

**Add to queue** places only the items that this revision created.
A retry inserts each missing item before the first later line that already has a queue position.
If no later line has a position, the item goes last.
Both buttons use the current owner when they place an item.
If the owner changes, the press takes the new owner's queue lock and keeps the Plan order.
The press saves the result after it writes the queue.
Both buttons leave items without an owner or outside **Queued** in place.

The result heading shows the button, local completion time and time zone.
For an earlier day, the heading also shows the month and day.
The result lists each item and its outcome.
In a window of 620 pixels or less, each result is below its item.

- **Started** identifies an item that the press started.
- **Rank** shows the queue position at completion and any unfinished After items, as in **Rank 1. After #531 Draft the plan**.
  `max_chars.plan_result_title` in `config/review_links.conf` limits each title. A longer title ends at a word with "…".
  If the queue has no rank for the item, the result uses the configured word for its present state.
- **No change** identifies an item already Working or an existing Queued item that **Add to queue** leaves in place.
- **Did not start:** or **Not added:** gives the state as the page shows it or says the item has no owner.
  For a New item that shows the button, the text also names the button to press on the item. For a Scheduled item, it says that the item starts at its time.

The press reports unreadable lines, missing or repeated numbers, unresolved owners and problems with After entries to the producer.
The first line with a repeated number controls its item.
If any After title has no unique match, the approval saves all After entries as text without links.
The next step names the missing work. The owner removes Blocked after the producer corrects the dependency.

The server writes the latest press atomically to `<state root>/<keeper>/approved-plans/<identity>.json`.
The file holds the request ID, button, revision, results by item number and IDs of requests that later presses replaced.
A file error, a lock or a time limit can end by itself. Such a fault on an item keeps the press open.
Each other fault on an item ends its line, and the press can complete.
The row then says "Did not start: morty must repair this item." or "Not added: morty must repair this item."
It names the producer of the Plan. The reason goes to that producer and to the server log.
A fault in the queue after a saved start gives the result **Started**.
The server log gets an error of a repeat only when the error changes.
An item with a refused After link stays Blocked with the After words as text.
If the Plan log write fails, the press stays open.
After `save.receipt_alert_minutes`, the producer of the Plan gets one alert about a press that is still open.
If the press waits for a different save of the Plan, the alert names that save.
The server retries the same request after `save.retry_seconds`, even after a restart.
It skips items with saved results, so a later queue move stays in effect.
If an attempt fails while its press file has this request, the server keeps the request and repeats it.
A failure before the press file exists is a normal refusal.
If the press file is damaged, the server also keeps and repeats the request. It changes nothing, and the producer gets the alert.
A repeat of a complete press returns its saved results.
A new request replaces the previous press.
It keeps each Started result of the replaced press whose start notice still waits, so that the notice goes out. A repeat of a replaced request ends without changes.

The pass that completes the press sends each pending start notice to its item owner.
When the press completes, it saves one message on the Plan for all lines that need a correction.
It sends this message to the producer.
If the server cannot save the producer notice, it retries the request even after the press completes.
The retry uses the saved results and the same notice ID. It skips notices that the sender confirmed.
Delivery continues after a failure and reports the first result without confirmation.

## Work queue

Each owner has one queue of List items (List 1103).
The queue and the work read select items by owner alone. The item keeps its Unit value.
The item record holds the **Queued** state. `<state root>/<owner>/queue.json` holds only the order.
An item can hold a `work_group` line, the branch it shares with other items. Start sets it.
Studio shows a Queued item with the New chip until the queue view comes.
Any staff session can run the queue commands. The item log names the caller.

- `the_list.py queue <item> [--top]` puts a New, Queued or Working item of its owner at the bottom or the top.
  The item needs an owner. A Working item goes back to Queued.
- `the_list.py move <item> --before <item>` changes the order. Both items are Queued for the same owner.
  The move writes only the order file.
- `the_list.py start <item> --eta <eta> [--work-group <branch>]` sets Working and takes the item out of the order.
  Both `start` and `update` accept `No ETA yet` for a Working item.
- `the_list.py update` refuses a move to Queued and names the queue command.
- `the_list.py queue --owner <staff id> [--json]` reads the queue. It needs no staff session.
  The new model uses the work read below.
  The old model lists Working items, then Queued items in queue order, then New items.
  The read leaves out Question items. A question has no work.
  A marked item keeps its state and place.
  The read shows the first mark in this order. Needs me comes first, then Waiting on question, New answer, Blocked and Paused.
  Queued items not in the order file come after the ordered ones, by number.
  The old model returns `{"owner": "<staff id>", "items": [{"id", "title", "state", "place", "work_group", "mark", "top"}]}`.
  `state` is Working, Queued or New. `place` counts from 1 in the Queued part and is null in the other parts.
  `work_group` and `mark` are null when empty. `top` is true for the producer's top priority item.

### Readiness

`scripts/production/readiness.py` checks a Queued item from its owner, marks, number and state.
It takes the item states, After links, earliest start time or `NoTimestamp.UNSET`, current time and user zone.
It returns `Ready` or `NotReady` with all reasons in order.
The Not before reason gives the local time and zone.
It checks the four marks that hold work in this order — Needs me, Waiting on question, Blocked, and Paused.
It raises `ListError` for other states. The work read calls it for Queued items.

### Work read

`scripts/production/work_read.py` calculates the work that one owner sees.
The caller supplies the whole List, the owner's queue order, the current time, the user zone and the style item numbers.
The function reads no file or clock and takes no lock.
With the new model, `scripts/production/owner_work.py` supplies these inputs for the queue and take commands.
It takes the style item numbers from `scripts/style/style_item.py`.
The work read uses saved List summaries. It reads a full record for a missing or pending index entry.
It skips unreadable records. An unreadable root or List folder stops the read.
Each summary includes the step, Plan membership, delivery within a Plan, Plan approval, design, earliest start time and tags.
It identifies Questions even when an older item has no recorded type.
One read for several owners groups items by owner and calculates the links and counted Plan states once.

With the new model, Rank follows Owner on the List page.
Rank shows the place of a Queued item in its owner's queue. A Plan has no rank.
The page uses the summaries from the same scan. It reads an order file only for an owner with Queued work.
An unreadable order file leaves that owner's ranks empty. The page still shows readiness.
Both sort directions put empty ranks last and sort equal ranks by owner name from A to Z.

For Queued items except Plans, the page shows Ready or the reasons for a wait below the state.
The page omits reasons that the marks already show. An item with no owner shows No owner.
A start delay replaces the After reason with the delay and the items that must finish.

With the new model, the org chart uses the same rows for each count and the open queue.
It shows Working, Queued, Scheduled and New in order. A Plan has no queue place.
A unit with only open Questions stays visible with a work count of zero.
If an order file is unreadable, the chart counts the rows without that order.
Only the open queue of that owner reports the error.
With the old model, the org chart uses the original queue and its three parts.

`the_list.py queue --owner <staff id> --json` keeps the old keys and adds `action`, `reasons` and `step`.
The action uses lower case and hyphens. The reasons give the text of each reason in order.
The `step` field gives the current step or `null` when the item has no step.
Without `--json`, the last three columns show the action, reasons and step.
The last column stays empty when the item has no step.

`the_list.py take <item>` reads the full item before it reads the saved rows.
Under the List write lock, the start compares the saved item with the full item from the first read.
The take uses only records in the List folder of the keeper. Two names can refer to the same folder.
Only TAKE permits a start.
If the item changed or a Task dependency opened again, it releases the lock and reads the work again.
One write saves Working, the ETA, the first step, the Working count, the caller and the time.
The start removes the item from the queue order.
Success prints `L<n> Working`. A second take prints `not taken:` with the state, action and reasons.
An item outside the caller's work gets a separate explanation. Both results return 0.

Each `WorkRow` gives the item, state, case, action, queue place, reasons and step from `shown_step`.
The result excludes Questions and old Answered items.
It uses the counted state for approved Plans and omits Delivered and Closed items.
Plan counts and After links include items of other owners and Closed items.
An After link to a Plan uses its counted state.
Readiness checks all dependencies of a Task. For other types, it checks only After links.

The rows follow this order.

1. Working items appear by number.
2. Queued items take consecutive places from 1 in queue order. Items outside that order follow by number.
   Queued Plans come last by number and have no place.
3. Scheduled items appear by number.
4. New items appear by number.

Approved Plans and Scheduled items have no action.
A holding mark takes priority over style work and other actions. New answer does not hold work.
Held Queued items keep all readiness reasons. Other held items show only their holding marks.
Style items without a hold allow the owner to take style tickets.
The owner can continue other Working items.

Held items and items that are not ready keep their places.
The first READY item has the TAKE action. Each ready Task with an After link also has TAKE at any place.
New items can require design, allow design to continue, or wait for a button.
New Plans without approval follow the hold and design rules.

### Marks

Use `--mark` and `--clear-mark` on `the_list.py add` and `the_list.py update`.
Set marks on New, Queued or Working items. Delivered and Closed clear all marks.
Needs me requires `--needs-me-sentence`. Clearing Needs me clears the sentence.
For a question with fixed answers, name the answers with `ask --kind choice`.
Blocked requires `--blocked-by`.
An unread reply to nate marks the item New answer until Mark read.
The first answer to a Bug, a Proposal, an Investigation or a Question from New item is such a reply. The Show filter Answered then has the item, and its row shows New answer.
For a Bug and a Proposal this applies when nate sent the report from Dec 25 2026 17:00 +07. An earlier report and a report of an agent keep the state chip. The record of the report gives its time and its sender, so the requester of the linked List item does not count, and its time counts only for a Proposal. The record of a Proposal has only its day. If that is the day of the item, the time of the item is the time. If not, the start of the day is the time. A Proposal in the List store has the day of its item.
A change of the latest status is not an answer and gives no mark.
A read, or an action on the item, clears the mark. An Undo of Mark read before its save keeps the mark. A Closed item has no mark, but it keeps the chip Answered until nate reads an answer that came after the close.
Before the store move, a Bug or an Investigation that nate sends while the List has no producer has no List item. `_ensure_list_filing` puts it on the List when a producer returns, but it does not file the answers. So an answer from before that time gives no chip and no mark.
The record and its log save the `marks` field. Answered is a state of Question items.

`the_list.py mark-move` prints the changes. Add `--write` to save them under the List lock.
The reader and the move restore the work state from before the wait. Both use Working if the log has no prior work state.
An old Answered work item gets New answer if the answer is unread.
A second write prints `unchanged`.

`the_list.py owner-move` lists each item whose owner has no staff row. It writes nothing.
Add `--to REMOVED_ID=SHOWRUNNER` for each removed owner and `--write` to move those items to a live showrunner.
The move changes only the owner and keeps the state, also Closed. Each moved item gets one `owner-move` log entry.

### Owner move

The owner move reads each phase with no status as open, even when the heading has a dash.
`owner_mapping.py read` and `show` mark these phases in their rows.
The `owner_transfer.py` report lists their titles and available item numbers under **Phases with no status**.
The JSON report sets `no_status` to `true` on each such entry.

`scripts/production/owner_move.py --out <folder>` reads the List and changes no record (List 1103 Phase 3).
It writes `<holder>.md` for each showrunner or producer that owns open items.
- Each row proposes an owner: the member that the unit field names by name or staff ID, else the holder.
- A unit of the item's own holder wins over a unit of the same name elsewhere.
- A unit field that names no single unit or showrunner keeps the holder and gets a note.
- A New item with a new owner goes to Queued. A Working item stays Working. Other states stay until the marks phase.
- The Owner cell holds the name, or the path (`show/unit`) when two members have the same name.

It writes `producers.md`: each open item whose producer field disagrees with `producer_map.producer_for` of the owner after the move.
Each holder corrects its Owner and State cells. The producer of each item settles its producer row.

`owner_move.py --write <folder> --backup <file>` applies the corrected lists, except `producers.md`, as the List producer.
- It checks every row first. One bad owner or state refuses the write, and no record changes.
- Before the first change, it saves the owner, state and work group of each row, and the queue order of each owner, to the new backup file. A file that exists refuses the write.
- `owner_move.py --restore <file>` puts back each owner and queue order. It puts back a state only when the item is still Queued; the result names each other row.
  A row that does not load or that the List refuses stays as it is. The result gives the reason, the queues still go back, and the exit code is 1.
- A row can only keep its state or move New or Working to Queued. It skips a Closed item.
- A state that changed after the dry run (the Now cell) stays as it is. The row sets only the owner, and the result names it.
- In item number order, it sets each new owner and puts each Queued item at the bottom of its owner's queue.
- It changes no producer field. The producer of an item changes it with `the_list.py update --producer`.
- A rerun changes nothing.

### Owner mapping

Use `scripts/production/owner_mapping.py` before the owner moves work to the List.
Run this command and `owner_transfer.py` on natedev. They read the List, the queue and the plan files of the machine that runs them.
Use the staff name or ID for `<owner>`.

1. Run `owner_mapping.py read <owner>`.
2. Run `owner_mapping.py mark <owner> <key>... keep` for one or more entries to move.
3. Run `owner_mapping.py mark <owner> <key>... drop --reason "<reason>"` for entries to omit.
4. Run `owner_mapping.py show <owner>` to see the counts, reviews and results.

The command reads the unit queue and plans with unfinished phases from the staff document and run history.
It reads each `-next.md` file once and reads `next_items_pending.md` in the open run folder.
It finds standing plans in `docs/style-production/units/` in the owner’s worktree.
Only a standing plan uses the style item.
If several phases name the same item in one read, each phase gets a new item unless you specify `--item`.
Each later read includes the saved plan paths and add-on paths.
The `mark` command applies the same options to all keys and uses the List facts from the last read.
An unknown key stops the command before it saves any review.
Use `--plan <path>` or `--add-ons <path>` with `read` for other files.
The report lists missing files and open List items whose Unit names this owner while another role owns the item.

- Use `--item <number>` for existing work or the item that holds a plan.
- Use `--proof` for unfinished proof or `--approval "<sentence>"` for work that needs approval from nate.
  A plan entry refuses `--approval`.
- Use `--working` for a phase in the merge line.
- Use `--approved "<exact words>" --approved-at <ISO time with zone>` on a plan entry only after nate answers the check of that plan.
  Copy his words without a change. Omit both options if he gave no answer.
- For an add-on, give the action, answer and target with `--action`, `--answer` and `--target`.
  Use `--target L17` with `--answer current` to select the phase that uses L17.
  A missing entry or an unavailable phase needs a new review.
  Use `--same-as` for duplicate work and `--finished` for completed work.
  Use `--ask-on`, `--recommend` and `--done-when` for a question.

The mapping stores each source, order, text, After reference, review and result in `~/.local/state/owner-move/<staff ID>.json`.
`OWNER_MOVE_STATE_DIR` selects another folder.
A List restore keeps the mapping. These commands change no old source or List record.
A second read keeps reviews for unchanged entries and reports new and missing keys.
A change to the words or After reference replaces the old key with a new one.

### Owner transfer

1. Run `scripts/production/owner_transfer.py run <owner>` after the review.
2. Review any entries that the command lists for review.
3. Repeat the command after you mark those entries.
4. Let simone read `<staff ID>-report.md` in the mapping folder.
5. Use `release <owner>` to keep the move or `restore <owner>` to reverse it.

The command locks the unit queue and stops the List.
It reads the sources again and applies the mapping rules.
Each queue entry needs a mark, even when a removal names it.
Choose an open container for each Plan and an item with an owner for each question.
If an entry needs review, the command releases the stop without a move.
Otherwise, the command saves a backup before it changes the List.
Each Plan without a document gets a new `<plan stem>-list.md` document beside the old plan.
If the container has a document, the move adds the lines of the owner to it and makes no second file. The backup includes it.
A document that has unfinished phases or unread lines needs a correction before the move.
An entry needs review if its item is already a line of the document.
It also needs review if an earlier line of the document waits for its work.
The move does not change the order of the lines.
The move saves its new document revision on the Plan, so the page shows no buttons for that revision.
If the shared document has an earlier change that waits for a press, the move saves no revision and the buttons stay.
The same rule applies if a new document replaces the document of the Plan.
A replaced document waits for a press only if the Plan has an approval or a moved revision.
The move records the exact words of nate from the mapping as his answer to the Plan check.
The answer shows the time in the user zone, for example `Dec 25 11:54 +07`.
The move records no Plan approval because nate pressed no button.
The conversion and the message to the former owner have the source `Owner move`.
The message also has the origin `Owner move`. It contains no form words and records no action by nate.
The List updates the delivery state in the original log entry and keeps its time.
A history entry of a conversion can have the source `plan conversion <number>, request <request>`. The code uses it to recognize a repeat.
For requests that start with `owner-move-plan-`, Studio shows **Owner move** as the source and omits the request ID.
The command preserves existing files and reports a name conflict for review.
It stores a new or converted Plan as Queued. An existing Plan keeps its state unless it is New.
The List calculates the displayed state from the lines.
Each new Working line starts without an ETA.
A Working Task stays Working. The Blocked mark and the next step identify open work that it needs.
A queue entry with a question title becomes an Enhancement.
Existing items keep their order, including items without a saved place.
New Queued Plan lines precede new queue entries.
The tool saves the queue map last.
A second run reports the stop or gives the report path after release.

The tool checks the items, queue map and work of the owner.
It prints the report and saves Markdown and JSON copies.
The List stays stopped until release or restore.
Neither command takes the queue lock. A queue command can hold that lock while it waits for the List.
A restore returns the old records and the old text of a shared document. It removes new documents and the new map.
Before the restore, the command compares each document with the text that the move wrote.
If they differ, it saves the present text beside the report and prints the path of the copy.
If the move did not finish, it copies each document. If a copy fails, the restore does not start.
If the tool stops unexpectedly, use `owner_transfer.py restore <owner>` before you try again.
`list_stop.py recover` and a move that fails also restore the backup, but they make no copies.

Use `owner_transfer.py answer <owner> <entry> --text "<answer>"` for a late answer.
The command saves the full answer in `<staff ID>-answers.json` before it writes one line in the item log.
A retry completes missing writes without duplicates.
The log names the author and any open question. Nate decides the question.
The item that holds the work receives the note, including a duplicate entry or work that Nate queued.
An answer starts no work.

## Go requests

The List stores a Go request in the item's `asks` field with `kind` set to `go`.
The request keeps `ask_id`, `target`, `opened`, `what`, `why`, and the `config` flag.
`target` names the staff session that can use the grant.
`team` names the team by staff ID. `stops` describes what waits in one line.
`command` holds the refused command and its refusal on one line of at most 200 characters.
An empty `command` means the request has no refused command.
An approval ask keeps its existing fields and format.

| `state` | Status type | Saved data |
| --- | --- | --- |
| `open` | `AskOpen` | The request waits for nate. |
| `given` | `AskGiven` | `go_id` and the grant time in `closed`. |
| `running` | `GoRunning` | The grant ID and time. |
| `done` | `GoDone` | The grant, one line of `result`, and `result_at`. |
| `refused` | `GoRefused` | The grant, one line of `result`, and `result_at`. |
| `closed_in_tab` | `GoClosedInTab` | The close time. |
| `closed_no` | `GoClosedNo` | The close time. |
| `withdrawn` | `AskWithdrawnState` | The close time. The withdrawal reason stays in the item log. |

An older Go ask with no close time reads as `open`.
An older closed Go ask reads as `given` when it holds a grant, or as `withdrawn` when the record says so.
Older asks have no team details. A read leaves the saved bytes intact.
The `details` field holds `GoRequestDetails` for a request with a team.
An older Go ask holds `NoGoDetails.LEGACY`.
The stored `closed` and `go_id` fields are empty in states that do not use them.
Only `done` and `refused` store `result` and `result_at`.

### Commands and callers

- `the_list.py ask L5 --kind choice --target <staff id> --what "Which view?" --why "The report has two views." --then "The team updates the report." --answer "Keep" --answer "Undo"`
  The owner, the item producer and the List producer can open a choice.
  The List checks open choices on the item while it holds the write lock.
  A repeat question ignores extra spaces and returns the open ask ID with exit code 0.
  The command prints `L5 A1, already open` and leaves the item and log unchanged.
  If the target differs, the command names the original target, as in `L5 A1, already open to Sam, Keep / Undo`.
  If the target, answers or next step differ, the line also shows the original answers.
  An answer or withdrawal lets you ask the same question again.
  `ChoiceDetails` stores 2 to 4 different labels in `answers` and the next action in `then`.
  Give each label and the next action on one line.
  The first label names the primary button.
  `ChoiceAnswered` stores the selected label in `answer`, the close time and the delivery ID.
  The current owner can withdraw any choice on the item.
  The State column shows each open choice with its answers. The item log keeps the selected answer.
  Only a choice that nate can answer covers a matching Needs me sentence. The comparison ignores extra spaces.
  If no open choice covers the sentence, use the same words in `--what`.
  Only the item producer or List keeper can change the sentence with `update`.
  Other callers can ask the named item producer to change it.
  The List refuses a different question until the sentence changes.
  If the owner changes the sentence after the choice opens, both questions appear.
  An answer or withdrawal clears only the matching sentence. A different sentence keeps the Needs me mark.
  On an unparked item, the mark clears when no sentence, question or answerable ask remains.
  A parked item keeps its mark after Go, a choice answer, No or withdrawal.
  When parking ends, the mark appears again. The List sends no next-step notice for this change.
  The List checks the order of the log entries.
  A sentence that matches a choice stays hidden after an answer or withdrawal.
  If the owner sets the sentence again, the same words start a new question.
  Feedback in words leaves the choice open unless nate closes the item.
  With **Close item** or **Works**, the message includes the typed words and says that nate closed the item.
  It gives no withdrawal instruction.
  The usual recipient, the item owner and each open choice target receive one message per staff member.
  The List saves the recipients with the words. A later choice or withdrawal does not change the recipients.
  Without a choice, Studio sends the words to the usual recipients only. It adds no withdrawal instruction.
  Each failure stays on the row and open card through later updates.
  **Retry words** and server startup retry only recipients who still need the words.
  A closed card also offers **Retry answer delivery** for words that an answer recipient still needs.
  The Tell note uses the time of delivery confirmation when the record includes it.
  The owner, item producer or List keeper can withdraw the choice if the words answer it.
  Other recipients must ask the item producer to withdraw it.
  For example, use `the_list.py withdraw-ask L5 --ask A1 --reason "nate answered in words."`.
  A choice grants no permission.
- `the_list.py ask <item> --kind go --target <staff id> --what <step> --why <reason> --team <staff id> --stops <line> [--command <line>]` opens a Go request.
  Use `--kind go` only when work stops until the answer. Otherwise use `--kind approval`.
  The Studio shows an open Go request that waits for nate now under "Stops work now".
  The List producer, the item producer, or the named team that owns the item can open it.
  The CLI reads the List producer from `page.list.owner`.
  The existing Go command form without the three new flags still works for producers.
- The Go button in the Studio Go box calls `give_go` to save the grant. Approval uses the Approved button in the row.
- The No button in the Studio Go box calls `close_go_no`. The server tells the team to drop the step.
- `undo_go` reopens the request with the current grant ID during the first 10 seconds.
  Undo clears the grant ID. A check of that ID then fails.
- `go_check.py <go id>` verifies the target and uses the grant once.
  For new Go grants, the server saves `running` in the List before it returns `go ok`.
  A request with team details starts after the 10-second Undo period.
  Older ledger entries keep their existing one-use check.
- `the_list.py go-result <item> <ask> --state done|refused --result <line>` saves a running request's result.
  The team or the target can save the result. The List records the time in `result_at`.
- Run `go_check.py` directly before the action.
- `the_list.py go-result <item> <ask> --state not-started --result <reason>` returns a Go when no part of its action ran.
  If a part ran, send `done` or `refused`.
  Only the target can return it, because the target ran the check. The request goes from `running` to `given` with the same go id.
  The next `go_check.py` of that id prints `go ok` again. The item log keeps the reason.
  An older Go without team details stays `given`. Its ledger record decides whether it was used.
  The command asks the server, so it works from the Mac and from a session that cannot write the ledger.
  Repeat the command when it reports that the server is not available.
  A repeat after a later `go ok` of the target is a false report, because it frees the new start.
- `the_list.py go-close-in-tab <item> <ask>` records the Go that nate gave in the team tab.
  The team or the target can close an open request.
- `close_go_no` records a No on an open request.
- `the_list.py withdraw-ask <item> --ask <ask> --reason <line>` keeps the existing withdrawal path.

A picture answer closes a matching Go request with team details.
Approval saves `closed_in_tab`. Other answers save `closed_no`.
Older asks and approval asks keep the picture answer's reference.
If the item stays Delivered or Closed, the answer keeps the existing next step.
Otherwise, the next step tells the producer to act on the answer, including when a No returns the item to Working.

The List calls `go_notice.changed` after each saved Go state change.
The key is `<item>/<ask>`, such as `L12/A1`.
The List holds the item lock during the call to keep notice order.
The hook has no delivery implementation yet.
Its contract calls for a notice on `open` and retirement on `given`, `closed_in_tab`, `closed_no`, and `withdrawn`.

The owner has the turn while Nate awaits a reply, otherwise Nate has it, and an end action closes it.

## Change history on List items

`scripts/production/change_move.py` reads both sections of each change table.
It indexes each row by the original owner and number, including the hana A and D numbers.
The SHA-256 checksum covers the row bytes without the line ending.
The reader uses the resolved table path and row number to find the delivery file.

`obsolete_records.py` ranks the links to each item.
For a withdrawn change, the Item cell takes priority.
With no cell or link, the reader checks the second parent of the merge for `Change-Review-Item`.
A withdrawn change without an item or a recorded merge stays in the table for reading only.
The same rule applies when the second parent has no item.
The reader uses the commands checkout at `~/.claude`.
An unreadable merge or a missing item leaves the key unresolved. The plan reports the key and stops.
The plan also stops if an old form would open a different item.

Each change keeps its own report, submission scope, review link and entry in `record_details`.
A Validation report can keep the same key as a Change report.
The details keep the original merge text, check, picture ID, build, validation, verdict date and names of blank fields.
The item log keeps the source order, time, author, change key and request ID.
For a note with several lines, the log also keeps the original words in `extra_keys`.
The reader compares replies by source and exchange ID before the save.
A conflict stops the comparison. A reply or verdict that only the item has stays on the item.
The writer keeps each validation field that only the item has.
The writer keeps earlier `feedback_ids` and adds the question ID once when the delivery slot specifies `feedback`.
It closes a prompt without a verified reply or an open slot. The item log keeps the reply text.

The writer combines the histories for one item in one save.
It keeps the item type, owner, queue position, update time and original log entries.
Only a Task in New with an unjudged change moves to Delivered.
Delivery clears marks and the Needs me sentence only for Tasks on the delivery list.
The writer sets the ETA to Delivered and records the state change.
The next step gives the newest pending check on one line. A dated change takes priority over an undated change.
The move leaves saved answers for the normal writer after release.
The save sends no message. The release can mark these deliveries as seen in Studio.
The comparison checks the original item and the evidence for each change separately.

### Move the changes

Use a private map file outside the stores.
Start a live stop only with nate present and permission from workqueue.
Use the family release command for this move.

1. Run `scripts/lib/py scripts/production/family_move.py plan changes` to read the counts without a write.
2. Run `scripts/lib/py scripts/production/family_move.py map changes --out "$MAP"`.
3. Give simone the map and the list of Tasks that go to Delivered for approval.
4. Run `scripts/lib/py scripts/production/family_move.py move changes --map "$MAP"`.
5. Run `scripts/lib/py scripts/production/family_move.py check changes` during the stop.
6. Give simone the private report for the release or restore decision.
7. For release, run `scripts/lib/py scripts/production/family_move.py release changes`.
8. For a restore before release, run `scripts/lib/py scripts/list_stop/list_stop.py recover`.

The map gives the keeper, each row key, path, checksum, review state, destination and group.
The plan lists the picture IDs that lack a manifest. The proof compares the bytes of each available picture file.
It lists the writes and the items that go to Delivered.
For each write, it gives the count and SHA-256 checksum of the added log lines in order.
The checksum excludes the final Delivered entry. The writer records its time during the move.
The map also holds a checksum of the added history of each item, of each delivery slot and of each picture folder.
The check during the stop compares the slots and the pictures again.
The tool compares the map again under the stop before the first item write.

The tool saves the plan, inventory and report under `family-moves` in the showrunner state folder.
During the stop, the check compares each original body byte for byte and verifies the added log lines.
Only a Task on the delivery list can change its next step, state and ETA.
Its last log entry must record the delivery.
Each other item outside the writes keeps its entire body.
After release, the check follows transfers and checks the saved history on each current item.

The release checks the items again, sets the route to `moved` and checks the route.
It adds the new delivery keys to the Studio seen file before it releases the stop.
A repeat keeps all previous keys. Recovery leaves the seen file intact, including items that nate opens during the stop.
If release fails after `mark_seen`, the new keys stay. Each key includes the delivery time and affects only that delivery.

Run `scripts/production/family_move_proof.py changes` only inside a fresh sealed copy.
The copy needs the change tables. For each merge that proves a destination, include the commit objects for the merge and its second parent.

`scripts/production/check_changes_view.py` compares each change on its live List item with the backup of the stop and the saved change tables.
It writes no List item and no change table. It writes the files of `--rows` and `--json`, and it can fill the cache of Git ranges in the state folder.
It prints the count and the keys of the withdrawn changes that the live items name and do not show. A withdrawn change that a view shows is a difference.
A different title, filed date, log or table cell of a withdrawn change is also a difference. An item number that the old table does not have is not.
Its `--help` text gives the options, the permitted classes and the exit codes.

## Move old questions to List items

Run `scripts/production/family_move.py` with `scripts/lib/py`. The tool accepts five commands for questions.

- `plan questions` reads the old files and finds their items. It lists the items that need exchanges or a registration.
- `map questions --out FILE` writes the map for approval. Each source key occurs once.
- `move questions --map FILE` compares the approved map with a fresh map before the stop, and again under the stop. A difference before the stop starts no stop. Each difference prevents the move.
- `check questions` compares the old files and the items with the saved plan. It reads the route and prints sample links.
- `release questions` repeats the check, sets the route to `moved`, reads it back and releases the stop.

The plan includes every `issues/question-*.md` file in hanadocs and every Markdown file in each owner's `questions` folder.
A file without a Review number still counts. A closed question without an item stays in its old file.
An open question without an item stops the move.

The tool saves the keeper and each file's key, path, checksum, destination and open state in `family-moves/questions.json` under the showrunner state folder.
The map includes the registration group and the items that need writes.
The keeper must match the active List producer.
It adds missing exchanges to existing items. A closed submission without a reply keeps its question as closed.
The old record key identifies the file. A submission uses the exchange key `submission/question/<id>` on the item.
Different questions or different replies at the same exchange stop the move before the first write.
The move keeps an item-only reply with its time, author and evidence.
The source supplies the asker and time. A time with a zone keeps its zone.
For a question time without a zone, the move first uses the open time of the item, when the item was opened 0 to 3 minutes later.
For each time without a zone, it then uses the first log entry's zone when that zone is not UTC, then a saved time with the same clock reading.
A later answer of nate to a question that nate filed is one more message of nate.
If neither gives a zone, the time stays unrecorded.

An open question that still needs an answer on its question item gets a conversation, a registration and a link by question number.
The move keeps each item's state, type, owner, queue position, marks and update time. It sends no messages.
The old files stay unchanged.

The tool backs up the stores and saves a private inventory beside the plan before it writes items.
It compares item fields, bodies, queue files, queue positions, marks and staff top priorities during this stop.
Only the declared fields on planned items can change.
The private report shows the values before and after each item write. The tool prints its path.
The tool checks the sources, destinations, history, links and inventory before it writes the route.
The move leaves the stop in `switched` with the `source` route.
Only the family release command changes `.routes.json`. A plain `list_stop.py release` leaves the original route in place.
The history check uses the original inventory for saved times and replies.
It compares each exchange, direction, binding, registration field and conversation message.
A log entry that repeats a paired question or reply supplies evidence for that exchange.
The move keeps other prompts, earlier answers and closed pending questions. An unknown reply author stays unknown.
The number link check reads `list-question-links/<owner>/Q<n>` for each registered question in the plan.
Each link must name the planned item as `<keeper>/L<n>.md`.
A successful move leaves the List stopped.
The unit that moves the family operates the stop.
Run `scripts/lib/py scripts/list_stop/list_stop.py status` before and after each step, including each recovery attempt.

1. Check that the move ends in `switched`.
2. Run `scripts/lib/py scripts/production/family_move.py check questions`.
3. Give the report to simone for the release or restore decision.
4. After approval to release, run `scripts/lib/py scripts/production/family_move.py release questions`.
5. Confirm that the state is `released`.

A failed release check leaves the List stopped.
If release stops after the route write, repeat the family release command or recover the old route.
If the check fails or simone selects restore, run `scripts/lib/py scripts/list_stop/list_stop.py recover` instead of releasing.
If recovery stops before it finishes, run `scripts/lib/py scripts/list_stop/list_stop.py recover` again.
Confirm that the state is `released`. Recovery after release keeps the new data.

Run `scripts/production/family_move_proof.py questions` only inside a sealed List copy.
The proof stops the move after the first item and the last item.
It also stops before the switch, after the route write and before release.
It checks recovery at each point and after a failed route check. Recovery after release leaves the new data intact.
It checks that each simulated fault causes the expected check to fail.
The server accepts a direct form and two forms that wait in Undo during a stop.
The proof checks each save after release or recovery. It also answers a registered question in Studio.

## Move investigations and bugs to List items

Use the same five commands with `investigations` as the family.
Make a fresh map after the live join.
A bug without a destination stops the move before the first write, even when its state is read.
An open item takes precedence over a closed item.
Only a read investigation without an item can stay in the store alone.

The move keeps the source files and stores the map in `family-moves/investigations.json`.
Each item keeps its owner, state, queue place and existing reports.
The move adds missing reports and verified exchanges.
Each unread answer on a visible Review card stays unread on its item, even when the item is Closed.
The move keeps the read state of answers already on the List.
Mark read clears the unread mark on the item and leaves the old record unchanged.
The move map records which answers had a visible Review card.
The command `investigation.py read` marks replies through the time of the selected answer.
A newer answer on the same item stays unread.
Each source has its own `record_details` entry under `investigation/<owner>/I<n>`.
A later edit keeps the original details under `at_move`.
The item has no question registration for this move.
After release, the old file reads as closed. Use `investigation.list_evidence_record(key)` for the current report.
Studio uses the current item owner for the Owner filter and its counts.
Search accepts the old owner and number. The detail reads the history from the full item.
A new answer uses the same exchange and unread mark as before the move.

Run `family_move_proof.py investigations` only inside a fresh sealed copy.
The proof tests a missing bug destination before it prepares any missing links from step 14 rule 1.
It skips preparation when the copy already has the links.
It checks recovery, release, old forms and the queue place of an open item.

### Add a record family

1. Add one `FamilyMove` row to `FAMILY_MOVES` in `family_move.py`.
2. Give `records` a key, path and open state for each record. Make `digest` cover only that record.
3. Use one history type for `read`, `compare`, `join`, `save` and `describe`.
4. Return a `Comparison` with missing history or `HistoryComplete.MATCH`. Omit the link for a family without registration.
5. Declare `moved_fields`. Supply `change_source` and `change_history` for the proof.
6. Test the plan, combined history, recovery and fault checks in `test_family_move.py`.
7. Run `scripts/lib/py scripts/list_copy/list_copy.py run -- ~/.claude/scripts/lib/py ~/.claude/scripts/production/family_move_proof.py FAMILY`.

## Closed imports

Studio shows the saved verdict and the available fields from each live review on an imported Closed item.
It skips deleted proposals and changes.
When Studio hides Closed items, the page omits the list of import keys.
An old link requests only its item.

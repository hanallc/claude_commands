# Message clarity

`send.py` resolves staff names and addresses through one staff snapshot. Staff selects the row's `current_session`.
Unit names match their staff names exactly. Ambiguous staff names stop delivery.
A non-staff name uses a unique live roster session, locally before the peer.
A missing name exits 2 with a named note. It creates no relay or queue.
Explicit non-staff addresses retain their transport and queue behavior. Worker staff lookup uses native IDs from either machine's roster.
`--codex --session-dir DIR --to SLOT` remains a run-scoped worker selection.

## What it is

The user wanted every message sent to them to be checked for clarity by an agent that speaks for them. This feature does that. A written message guide sets the rules for pushes, questions and replies. Sessions load the guide with `/message_style` before they write to the user. Before any phone push is posted, a headless reviewer reads it cold against the guide. The reviewer can approve it, rewrite it, ask for missing facts or withhold it. A push that fails review is not sent, and the sender is told to revise it. Claude's built-in `PushNotification` is gated so it cannot bypass the review. Every fixed script push is a catalog entry that has been approved ahead of time. When a showrunner asks the user a question in a reply, the question is registered and reviewed first; no hook checks the reply (user, 2026-10-19). A nightly `messages` pass measures how messages did and proposes new guide rules.

## How it works

### Sender identity

`send.py` reads the sender's native ID through `roster.sender_identity(os.environ)` once per send.
A Codex thread ID takes precedence over an inherited Claude director hint.
Claude identity comes from the runtime registry checks.
`--from` remains the display and reply name. It does not select the native ID.

Every agent message includes `Sender native id: session:<id>`, `Sender native id: codex:<id>`, or `Sender native id: unavailable`.
The generated metadata forms one block directly after the preview line.
No sender gets an authority line. The sender lines name the sender for each message (user, 2026-11-13).
The stamp proves runtime attribution, not authentication.
Code under the same operating-system account can set its environment.

`Message.stamp` stores a known Claude sender, a known Codex sender, or an unavailable sender.
Queue records and message log records store its address in `sender_native_id`.
SSH forwarding preserves the origin stamp. The receiving shell does not replace it with its own identity.
`--forwarded-sender-stamp` requires `--here` and an environment with `SSH_CONNECTION`.
This context check prevents accidental use. It does not prove that `remote()` supplied the stamp.
A session can inherit `SSH_CONNECTION`. Code under the same account can also set it.
Queue recovery preserves the stored stamp. An old record without the field has an unavailable sender.
A drain never attributes an old message to its own runtime.
Delivered caller lines that start with `Sender native id:` get a `> ` prefix.
Rendering first converts CR, CRLF, and Unicode line separators to LF.
This rule covers the summary, body, sender name, and forwarded display text.
The prefix also applies after leading spaces. Generated stamp lines keep their original form.
Queue records and logs keep the raw caller text.
These fields do not change the recipient, reply name, or message key.

### A send to a former name

A name can have no live session and no current staff row. If exactly one staff row has it as a former name, Send refuses the message.
The refusal is `<old> is now <new>; send to <new>`, with exit 2. Send saves no text, because the sender still has it.
Send reads only the staff rows and the names of the live sessions on this machine for this refusal. It does not read the other machine.
A session without a staff record on the other machine can have the old name. The staff record decides.
The sender can address that session with `--machine` or its session ID.
A name that is a former name of two rows, or of no row, keeps the usual result of a missing or failed lookup.
With `--machine`, the named machine does the lookup.
A kept message uses the staff ID, so a rename does not change its recipient.
Send saves no queue row for a name without a staff row.

### A transferred mailbox

A staff row with `"mailbox": "cargo-courier"` is transferred. `mailbox_guard.py` decides if `send.py` can use the mailbox of a row.
`mailbox_transfer.py start` writes the field only when the old mailbox of the member is empty, so `send.py` delivers the saved mail first.
The check covers these places:

- The queues, the groups, the pause files, the open claims and the unread requests of the member on this machine. An address can be an ID, a name in each letter case, a path or a `-unit` form. If `start` cannot find the recipient of a row, it refuses and names the file. A row to a complete ID that no staff member has now stops no start, and `start` prints the number of these messages and their files. If one address is a former session of the member, a person must read them. An unreadable folder also refuses the start.
- Each unresolved reply. `start` finds the member from the relay sender. If it cannot find the member, it refuses and names the file. `send.py` ends a readable reply after 15 minutes. It never ends a damaged reply, so a person must read that file and remove it.
- The input of the current session. For Claude, `start` searches the transcript under the pause lock, and then only the new part under the message lock. For Codex, it reads the queue of the daemon under the pause lock and again under the message lock. If the session ended, the refusal says to run `agents resume` first.
- The same places on the other machine, without the input of the session. That machine runs the same functions and returns only paths, addresses and the forms of the mail, and `start` applies the same rule to them. `start` refuses if that machine does not answer, or if its copy of the repository does not have one of the functions.
  `start` first refuses an unread request on this machine, because that request can go to the other machine. It also refuses if the session changes during the check.

The refusal names each file of the queues, the replies and the requests, and the other machine if the file is there. It also tells a person how to continue.
No program delivers a `peer` row without `peer_host`: the other machine refused it. A person must read the message, send it again and remove the row.

A message with `delivered_unconfirmed` can already be with the member, and `send.py` does not deliver it again. The refusal names its file and the `send.py retire` command that removes it. No command removes such a message for a `codex:` or `peer:` address, so a person removes the row. A person also removes such a row on the other machine.

`start` refuses a paused member. The refusal says to run `agents resume` first.
A second `start` for a transferred member also refuses if the old mailbox has mail, and the field stays. No person writes the field by hand, because such a write checks nothing.
`start` holds the message lock of `send.py` during the staff write and the index build. The build takes 5 seconds at most, and each sender waits for that time.
Before the write of the field, `start` runs `cargo-courier move start --mailbox <name>` for the two mailboxes of the member. If one command does not end with 0, the field does not change. With exit 5, run `start` again later.
An announcement without a key takes no pause lock. The last checks of `start` are under the message lock, so they find its message.
Before the first `start`, the hand-over of `send.py` to cargo-courier must be on `main`. A `send_later.py` timer runs the `send.py` of `main`. Without the hand-over, its message for a transferred member is refused.

After a transfer:

- A duty can move to a transferred member. No check stops this move. The notices of that duty that only `send.py` delivers then go to the other holder of `MESSAGE_OWNER_NOTICES` or `UNROUTED_ALERTS`.
- The account move of a transferred Codex member can stop, because `send.py` refuses to save the inputs of the old session in the old mailbox.
- After `mailbox_transfer.py rollback`, the mail in cargo-courier stays there, except mail that `--take-mail` already took. cargo-courier delivers it when the member is active and the route is on. No command lists it. The rollback prints the folders with the messages that have no confirmed delivery. Failed messages and messages with an uncertain delivery also stay there. It also prints the `wake` commands, which start only the work that is due.
  While a message waits there, the member gets the wakes, the restore and the notices of a member of cargo-courier. `staff-accessors.md` gives the rule.
  Mail in `session-<conversation id>` or `codex-<conversation id>` counts only while that is the current conversation of the member. If the member starts a new conversation after the rollback, the mail in the mailbox of the former conversation counts no more, and nothing starts its delivery. Mail in `staff-<id>` is not affected.
- If cargo-courier does not work, `mailbox_transfer.py rollback MEMBER --take-mail` brings its mail back. See "The way back from a cargo-courier that does not work".
- If a rollback occurs before the recovery of unread messages ends, the reader for failed messages has a notice, and the member can also get the message.
- A `start` can write the field between a new session of the member and the unread request for the previous session. The recovery then gives each unread message to the reader for failed messages, so no message is lost.

`send.py` stores no message for a transferred row, or for a row with an unknown value in this field.
It reads the field from the record on this machine again before each write, under the lock of the mailbox. If it cannot read the record, it writes as usual.
The check covers the staff ID, the queue key, and the session or socket address of the member.

- `send.py` gives a new send to `cargo-courier send --to staff:<id>` one time and returns its result. See "The hand-over to cargo-courier".
- A send to a row with an unknown value is refused with exit 2. Send saves nothing, and the message key stays free.
- A send from another machine is refused before the receiver saves a record. If the message already waits on the sending machine, it stays there.
- A release leaves the saved messages in their files and starts no timer. It writes one line to the log.
- For a transferred row, the release also starts `cargo-courier wake --mailbox <name>` one time for each of its two mailboxes: `staff-<id>`, and `session-<conversation id>` or `codex-<conversation id>`.
  If the program is absent, the release prints one line. A failure of one start does not stop the other. Errors of the program go to `staff.courier.log`.
- A saved socket queue of the member stays in its file. A message that reached the copy limit goes to the archive, as for each member.
- A saved relay reply to the member stays in its file for up to 15 minutes after the time of the reply. The first recovery after that time moves it to `undelivered-replies`.
  The sender of the reply then gets a delivery notice.
- The run result of a transferred worker goes to its director, also after a stopped pass. The result of a stopped run goes to the reader for failed messages, not to the director. If the director is absent, it goes to the reader for failed messages.
- A run result, a worker result and a delivery notice for the member go through its outbox. See "The outbox of a transferred member".
- The message that continues a member after a pause goes out one time as urgent mail, after the pause mark is removed. If the send fails, the command that ends the pause reports it.
- The recovery of unread messages gives each message of a transferred row to the reader for failed messages, one time. The reader gets a second copy only if no reader existed at the first pass. The request then ends by the usual rules.
- `send.py pending` and the Codex queue hook still show the saved messages of the queue folder to the member. They read only that folder, so they do not show held groups.
- The sender of a message that waits in a queue or a group of the member gets no late notice. This can occur after a manual change or if `--take-mail` stops before the owner changes. Run `rollback` again to start delivery.

#### The way back from a cargo-courier that does not work

Only one transfer command runs for a member at a time. A second `start` or `rollback` waits for the member lock and reads the staff row again.
Run `mailbox_transfer.py rollback MEMBER --take-mail` on the machine of the member. The command checks the machine before it marks a mailbox.
`courier_move.py` runs the commands of cargo-courier and reads their lists.

1. It saves a mark for each mailbox of the member: the file `staff.courier.stopped/<name>` beside the staff record, with the word `stopping` and the staff ID of the member. If a stop did not end and the member then got a new conversation, the next run finds the former mailbox by this ID. If that mailbox does not exist, it has no mail, and its stop is complete.
2. It runs `cargo-courier move stop --mailbox <name>` for each one. The mailbox then refuses each new message, also if it did not exist before, and the command prints its messages. The program runs the command again after exit 5 (a delivery is open) and after a list whose lines do not agree with the counts in its first line. It checks the 120-second limit after each command. One command can take 60 seconds, so one mailbox can take about 180 seconds.
3. It sends one notice for each uncertain or failed message before it marks the mailbox as `taken`. The notice gives the message ID, sender, date and time. No program sends either message again. If `send.py` owns the mailbox of the sender, the sender gets the notice. Otherwise, the command prefers a reader for failed messages whose mailbox belongs to `send.py`.
4. It takes the pause lock and then the message lock. It checks the owner and the conversation again. If either changed, it asks for a second run before it saves mail or writes `taken`. It saves all waiting messages in one write in the staff queue of the member. Then it saves the page keys, writes `taken` for each mailbox that it read and removes the field. It holds the message lock during the staff write and the index build.
5. `send.py` delivers the saved messages with their first sender. The command prints the number of messages in each state, and the ID and the sender of each failed or uncertain message. If cargo-courier cannot read the file of a message, the sender is the address in its list, or "an unknown sender" if the list has only a checksum. No program sends a failed message again.

If cargo-courier cannot stop one of the mailboxes, the command changes no owner and names the mailbox. Run `mailbox_transfer.py rollback MEMBER` to give the mailbox to `send.py` without that mail. It takes the mail of each mailbox that stops, removes the field, and prints the name of each mailbox whose mail stays in cargo-courier. That mark stays `stopping`, so a later `--take-mail` can take the mail.

If the program stops at a step, the field stays or the mail is saved. Run the same command again. A saved message has the ID of cargo-courier in `kept_id`, so a second run saves no second copy while the message is in the queue.
A member without the field can also use `--take-mail`, for example when cargo-courier fails after a usual rollback.

- After `rollback`, a mailbox with the mark `taken` gets no wake, no restore and no notice from the staff writer. A mailbox with `stopping` still has its mail, so it gets them.
- `start` refuses a mailbox whose mark is `stopping`, because `move start` removes the waiting messages from cargo-courier. `rollback` without the option then also takes the mail. After `taken`, `start` removes the mark just before the mailbox takes mail. If `move start` then fails, `--take-mail` can give the member a second copy of mail that it already has. No person runs `cargo-courier move start` by hand.
- The command takes mail from a former conversation only if its stop did not end. Both `--take-mail` and a plain `rollback` that completes a stop list waiting conversation mailboxes with no current staff row. The list excludes mailboxes with the mark `taken`. The command leaves the listed mail in cargo-courier.
- After `--take-mail`, `send.py` keeps the page key with the words that cargo-courier returns. The page shows that the words wait and closes the reply after delivery. For words that cargo-courier does not return, the page continues to ask cargo-courier for proof of arrival. If the message keys are not readable during the move, the command saves the mail and prints a line. The page then stays open after the delivery, and a person closes it.
- The holder of the duty in the setting `courier.alert.duty` of cargo-courier moves in first and moves back last, because cargo-courier saves its alerts only for a member of cargo-courier.

#### The hand-over to cargo-courier

`courier_send.py` makes the message ID and reads the results. `send.py` starts the program.
The hand-over occurs before each write of `send.py`. The quiet period, the groups, the pause hold and the repeat guard of `send.py` do not apply.
If the field changes later in the same send and nothing was sent, `send.py` releases the key and runs the send again. That run hands over.
If the holder of a worker must get the message and is transferred, the holder gets the text with the heading that names the worker.

The command has `--id`, `--to`, `--timeout`, and `--from` when the caller names a sender. Urgent mail has `--urgent`. Mail that the user wrote has `--human`.
The text goes to standard input. `send.py` stops the program after the larger of `--timeout` and the urgent time limit of `cargo-courier`, plus 10 seconds.
The program itself ends at most 5 seconds after that limit. The other 5 seconds are for its start, its exit and a slow disk write.
A send with `--once-per-key` or `--recipient-key`, and a send to a test role with `--delivery-id`, holds its delivery lock during the call. Another such send then gets `RETRY`.
Each other send holds no lock during the call. If two sends of one such key run at the same time, the second finds the claim of the first and follows the rules for a repeat.
`cargo-courier` then makes one copy of the message.

A message with a key saves its ID, the staff ID, the text hash and the urgency in the key claim before the program starts.
The claim stays until a result ends it. A repeat that finds the claim follows these rules:

- Routine mail starts `cargo-courier send` again with the saved ID. The program returns the saved result and makes no second copy.
  If this attempt fails, `send.py` starts `cargo-courier status` one time and uses the saved result.
- For urgent mail, `send.py` starts `cargo-courier status` first. `SENT`, `KEPT` or `FAILED` is the result.
  Each other answer starts `cargo-courier send` again with the saved ID. The member can then get the message two times, and no message is lost.
- Another text does not go out under this key, unless the repeat window is zero. `send.py` saves it in the outbox. The claim stays. `send.py reopen KEY` removes it.
- If the program refuses the repeat, is absent or does not start, the result is `PENDING` and the claim stays.
- If `cargo-courier` prints bytes that are not text, the result of the send is `PENDING`, because the program can have sent the message.
- If the time of the operation ends between the second `send` and `status`, the result is `PENDING` and the claim stays.

A claim has a time limit. The repeat window of the present send sets it:

- With a window above zero, the limit is the window, but not less than the longest time of the `send` call and the `status` call of the earlier send.
- Without a window, or with a window of zero, the limit is `courier.receipt.keep_hours` in `config/send.conf`, or 24 hours without this setting. A `--once-per-key` key also has this limit.
- With a window of zero, another text is a new message. It gets a new claim and a new ID at once. The same text uses the saved ID inside the limit, if no other text came between them. If text A comes again after text B, it is a new message.

A send after the limit is a new message. It gets a new claim and a new ID, also with another text and also when it is urgent.
The `PENDING` result and the refusal of a `--once-per-key` key name the `send.py reopen` command that removes the claim before the limit. After the limit, the member can get the message two times, and no message is lost.
The claim of a `--delivery-id` send has no time limit.

A key can have a marker of the old transport: an earlier delivery of `send.py` to this member that has no result.
The limit of a claim applies to the marker too. Inside the limit, the marker gives `PENDING` and `send.py` does not start the program.
This is not so for an uncertain send to a worker or to a Codex conversation whose member moved during that send. Its marker does not name `cargo-courier` or a saved delivery. The next send can then give the message a second time, and no message is lost.
With a window of zero, the marker of another text ends at once. After the end, the hand-over removes the marker and sends the new message with a new ID.
The marker of a `--delivery-id` send has no time limit.
A hand-over does not remove the marker of a message group. A send to a member that is not transferred does not remove a marker of the old transport by this limit.

| Result of cargo-courier | Result of send.py | Key |
| --- | --- | --- |
| `SENT`, `KEPT` | The same | Accepted |
| `PENDING`, no usable result, a signal, a stop at the time limit | `PENDING` | The claim stays |
| `HELD` | `HELD` | The repeat window applies. A once key is not accepted. |
| `REFUSED`, `FAILED` for a first send | `KEPT`, and the message is in the outbox | Accepted |
| `FAILED` for a repeat, and the saved result is `FAILED` | `KEPT`, and the message is in the outbox | Accepted |
| `FAILED` for a repeat, and the saved result is `SENT` or `KEPT` | The saved result | Accepted |
| `FAILED` for a repeat, without one of these saved results | `PENDING` | The claim stays |
| The program is absent or does not start for a first send | `KEPT`, the message is in the outbox, and one notice each day to the reader for message notices | Accepted |
| The time of the send ends before the program starts for a first send | `KEPT`, the message is in the outbox, and no notice | Accepted |

For each `PENDING` result, the reader for failed messages gets one copy of the message with the words "Delivery remains unconfirmed. Do not resend the message."
A repeat of the key gives no second copy to the reader.
These sends have no copy in the outbox: a send of the program `agents lifecycle` with `--once-per-key`, the prompt of an account move, and a send that is not counted (`--no-accounting`). They return the result of `cargo-courier`, and the key is free after `REFUSED` or `FAILED`.
A send to a test role with `--delivery-id` and without `--once-per-key` also has no copy in the outbox, and the reader gets no copy for `PENDING`. Its caller gets the result.

After the result line, `send.py` prints `SEND_HANDOFF`, `SEND_ID`, `SEND_STATE` and `SEND_ACTION` when `cargo-courier` gives them.
For a test role with `--delivery-id`, a `PENDING` result says `delivery '<id>' is uncertain`.

An announcement of the user and the pause notice of `agents pause` go to `cargo-courier` as urgent mail, so a pause or a batch does not hold them. They also have `--human`, so the repeat rule does not refuse them.

- If `cargo-courier` refuses or fails an announcement, the outbox keeps it. The report of the announcement lists the session as not reached, and the text arrives later.
- If `cargo-courier` refuses or fails a pause notice, the outbox does not keep it, because a late notice could stop a member after its pause. The reader for failed messages gets it.
- `agents pause` prints one line with the result for each pause notice without a proof of arrival, also when `cargo-courier` saved it.
- `cargo-courier` can save a pause notice and deliver it after the resume. So the notice has one more sentence: if a message or a start after the time of the notice told the member to continue, the member does not stop.

A resume message with a key is refused, because `cargo-courier` cannot keep its rules. `agents resume` sends a transferred member the text as urgent mail without a key.
A program can start `cargo-courier send` without `send.py`, when `session_send.send_argv` selects it. The outbox then has no copy, and the program must use the exit code.

#### Words of the user from a page

A page sends the words of the user with `--review-delivery`. It sends the same key again until it reads a proof of arrival. Only `SENT` with the state `confirmed` is a proof.
The notice about a stopped run (`kill_action.py`) and the urgent notice of a List item (`the_list.py`) use the same option. After `SENT` or `KEPT` they do not ask for a proof. After `PENDING` they send the same key again, and the rules for a repeat apply.

- If `cargo-courier` accepts the words without a proof, the claim stays. Each repeat of the page starts only `cargo-courier status` with the saved ID. No repeat makes a second copy, also when the page has another text.
- If `status` gives a proof, the key is accepted and the page closes the reply.
- If `status` gives `FAILED`, the page gets `FAILED`. It shows the failure and warns the showrunner.
- If there is no record, no usable result or no program, the page gets `PENDING` and asks again.
- After `session_batch_minutes` without a proof, `send.py` prints `SEND_NOT_ARRIVED` before `SEND_ID`. The reader for failed messages gets one copy of the words, and the page keeps the reply open. If the page has another text now, the copy has the new text and says that this text was not sent.
- If the first send gives `REFUSED` or `FAILED`, or the program is absent, the page gets a failure at once. The outbox has no copy, and the key is free.

#### The outbox of a transferred member

The outbox holds the messages that `cargo-courier` must still get. Each transferred member has one: the queue `staff:courier-outbox:<staff id>`.
It has the same form as each other queue in `send.py`, and no staff row has this ID. Thus it is not the old mailbox of the member.
`send.py` puts these messages in it:

- A run result for a member that is not a worker.
- The result of a worker for its director.
- A delivery notice.
- A message that `cargo-courier` refused or did not deliver, that waits for a program that is absent, or that has another text than the open send of its key. Its first line names the sender.

A row has its own key. The same message enters the outbox one time. A row that is saved is not lost at a stop of a program.
A stop between the end of the send and the save of the row loses the message, and its sender gets no result.
The release worker sends each row with the options `--key` and `--once-per-key` of `send.py`. `cargo-courier send` gets the name of the sender in `--from`, and not the Codex ID of the session that started the worker.
If a stop comes after the send and before the row leaves the outbox, the next try finds the accepted key and sends nothing.

| Result of a try | The row |
| --- | --- |
| `SENT`, `KEPT`, or the key is accepted | Leaves the outbox |
| Each other result | Stays for the next try. The first two waits are 60 and 120 seconds. A new message in the outbox starts the next try of each row at once |
| The third try without acceptance, or 15 minutes after the save | Goes to the next reader and leaves the outbox |

`delivery_copy_limit` and `session_batch_minutes` in `config/send.conf` set these two limits. If the last result is `PENDING`, the text for the next reader says that the arrival is unknown.
The next reader is the holder of `MESSAGE_OWNER_NOTICES` or of `UNROUTED_ALERTS`. A holder whose mailbox stays with `send.py` comes first, because the fault can stop all sends of `cargo-courier`. The member and a reader that had the message are no next readers.
If there is no next reader, `send.py` writes the message to `undelivered-messages`, prints one line, and the row leaves the outbox.

If the program is absent and each reader is transferred, a row waits in the outbox until the program is back. `send.py` also writes the message to `undelivered-messages` and prints one line.
The notice about the absent program itself follows the same rules. It goes first to a duty holder whose mailbox stays with `send.py`.
If the holder of `MESSAGE_OWNER_NOTICES` is transferred, the holder of `UNROUTED_ALERTS` gets it. If both are transferred, the notice waits in the outbox and arrives when the program is back. Until then, the log line, the file in `undelivered-messages` and the push to nate show the fault.
Thus one of the two duties must stay with a member whose mailbox stays with `send.py`. `mailbox_transfer.py start` refuses to transfer the last such member. A change of the duties has no such check.

`courier_alarm.py` sends one push to the phone of nate when `cargo-courier` does not start. The push needs these two conditions:

- The first failed start is 10 minutes old (`courier_index.DUE_NOTICE_SECONDS`), and no send of `send.py` started the program after it.
- The oldest row in the outboxes of this machine is 10 minutes old.

Each failed try of a saved message checks the conditions, so no timer is necessary. A new send does not check them, because its message is not on the disk yet and its caller can have a short time limit.
The push names the cause, the number of rows and the command that shows them. The number includes the notices that wait.
The file `courier-fault` in the state folder of `send.py` has the time of the first failed start. The next start of the program removes it, also if the program refuses the message. The file `courier-fault.told` has the time of the fault that nate knows.
Thus one fault gives one push, and a new fault after a good start gives a new push. If the push fails, the next failed start sends it again. A stop between the push and the save of `courier-fault.told` can give a second push.
If a queue row lacks a text value for `time`, `read_queue` skips it. The row stays on disk.
If the alert check cannot read a time or prepare the phone text, `send.py` prints one error line.
The release worker continues with the other messages.
Alert 83, **cargo-courier stopped**, on the Alerts page controls this push.

`cargo-courier` and `courier_unread.py` read the alert duty from `courier.alert.duty` in `config/send.conf`.
The default is `message-owner-notices`. For an unknown duty, `courier_unread.py` prints one error line and exits with code 1.
`cargo-courier` saves each alert in the `pending/` folder of the duty holder's mailbox, `staff-<id>`.
Only a holder with a mailbox in `cargo-courier` can receive an alert. An alert without a file gives no push.

`courier_unread.py` sends nate a push when an urgent message with the identity reason `service_notice` waits for 15 minutes.
A sender usually gets a routine notice. If a direct message has no proof of a read, the sender gets an urgent notice.
The check includes that notice when the duty holder sent the message.
The file `courier-unread.told` in the state folder of `send.py` lists the IDs of the late alerts that nate knows.
At each tick, `notifier.sh` starts the check only if one of these conditions applies.

- A late urgent service notice in a staff mailbox has an ID outside the list.
- An ID on the list has no file in any pending folder.

The check removes old IDs even when it sends no push.
While a known alert still waits for delivery, the check adds new late alerts to the list without another push.
A `direct` claim in `delivery/` records a direct message. That message has no file in `pending/`.
An uncertain delivery or a rejection without a retry does not prevent a push for a new late alert.
The check reads the claims again for each new alert because a late refusal can permit another try.
If a claim in the mailbox has damage, the check permits another push for a new late alert.

Alert 84, **cargo-courier alert not read**, on the Alerts page controls this push.
If the push fails or alert 84 is off, the next tick starts the check again.
Each tick can also start the check if the duty has no valid holder or the new file belongs to another holder.
The same rule applies if `send.py` took the mailbox or the file matches the text check but contains invalid data.

A `SENT` result of a notice proves that its reader received it. A saved run result can then leave its queue.
A `KEPT` result gives no such proof. The saved result stays in its queue, without more tries.

A keyed send to a staff member reads the key file one more time than before the transfer.

### Shared ad hoc reviews

`/adhoc_review join <staff name>` opens the owner's review on the same machine.
The owner keeps the decision document from the solo workflow.
If sharing cannot start, the owner continues the solo review.
The helper stores the shared record at `~/.local/state/adhoc_review/.shared/<owner-session-id>.md` with mode `0600`.
One file lock covers changes to the item list, claims, and decisions in the shared record.
The owner uses `claim` and `decide`. A joined session uses `next` and `record`.
Both claim commands return items in review order with stable IDs and saved decisions.
Without `--item`, `next` returns the current item or claims the first available item.
`leave` releases a joined session's claim.
The helper requires a verified process start to save a joined session's PID and start.
A joined session keeps its claim while the saved PID runs with the saved start time.
The helper releases the claim when the shared reader reports a zombie.
The helper checks existing claims without reading the registry or a socket.
Joined sessions can claim items, save decisions, and release claims while the owner is absent.
The owner's claim stays with the owner.
The owner's `end` freezes the shared record and returns the final decisions.
Only the owner's `end --finish` removes the shared record. The owner saves the decisions first.
Each session has an item count for the statusline.
Joined sessions apply the count after `join`, `next`, and `record`.

### Producer and director message batches

`send.py` saves normal messages to staff members with the producer role.
`KEPT` confirms storage.
A refusal during release keeps the group in its reservation.
The log records `kept` and the refusal reason. The release still returns the refusal.
The stable staff ID identifies the batch when the producer's session changes.
The normal release delay is `producer_batch_minutes` in `config/send.conf` and defaults to 15 minutes.
The delay starts at the first saved message or nate's last typed input in the producer's tab, whichever is later.
Prompts from peers leave the release time unchanged.
The same timing applies during an ad hoc review.

A message to a showrunner that does not join a director group follows the typing rule.
It waits in a staff-ID group only while nate types in the showrunner's tab.
It waits when nate's last typed input there is less than `producer_batch_minutes` old.
The group goes out `producer_batch_minutes` after that input. A saved message does not move the time.
An urgent message joins a group that can go at once.
Send delivers it separately if a saved receipt still needs a check.
`review_hold.batch_wait()` names the rule for each role: `GROUP` for a producer, `WHILE_TYPING` for a showrunner.

A showrunner, unit director, or producer can send a message to a director group.
The sender omits `--from` or gives its own staff name.
The recipient is an active Claude showrunner or unit director.
`send.py` checks the owner of the live socket before it stores each message.
The first message starts the delay in `session_batch_minutes`, which defaults to 15 minutes.
The release sends one message with the text, sender, and time of each entry.
The size check counts the full notice in UTF-8 bytes, with the sender, Sent, and receipt lines that the delivery adds.
If the notice would exceed `director_batch_bytes` in `config/send.conf`, `send.py` releases the current group before it stores the next message.
The save repeats the check under the group lock. A message that two senders race past the limit uses direct delivery.
A reservation saved before a lower limit is released whole.
A message larger than the group limit uses direct delivery.
Urgent messages and messages with `--key` bypass the group.
The prefixes `URGENT:`, `FAULT:`, `OUTAGE:`, and `BLOCKED:` bypass the group.
A recipient without a confirmed Claude socket uses normal delivery.
The release marks the group before its first attempt to take the conversation lock.
The next lock holder checks the marks and releases due groups before it sends a message or changes state.
Standalone commands that set a hold or migrate a session pass the locked file to `send.py release-director-batch --under-lock`.
They wait for the release attempt and keep the lock throughout the state change.
This rule also applies to `deliver-kept` and `send.py pending` without a recipient.
If no sender takes the lock, the unlock callback starts a release for each waiting group.
The release removes the mark when it takes the lock.
If the sender cannot verify the director’s process lifetime, the release returns `retry`.
The parent continues its state change. Each group keeps its saved messages and receipt.
The timer retries these groups after `director_batch_retry_seconds`.
An ordinary send that joins a group for the same director also retries the group immediately.
The unlock alone starts no retry after the release takes the lock.
The callback and sender check the same saved group and receipt to prevent duplicate delivery.
Each message retains the “release by” time that the sender saw.
Send saves `notice_at` in each new group message.
The deadline is one interval after the release time.
Director groups use `session_batch_minutes`. Producer groups use `producer_batch_minutes`.
At each retry, the worker checks each message with a deadline.
The worker delivers older messages without a deadline and sends no late notice for them.
The worker skips saved delivery notices unless the recipient has no staff record.
In that case, the worker sends one notice to the current holder of `MESSAGE_OWNER_NOTICES`.
The worker records a separate receipt for each saved notice after acceptance.
A usual late notice ends with the message ID, so the repeat guard does not hold notices for different messages.
For a usual late notice, the worker records the attempt after the send ends.
A refusal or hold ends that attempt.
If a busy lock or an error stops the send, the worker tries the notice again on the next retry.
The worker continues to retry the original message.
If the sender has no staff row, the holder of `MESSAGE_OWNER_NOTICES` gets the usual late notice with the sender name.
With an incomplete staff list, the worker saves no attempt for that message and checks again on the next retry.

For an ordinary message with an ID, the worker checks the complete staff list.
If neither the staff ID nor the current session matches, the worker sends “Recipient has no staff record”.
The notice starts with the recipient address, the message ID and the instruction to contact the owner of the work.
The worker includes the first ten words of the message and names the sender.
For a saved delivery notice, the worker includes the full text of that notice.
The message stays saved for delivery if the recipient returns.
If the sender has no staff row, the holder of `MESSAGE_OWNER_NOTICES` gets the notice.
If no single member holds `MESSAGE_OWNER_NOTICES`, or the staff row of that member names an unknown mailbox owner, the holder of `UNROUTED_ALERTS` gets the notice.
This rule applies to each notice that `send.py` gives to the holder of `MESSAGE_OWNER_NOTICES`.
If a staff row names an unknown mailbox owner, `refused_send.py` refuses the send and gives that holder one notice for each wrong value.
If cargo-courier owns the mailbox and its program is absent, `send.py` keeps the message in the outbox. A duty holder gets one notice per machine each UTC day.
If the late group belongs to that holder, the holder of `UNROUTED_ALERTS` gets the late notice.
If no other single member holds `UNROUTED_ALERTS`, the worker checks again on the next retry.
If a reader refuses a saved notice, the notice goes one time to the holder of the other duty.
While that duty has no single holder, the notice stays active and the worker tries again.
The worker records this notice after acceptance. A stop before acceptance permits another attempt.
The same receipt prevents a second notice when the recipient leaves or returns.
A reservation without a delivery receipt also gives this notice for a saved delivery notice or a message without a known sender.
Its other messages use the usual late notice.
A pause transfer gives this notice for each late message, when a worker checks the group.
The startup scan skips a group that has only a pause transfer and a saved pause file.
The same scan looks for an open pause file that belongs to no staff member.
If the staff list is complete, the holder of `MESSAGE_OWNER_NOTICES` gets one notice for that file.
The notice gives the machine, the path, the number of new messages and the first new message.
If `send.py` cannot read the file, the holder gets one notice with the error. The file stays unchanged.
The scan then adds a marker line at the end of the file. A later message in the file gives a new notice.
For a reservation or a pause transfer, the notice says that the message has no delivery receipt.
Director groups, result messages outside a pause transfer and incomplete staff lists use the usual late notice.
They give no notice about a saved delivery notice.

When a staff member changes Claude sessions, Staff saves a release request after it commits the change.
The request names the staff ID and the previous session.
Staff skips a previous Codex owner.
For a legacy owner without a receipt, Staff requests recovery even if the session kept a Codex home.
Staff checks local transcripts when it cannot identify the previous host.
If Staff cannot save a request, it sends a notice to the pending reader.
If the release inbox refuses all writes, the notice goes directly to the mailbox of the pending reader.
For a remote transcript, the authority saves a forwarding request before it replies.
Only the authority starts recovery. The caller does not repeat it after a successful reply.
The release worker forwards the request to the previous host through Staff.
The authority keeps the request until that host confirms the local request.

The release worker reads the previous transcript immediately.
The worker marks the request for a final read if the registry cannot confirm that all previous processes ended.
Each normal retry checks the registry for all processes of the previous session.
The request stays open without another transcript read until the registry confirms that none remain.
A retry that cannot read the registry counts as a failure and can give a notice. A live process does not.
The worker then reads the transcript again to recover late messages.

The worker matches each previous peer enqueue by Delivery ID, final batch receipt or a hash of the message body.
A user record, a queued command attachment, a remove or a popAll in either session confirms the matching message.
A bare dequeue gives no evidence of receipt.
The worker recovers intact messages before it reports damage.
It sends the pending reader the file and line of each damaged enqueue that can contain a previous peer message.
It reports an incomplete last record only after all previous processes ended.
If the notice fails, the worker keeps the request and retries the notice.
It keeps each remaining message in the staff mailbox and sends it to the current session.
Each recovered message starts with a line that gives the date and time of its first arrival.
The line says that the previous session did not read the message and asks for a check before an action.
The transcript has no age limit, so a message can be some days old.

A process restart that resumes the same session loses the messages in its queue.
The session start hook asks Staff for a recovery when a Claude session of a staff member resumes.
The request names that session and the time of the restart.
The worker reads the transcript once and ignores each message that arrived after the restart.
The new process holds those messages in its own queue.
The worker then saves the restart time in `queue/<mailbox>.recovered`.
A later recovery of that session skips the messages and the damage from before this time.
The same file holds a start position for each transcript file of that session: a byte offset, a line number and a mark.
The mark is the length and the hash of the last bytes, at most 4096, of the line directly before the position.
The position is the start of the first message record from the restart time or later. Without such a record, it is the end of the read.
If the last record has no line end, the position is the start of that record.
A later recovery of that session starts its read there, so it reads only the new part of the transcript.
The path, the device and the inode identify the transcript file.
A replaced file or a missing or damaged position causes a full read.
Before a scan of a plain file continues at a position, the worker compares the mark with the bytes in the file.
This check applies to a start position and to the saved position of a scan that timed out. A difference causes a full read.
After such a difference, the full read keeps the messages that an earlier try found.
The check does not find a rewrite that has the same bytes directly before the position.
The worker does not compare a compressed transcript, because nothing rewrites it.
Without a saved time, the worker searches the full transcript. A repeated message is possible, but no message is lost.
Each resume starts this recovery, also after an account move. One worker reads the transcripts in sequence.
A Codex restart uses the program change below.

If a later session also does not read the message, the first line stays the same.
The mailbox follows later session changes.
The Claude relay keeps the sender, text, Sent time and original Delivery ID or batch receipt.
Codex keeps the Sent time and group text but omits the Delivery ID from the message text.
The pending reader shows the original Sent line and the ID beside the queue time.

A temporary failure leaves the request for the normal retry without a charge against the attempt limit.
The worker prints a temporary error only when it starts or changes.
At the attempt limit, the worker sends the pending reader one notice for each error text.
Failures with different texts also count together until the first notice.
The notice names the recipient and the previous session. The worker continues to retry.
If the worker cannot read, validate or save the count, it requests a notice immediately.
Before each scan, the worker records that it started the attempt.
If the worker stops before it records the result, the next worker reports the uncertainty.
The release inbox stores the notice text and receipt separately from the scan request.
The worker processes notices before scans. Each notice has its own time limit within the worker lifetime.
The worker removes the notice only after it saves the message and the delivery request for the pending reader.
A refusal can still stop delivery after this transfer.
The worker checks its deadline during directory searches and between transcript records.
After a timeout, it saves the position with its mark and the peer records for each transcript.
It also saves the start of the first message record from the restart time or later, if there is one.
The next worker resumes the scan. A timeout does not count as a failure if the scan advanced and the worker saved its position.
When the request is older than `session_batch_minutes`, each timeout counts.
Thus a scan that does not finish still gives a notice. A compressed transcript requires decoding from the start.
An incomplete account search requires a retry even when another account has a transcript.
A missing folder does not make the search incomplete.
After all processes exit, a complete search without a transcript counts as a failed attempt.
A Codex rollout ends the search without a failure report.
At the limit, the worker reports a missing transcript, an invalid request or a removed mailbox.
A stop between the staff commit and the request can prevent recovery.
Missing receipt evidence can cause a second delivery.

A [program change](shutdown-and-restart.md#program-change) recovers the unread messages of a Codex source itself.
Codex holds accepted messages in the queue of its daemon until their turns start.
Before the stop, `switch_queue.read_source_queue` reads this queue and the switch journal saves the messages.
After the new session is published, `switch_queue.keep_for_member` keeps each message once for the staff ID.
After a way back, `switch_queue.without_received` first leaves out each message that the old session received.
If the queue read fails, the change continues and prints one anomaly line.
If the messages cannot be kept, they stay in the journal for a repeat of the command.
Text typed into a Codex pane without a daemon has no queue. The new session does not get it if its turn did not start.

One release worker serves the timers and kept messages on each machine. At a change of worker, two can run for a short time.
A timer saves a request and checks the worker lock before it starts Python.
If the worker already runs, the timer wakes it through a pipe.
At startup, the worker calls `deliver_kept` once for each staff mailbox with kept rows.
It includes each saved group without an active timer in the startup scan.
The worker groups startup tasks and inbox requests by recipient. Director groups use the saved staff ID when available.
Each recipient keeps its request order. Different recipients share a thread pool with the Python default worker limit.
The worker reads the wake pipe during delivery. A free thread can start a new recipient immediately.
Requests for a busy recipient stay on disk until its current delivery ends.
The worker also keeps one task per mailbox or batch that a scan finds without a request file.
These tasks run when the recipient becomes free.
Each conversation wait lasts up to `director_batch_retry_seconds`.
The worker replaces old timers with timers that check the worker lock.
If the timer that started the worker still has work, the worker sets a separate retry timer.
A busy producer without a timer gets a new timer after the first bounded wait.
The worker exits after two idle retry intervals if no notice is due later.
At `release_worker_max_seconds`, a worker with open deliveries starts its successor at once.
The successor takes the new requests. The first worker finishes its deliveries, then gives its retries to the successor.
If the successor does not start, the first worker continues and tries again after its deliveries.
Only one of the two workers runs the requests of a recipient at a time. The other worker waits, and the request stays on disk.
At its limit, the first worker also runs its saved scan tasks. The mailbox lock and the conversation locks still permit only one delivery.
The director release waits for the shared message lock before it takes the conversation locks.
A due director or producer release waits up to `release_state_wait_seconds` for the shared lock while it holds a conversation lock.
The deadline of the caller also limits this wait. A release for a stopped session does not wait there.
A sender that takes the conversation lock first releases the marked director groups. That release also does not wait there.
If the shared lock stays busy, the worker releases the conversation locks before it waits again for the shared lock.
The worker retries until the batch retry interval ends or the caller reaches its deadline, whichever comes first.
If the release finds the shared lock busy again, the worker pauses before the next lock check.
The first attempt reports the late messages of a director group. The repeated attempts do not report them again.
If the last attempt finds a busy lock, the worker reports the late messages of the director conversation one more time.
A release request for one conversation reports each conversation of that director. The scan gives each conversation its own report.
The worker keeps up to one second of the retry time for this report.
Each retry reads the current reservations. The timer handles any remaining work.
An urgent producer send checks the key and assigns the queue order without waiting under the conversation lock.
If shared state is busy, Send releases the conversation lock before it waits.
Send checks the group again if the shared lock becomes available within the remaining delivery timeout.
If the wait expires before acceptance, Send checks the saved key and marks the producer group ready.
Send returns `KEPT` after the save. The release worker handles delivery.
The worker uses `director_batch_retry_seconds` or an earlier group timer.
The release time in `KEPT` rounds the scheduled time up to the next whole minute.
The worker allows one more producer interval before a late notice.
Send never repeats a relay that can already have accepted the message.
Send copies each key record on first access to detect changes, including changes to nested fields.
A scan of all records copies only the records that it can change.
Send includes all changes in each full write of `keys.json`.
Send writes the full file when the base is smaller than `LARGE_KEY_FILE` or has all keys on one line.
For a base with one key on each line at or above `LARGE_KEY_FILE`, Send appends one line to `keys.changes` under the shared lock.
This rule also applies after a full read and when a delivery mark changes.
Each line contains all edits from one write. A null value removes a key.
Readers always apply the changes to the current base. The last edit for each key takes precedence.
All threads of a process share one copy of a base with one key on each line at or above `LARGE_KEY_FILE`. A reader uses this copy while the base stays the same.
The threads also share the parsed changes. A reader parses only the lines that a writer added since the last read.
If the base changes during a read, the reader tries again up to three reads in total.
If the base changes during all three reads, the reader takes the shared lock and reads one more time.
The files in `notice-recovery` use the same shared lock as the main files.
Readers ignore an incomplete final line. The next writer removes that part.
If a complete line is damaged, the reader tries again, because a writer can replace that line during the read.
A line that stays damaged stops no read and no write. The reader ignores it and applies all other lines.
The next writer moves the damaged line to `keys.damaged` and joins the other lines with the base.
The next send gives one notice to the holder of the message notices. It then renames the file and gives the new path in the notice.
A message with a key in the damaged line can arrive twice or not at all.
When the changes reach the limit, Send joins both files.
The join reads the current base again, because an earlier step under the same lock can replace it.
If that join fails after the append, Send reports a warning. The next write tries the join again.
Each full write replaces the base before Send removes the changes. A reader can safely apply the same edits again.
The same rules apply in `notice-recovery`.

Send uses the caller’s clock to check for old event keys.
The modification time of the empty file `keys.pruned` beside `keys.json` records the last check.
Send checks when this file is missing, its time is at least 24 hours old or its time is in the future.
Send converts large files with the old layout even when the check is not due.
If Send cannot read the time of `keys.pruned` for another reason, it skips the check and the conversion.
Only keys with the prefixes `worker-completion:`, `producer-batch:`, `detached-run:` and `switched-input:` can expire.
Send requires at least one time in `last`. Every time must have a time zone and exceed seven days in age.
Send permits `pending` only when it contains an empty object. It keeps even resolved entries in `pending`.
Send also permits `once_accepted` and `once_confirmed`. Each flag must be true if present.
Send keeps records with unreadable data, open work or other fields.
Send prepares the replacement outside the shared lock.
It replaces the file only if it can take the lock immediately and the original file has not changed.
Send retries on the next call if the lock is busy or the file changes during the check.
Send records a completed check even if no key expires or the data is unreadable.
It leaves `keys.json` intact unless it removes a key or converts the layout.
A strict reader reports a damaged `keys.json`. Readers still use the latest edit in `keys.changes`.

For an immediate release, Send saves the urgent producer message and releases the conversation lock.
It waits up to `delivery_timeout` for the shared lock before it takes the conversation lock again.
If the wait expires, the producer keeps the group for retry.
The producer release holds the conversation lock during the relay.
A slow relay can delay other sends to that producer until the relay returns.
Send checks staff records and relay transcripts outside the shared lock.
The relay inherits no lock descriptor.
A standalone release receives only the conversation lock on standard input.
Send explicitly unlocks shared state before it closes the file.
The group saves the sender’s staff ID so the notice follows the sender to a new session.
The notice names the receiver and includes the first words of the message.
The message ID prevents duplicate notices. The group stays available for delivery when the lock becomes free.
A crash after delivery acceptance can leave a reservation open.
If the process crashes before it records acceptance, a retry can send a false failure notice.
A director group waits while nate types in a showrunner's session.
A group for a paused director moves to the pause hold.
An offline director receives the group in the staff mailbox. A later clear keeps the same mailbox.
A retired director can receive the group while the original process still owns the conversation.
Retirement tries the director's supervisors in reporting order after a confirmed miss at the original conversation.
Retirement also sends unread groups from the retired director's staff mailbox to a supervisor.
A confirmed socket miss permits retirement to try the next supervisor.
A proved peer mismatch before the relay writes any bytes is a confirmed miss.
An unreadable peer identity keeps the group pending for the same recipient.
An uncertain send stays with its recorded recipient until a receipt confirms acceptance.
Retirement removes an unread mailbox entry after the supervisor accepts its group.
Retirement keeps its cleanup journal and the saved group while delivery is incomplete.
If the group has no verified recipient, the system archives it and sends one notice per saved sender staff ID.
If staff admission reuses a sender's ID, the notice can reach the replacement (List 2315).
If an older group lacks proof of a sender's staff ID, that notice stays pending.
A failed release keeps the saved messages and lets the lifecycle operation continue.

When a relay owner exits with a pending delivery, the next release scans the director's transcripts in all Claude accounts.
At the saved limit, the release scans the transcripts for every pending claim, including claims that have not started writing.
The release checks the claim before it reads the queue at the saved limit.
The scan reads plain and compressed files and checks user records and queued prompts from peers.
The scan reads each resolved file once and uses its suffix to select the decoder.
The scan of a plain file starts at the saved byte offset.
Without a usable offset, the scan starts near the start time of the relay attempt.
A binary search of the record times finds this place. A margin of five minutes allows for records that are out of order.
A record with a much older time can cause the search to miss an arrival. Send can then send a second copy.
The scan starts at the first byte if the attempt time or the record times are not available.
The scan of a compressed file also starts at the first byte. The deadline of the scan also limits the search.
The scan skips damaged transcript lines.
Before the saved limit, each scan uses the earlier of the caller's deadline and the claim's saved limit.
At the saved limit, the scan uses the delivery timeout, subject to the caller's deadline.
The scan keeps the first error from account discovery, project listing, file checks, or transcript reads.
It checks each project as the folder listing returns it.
The scan continues with readable paths within its deadline.
A decoder that cannot start counts as a scan error.
A missing path during lookup or open counts as a miss.
An error after a file or folder opens counts as a scan error.
If the scan finds no receipt, a read error or an expired deadline makes the result incomplete.
The release checks each scan result against the current claim under the message lock.
A matching receipt settles the group, even if the match finishes after the deadline.
A matching receipt remains valid if closing the transcript fails.
A complete miss ends a due group, even if the scan starts before the saved limit.
An incomplete scan can end a group only after one delivery timeout has passed since the saved limit.
A shorter caller deadline prevents an incomplete scan from ending the group.
While the group stays pending, the claim, saved limit, and queue stay in place.
The next release scans again.
Receipt queries leave pending director claims for the release to check.
Before the saved limit, a queue row or pause marker can confirm acceptance.
The release completes the group on the same thread with the existing immediate lock checks.
The release restores the caller's deadline before routing a message or reserving the next group.
After expiry, the release starts no further delivery of the group.
The release saves the director's expiry decision before it writes the archive.
The release saves the expired group with `relay_limit_reached` in one durable archive write.
The release identifies the senders before it writes the archive mark.
The archive permits at most one report attempt.
The report includes the message log, standard error, the timer's standard output, and one notice per sender staff ID.
The log append and each sender notice use a fresh deadline with the scan's timeout.
If the sender's pause lock is busy, the sender loses the notice. The release keeps the line in `log.jsonl`.
A process kill after the archive write can also prevent a notice.
The release keeps any line it already wrote to `log.jsonl` and skips a second attempt.
A failed directory sync can leave the mark visible before the report starts.
A later timer skips the report when it finds the mark.
The mailbox and receipt recovery skip a director group if its saved expiry decision or archive marks it as expired.
The archive protects the group if the claim or reservation is unreadable.
The mailbox also skips the row if the archive lookup, read, or validation fails.
When a reservation identifies the owner, the lookup uses only that owner's archive.
The reservation search continues after a read error.
If the search cannot identify the owner after a read error, receipt queries leave the claim and its saved limit in place.
When ownership is unknown, a producer-batch row waits while the batch directory, a reservation, or a director archive folder is unreadable.
This wait can also apply after settlement clears a producer reservation.
The drain continues with the other rows.
The release settles the group after queue cleanup succeeds.
A later timer retries cleanup or settlement when either step fails.
The timer skips the report for an existing archive.

**Known limits.** If direct delivery succeeds and its receipt write fails, a later release can send a second copy (List 2315).
The recipient still receives the message.
If the deadline passes after the final socket write starts, the group waits for the owner process to exit (List 2315).
After exit, a receipt can confirm one delivery.
The relay checks the director and conversation before it completes the socket frame.
If a clear changes the conversation before that check, the relay leaves the frame incomplete.
A retry checks the current conversation and sends the saved group after a confirmed miss.

A transient systemd user timer runs `send.py release-producer-batch`.
Producer batches use the staff ID. Director batches use the conversation ID and save the staff ID for delivery.
Send records each new reservation as a `release` in `message/batch-events.jsonl`.
The `key` field links the release to the first `relay`, `queue`, `resume`, `codex-queue` or `codex-pane` event.
The `time` field uses UTC with fractional seconds. An urgent replacement names the old key in `replaces`.
Exclude that old key from the count of missing arrivals.
Codex records daemon or pane acceptance, including acceptance that a later check confirms.
A queue read counts when the reader takes the body. A pause transfer waits for acceptance of the snapshot.
Send checks each queue marker or once marker in the accepted snapshot before it records a resume.
A relay event gives the confirmation time. Use its `entry_id` to find the exact arrival time in the transcript.
The first write on a new UTC date moves the previous journal to `message/batch-events/*.jsonl`.
Postmaster uses `error_retention_days` in `config/postmaster.conf` for archives and fallback files. The default is seven days.
Postmaster removes expired files on rotation, fallback, or a status check.
Use `review_hold.first_batch_relays(directory)` to count only the earliest relay confirmation for each key across these files.
Send holds the batch state lock during the release event write.
Journal writers share a lock and check that the open file is still the current journal.
Rotation needs an exclusive lock. Neither operation waits for the lock.
The journal and the message log use separate files. Both use the same row checks.
If rotation or the append fails, Send saves the event under `message/batch-events/*.json` and checks the archive for expired files.
Send reports the separate file or both write errors. The timing records do not control delivery.

After an unconfirmed Claude relay, Send checks the producer transcript from each saved offset for the corresponding batch receipt.
A match for any copy confirms the group.
Send skips malformed complete lines. It waits for a final line without a newline.
A complete scan with no receipt permits another copy until `delivery_copy_limit` in `config/send.conf` (default 3).
A failed or refused release keeps the group for another attempt. Send delivers new urgent messages separately.
Neither refusals nor incomplete scans count as stalls.
Send counts a stall only when it completes the check for every pending attempt and finds no receipt.
A new copy resets the stall count.
Send checks again after `director_batch_retry_seconds` (default 30). Other groups can proceed.
Send archives the group after the final complete miss or when the stall count reaches `delivery_copy_limit`.

The Codex daemon does not drop a second queue request with the same `clientUserMessageId`.
So a new copy of a group goes only after a complete read finds no copy.
After an uncertain Codex submission, the release reads the saved daemon queue and every turn page of the saved thread.
This check also runs before the release recovers an unfinished retry through Claude.
A copy in the queue or in a turn settles the group.
A failed read or a deadline during the read keeps the group pending for the next release.
A complete read with no copy lets the release send the group again at once with the same ID.
When no daemon listens on the saved socket, the release reads the thread transcript instead.
A submission whose owner process is still alive stays pending.
For immediate delivery, an urgent message joins a saved group only when the group can go at once.
Otherwise Send tries to deliver the urgent message alone.
If the shared lock wait expires before acceptance, Send saves the urgent message for the short retry interval.
Send checks the key for earlier delivery before it waits for the conversation lock.
For an ordinary keyed relay, Send reports failure at the attempt limit and blocks further sends for that key.
Send matches the exact relay body inside the Claude peer notice in the recipient transcript.
The transcript record must have a timestamp later than the start of the relay attempt.
For older receipts without a relay timestamp, Send uses the claim start time.
For a kept message, Send checks the original key to confirm an uncertain relay.
The staff receipt identifies the kept copy separately from the initial queue acceptance.
Send checks the transcript outside the message state lock and confirms only the same saved relay attempt.
The conversation lock for a staff recipient waits at most the delivery timeout.
If the wait expires, Send checks the key again before it queues a kept message.
The kept message names the recipient's staff ID and retains its key.
For ordinary messages, Send checks the key, recipient and text of a saved copy in a queue or batch.
For a detached result, Send matches the source ID and the director staff ID across queue files.
During a pause, Send checks only the latest saved text for that key and recipient in the current pause.
For a match, even without a repeat window, Send returns `SKIPPED: one copy waits` with exit 0 and the saved wait.
The first sender still owns an active send. A retry returns `PENDING` with exit 5.
For a regular key, Send skips changed text inside the repeat window and keeps the first queued text.
After the window expires or without a window, the latest text replaces the queued text.
A producer batch skips changed text for a saved key.
During a pause, Send skips changed text inside the repeat window and keeps both messages outside the window.
Send automatically retries each kept Claude message for the staff member or the original conversation, including messages with a once-only key.
Send retries a valid native address after a temporary lookup or socket error.
A known staff member keeps the timer while offline.
Send requires at least three absence checks over `session_batch_minutes` before it reports a missing recipient.
Each check requires complete staff data, both machine rosters and no live session.
The release worker reads both rosters once for all absence checks in a release cycle.
Each mailbox keeps its own deadline. If one mailbox stops waiting, the read continues for the others.
An incomplete read or an unreachable peer resets the observation window.
Send checks the original peer address after SSH recovers. The peer reports socket errors separately from absence.
An incomplete staff read cannot consume a notice attempt for a missing row.
When a complete read shows no staff row and an older message has no session ID, Send stops the timer.
Send queues one notice and keeps the body for the next start.
When SSH stays unavailable for the observation window, Send also stops retries for a removed staff row.
It reports the missing staff record without claiming that the session ended.
Send checks each message in a removed staff mailbox in turn.
Send queues each notice once and retries it up to `delivery_copy_limit` times.
A missing socket or EACCES also limits attempts to `delivery_copy_limit`.
After that limit, the recipient can read the original message from the queue. Send queues one notice about the socket.
When a staff row disappears, Send forwards the message to the saved director of a worker or unit.
Otherwise, Send notifies the sender once with the summary or first line.
Send keeps the body for a native session that resumes with the same ID after the observation window.
A staff member can also read the saved body after a change of session.
The retry timer transfers each parked peer message within the delivery timeout.
Normal remote sends do not wait for these transfers. The peer saves each message for its normal queue reader.
The sender removes the local copy only after the peer confirms storage.
The peer removes the counter after acceptance or the last permitted copy. It removes the lock after each attempt.
The peer retains up to `send_repeat_guard.max_keys` recent results to answer retries after a lost SSH reply.
Each scan tries all marked mailboxes. A saved deadline sets the next wake time.
Send retries a kept message when the conversation lock opens or the recipient ends a turn.
If Send misses the event, the timer normally retries after one minute.
For a kept batch, the first delay cannot exceed `director_batch_retry_seconds`.
Send checks the saved receipts before it submits another copy.
If Send cannot read a kept receipt, it retries in the same turn when it owns the claim or the previous owner released it.
The recipient can receive a duplicate. A readable confirmation prevents another submission.
For the first director copy, Send builds the Sent line from the queue timestamp.
The receipt uses the relay start time to search the transcript. Each retry has its own start time.
Send checks the deadline before each scan. The scan gets one third of the remaining operation time.
After the deadline, Send skips the scan and permits another copy. The copy limit still applies.
For ordinary messages, each delay doubles up to four minutes or the batch interval, whichever is shorter.
For detached results, Send limits the retry delay to one minute from the start of the attempt.
Send retries the source within 30 seconds or `director_batch_retry_seconds`, whichever is shorter.
A result wake leaves the ordinary delay unchanged until the ordinary deadline.
The same timer serves both deadlines.
Send checks the original delivery ID and body even if the relay stopped before it saved the receipt.
An idle Codex thread needs no new turn for the timer to submit the queued message.
Only submitted copies count toward `delivery_copy_limit` for each message and recipient.
Send forwards a stopped or closed worker's message to its director on the first retry.
At the limit, Send warns the director once or keeps the message as delivered-unconfirmed.
Send saves earlier relay receipts for a kept batch before it releases each claim.
At the copy limit, Send checks all copies of a kept batch until the last attempt reaches `receipt_scan_max_seconds`.
The first retry after the deadline checks all receipts once more.
A match records the relay entry and removes the batch. Send submits no more copies during these checks.
At the copy limit, Send keeps the director group for receipt checks only.
Each retry checks the saved receipts from newest to oldest. A match confirms acceptance and records the matching relay entry.
If no receipt matches within `receipt_scan_max_seconds`, Send records the group as possibly delivered.
A release without a retry timer records the uncertain result immediately.
A worker pass notice settles when Send returns `queued`.
The send then writes a mark beside the lock file and starts `send.py deliver-kept STAFF_ID`.
Each holder checks the mark after it releases the conversation lock.
If the mark exists, the holder starts `deliver-kept`.
Only one `deliver-kept` process can claim a staff mailbox at a time.
It tries the conversation lock without a wait.
If the lock is busy, the holder starts the next run.
A paused director receives the queue with the pause continuation.

The process clears the mark and claims the staff member’s rows across all queues.
It releases the conversation lock before it waits for the shared message lock.
It checks the original keys and saves one receipt for the group.
The claim in `message/kept-claims` lists each row ID and the group receipt.
For old rows, Send derives the ID from the file name, row contents and occurrence number.
The relay runs outside both locks.
Send normally rewrites each affected queue once when it removes the group.
Crash recovery can require two rewrites if new rows arrive after delivery but before cleanup.
The first rewrite removes the rows with delivery receipts.
The second removes the new rows after delivery.
A single message keeps its sender, key and urgency.
A group lists each sender and message in time order.
The repeat guard treats a group retry like a single queued message retry.
A refusal before relay submission costs no copies. The delivery limit still applies to submitted copies.
If any message is urgent, the group is urgent.

After delivery, the process settles the original keys and removes the rows.
After a failure, the rows stay in the queue for the next attempt or `send.py pending`.
The process sets the mark again for the next unlock.
Send sets `kept_notice_at` in each new kept row to the send time plus `session_batch_minutes`.
A new worker reads the earliest deadline for each recipient from the queue, even when the previous worker removed the release request.
The worker restores a deadline for older session rows that report no live session.
It sends one late notice to each author if delivery takes too long.
If a busy lock stops the first late notice, the author's mailbox keeps the notice for a retry.
After the worker confirms absence, it saves the reason and stops retries.
If the shown name has the form `send.py in <session>`, the saved sender IDs select the reader of these notices.
If the shown name is another name without an address, such as a program name, the holder of `MESSAGE_OWNER_NOTICES` gets the notice.
If the sender has no staff row, or no receipt confirms its notice, the holder of `MESSAGE_OWNER_NOTICES` gets the notice.
If Send refuses a late notice, the holder gets it. The worker saves the attempt after that.
If the first delivery had no receipt, the retry notice for a program goes to the agent that started the program.
The session can collect the saved messages when it returns.
The worker delivers other older rows without `kept_notice_at` without a late notice.
The worker checks the notice deadline even if the conversation lock stays busy.
At each saved deadline, the worker attempts one notice to the sender if the row is still late.
The same rule for late group messages prevents repeated attempts.
The command `send.py received NAME HH:MM` prints again a message that the calling Claude session read.
It reads the transcript of that session and changes nothing. For a group, it prints only the entry of that sender.
It also prints a message that cargo-courier delivered. The Sent time of that message has a date. The Sent time of send.py has no date.
Each day matches. The first line of each result gives the date and time when the session read it.
If the transcript has no usable time, the result has no such line.
The command `send.py pending` skips active deliveries and removes rows that have a delivery receipt.
It releases the conversation lock before it waits for shared state.
It releases both locks before it prints the messages.
After output succeeds, it removes only the selected rows and keeps new arrivals.
After a crash before delivery, the next attempt or `send.py pending` can deliver the rows.
A pause message has its own store, so its send fails with the reason.
A director group that goes to the staff mailbox is a kept message. The next unlock for that director sends it as one plain message.
An early timer schedules the current release time when necessary.
An early director callback returns after it schedules the later release.
If a director group timer cannot start, the new message uses normal delivery.
Typed input and session start update batches by staff ID. Director groups use separate keys.
Session start checks for saved groups, unreadable files and retirement journals.
If any need attention, it arms the shared scan timer.
It also arms the timer if `staff.needs_courier_scan` is true: always on the machine that writes the staff record, and on another machine for its own cargo-courier members.
For a director with a saved group, it also starts immediate delivery with `shutdown.py _release-director-groups STAFF-ID`.
A new retry request arms the scan even before the group file exists.
Both legacy commands arm the retry timer before they stop their own timer.
An unsuccessful handoff leaves the legacy timer active for another attempt.

The timer `director-group-retry-<platform>` runs `director_group_recovery.sh --retry`.
The timer name ends with a digest of its command, environment and intervals.
Each request reads the active timers of its platform. If its own timer is absent, it starts that timer first.
It then stops each scan timer with another name.
Two callers with different commands can stop the timer of each other. After its stops, each caller checks its own timer and starts it again if it is gone.
If the read fails, the request starts its timer and stops none.
After a code rollback, run `systemctl --user stop 'director-group-retry-linux*.timer'` on natedev.
For the Mac timer, run `systemctl --user stop 'director-group-retry-darwin*.timer'` on natedev.
After rollback, the old timers return only when a session starts with a saved group.
The timer stays active when no group waits.
The launcher checks batch files, retirement journals and staff mailboxes before it loads the delivery code.
It also checks for an owed notice about cargo-courier, a failed index build and an index older than the staff record. The scan does this work first, before the time limit of the groups starts (see `staff-accessors.md`).
A fault in one part does not stop the other part.
A missing folder counts as empty. The scan reports a folder that it cannot read.
The scan retries the owners in parallel and reports each error immediately.
The first scan starts after 30 seconds.
The timer uses `director_batch_retry_seconds` at registration for later scans (30 seconds by default).
Systemd cannot start another scan while the previous scan runs.
A slow owner can delay the next scan.
After one interval, the scan reports each unfinished owner and continues to wait.
Systemd starts service termination after two intervals. This limit includes the launcher.
The next scan uses the saved groups, reservations and receipts.
Separate batch timers still schedule the first release and retry a pending release.
Each owner checks saved conversations in sent order.
The release checks current staff ownership and the live process before it sends.
An earlier pending group delays a later group for the same owner.
The scan uses the retirement journal and staff receipt to recover groups for retired directors.
A busy lock, a pending receipt or an unreadable file keeps the timer active.
The first busy attempt prints one line to stderr. The delivery prints the wait time.
If only the shared message lock is busy, the scan tries that group again until its limit of one interval.
A busy lock in the group of a live director does not fail the service.
A busy lock in the mailbox of a retired director or in the notice for a group without an owner gives the exit code 1. Each other fault also gives 1.
The scan reports a missing staff receipt for a retirement journal on each attempt.
For a saved group without a director or a local retirement journal, the scan logs one line and sends one notice to MESSAGE_OWNER_NOTICES. The notice names the saved file.
An empty retired mailbox needs no journal.
If the timer fails to start, the caller reports the error and still starts direct delivery to a live director.
A normal send checks for a due group before it saves the new message.

Send tries immediate delivery to an active producer for messages with `--urgent` or the prefix `URGENT:`.
The delivery includes any saved group that can go at once.
A paused producer receives the messages with the pause continuation.
The pause lock protects the transfer.

A producer release files the saved messages in `~/.local/state/adhoc_review/.holds/<staff-id>.held.md` with mode `0600`.
The delivery notice names the file and the release section.
Each section lists the messages in sent order with the sender, sent time, and native ID.
The delivery includes the urgent text.
At the producer retry limit, Send saves all bodies, including urgent text, in `~/.local/state/adhoc_review/.batches/<staff-id>.uncertain.jsonl`.
Send logs `kept` and queues one notice per distinct sender before it removes the reservation.
Each notice includes the group ID, archive path and summaries of that sender’s messages.
Send uses the saved staff ID or, if absent, the saved Claude session or Codex thread address.
After an interruption during notification, Send resumes the notices without another producer delivery or archive entry.
Only a group without a known sender sends a notice to the holder of `MESSAGE_OWNER_NOTICES`.
Send stops the timer when no work remains.
A delivery retry uses the same release section and receipt.
A changed reservation gets a new section built from its saved entries.
A normal send with a key already in the batch reports `SKIPPED`.
The repeat window starts when the group reaches the producer.

The sender hook refuses native `SendMessage` calls to other sessions, including urgent calls.
It matches bare socket paths, `uds:` addresses, `session:` addresses, and live local registry names.
It ignores case and differences in spacing when it compares names.
For a unique name match, it gives a `session:` address.
For multiple matches, it lists the session IDs so the sender can choose one.
The hook allows names with no live local match, including remote session names and local helpers.
Use `send.py` for messages to other sessions. Add `--urgent` for an URGENT message.
The hook works only after its `PreToolUse` entry is in `settings.json`.

### Replies to relay sockets

The headless Claude relay uses the session name `relay/<sender>`.
Before Claude starts, the launcher saves the sender name in `message/relay_senders/<pid>`.
The companion `.identity` file records the native sender address, publication time, process start and Linux boot ID.
Claude keeps the launcher PID and owns `cc-socks/<pid>.sock`.
The sender removes the identity file when the relay exits and retains the name.

An exact current session ID, a live session ID on this machine or a registered socket selects one conversation.
Otherwise, `session:<id>` selects a member on either machine by staff ID.
A unique prefix of a staff ID or current session ID must have at least eight characters.
A staff name or `staff:<id>` selects a staff member.
For an ambiguous name, `send.py` exits with code 2. It sends and saves no message.
For each matching staff row, it shows the path and `--to staff:<id>`.
If the sender cannot read the staff file, it keeps the ordinary message for recovery.
The sender uses the same owner check as the unit report.
A reply goes first to the verified live relay.
If the relay socket is unavailable, the sender checks the current staff session for the saved name.
Only then can a verified native sender address supply a destination.
For a group, use the native address in the selected item.

An unreadable registry delays the reply. The sender retains a known conversation address.
The release timer retries each unresolved reply separately. Recovery checks the verified live relay first.
At the first check after 15 minutes, the worker archives the unresolved reply in `message/undelivered-replies`.
It sends the replier one notice with the reply text and instructions to send it again.
An interruption during timer setup uses the same notice and archive.
The release worker checks replies without a timer at startup.
A failed replacement check keeps the reply. Each definite delivery failure counts toward the copy limit.
At the limit, the worker archives the reply and sends the replier one notice with its text.
The legacy socket drain uses the same limit and counts attempts across runs.

The sender checks the owner before connecting.
The private proxy checks the peer PID, process start, registry conversation, and socket immediately before forwarding on the same connection.
A pre-tool hook permits one `SendMessage` call with the private address and expected message.
The proxy buffers the request until the relay closes its write side.
Before it writes any bytes, the proxy compares the decoded body with the exact encoding of the approved text.
The encoder matches the two tag escape passes in Claude Code 2.1.319.
The sender uses the tool ID from the completed proxy write to find the approved call and its result.
The sender requires a complete forward of the approved text and one explicit success result for that tool ID.
The `SENT` line reports how many SendMessage calls the relay made and that the proxy forwarded one.
A possible write without confirmed acceptance leaves delivery unconfirmed and retains the claim.
Claude's socket protocol has no expected conversation field.
The race window extends from the final registry check until the receiver accepts the request.
The sender closes its cleanup pipe on exit. The cleanup process removes the private directory.

A queue entry stores the native conversation or staff ID and the process generation when available.
The queue reader checks the current native owner before it prints the message.
An explicit staff queue request reads the queue for that staff ID.
The reader preserves the original bytes of entries with invalid, ambiguous, or conflicting recipient fields.
An ordinary staff send uses the staff queue whenever routing cannot prove a live owner.
An unreadable Claude registry or an unavailable messaging socket can send the message to this queue.
A failure to read the staff record still stops the lookup.
The restarted session reads the message from the staff queue after its registry record is current.
SSH forwards native session addresses as conversations and staff addresses as staff IDs.

Registered Claude delivery uses the checked relay. The Python postmaster records include the recipient PID and process start.
New postmaster receipts must match that recipient. Postmaster stays disabled for registered sends until its mod validates the generation.
Existing receipts without recipient evidence can settle earlier claims that also lack that evidence.
A staff retry checks legacy reservations under its current or original conversation.
The retry stays pending until a definite result resolves the legacy reservation.

`send.py drain-sockets` can recover a raw socket queue when its entry proves the recipient.
An entry with conflicting recipient fields stays in the file for inspection.
A proved reply expires after 24 hours and moves to `message/socket-queue-archive/`.
The drain moves the file intact when all of its replies qualify.
The drain retains entries that need inspection in the original file.
The drain records each attempt in `message/socket-recovery-attempts.jsonl` before delivery. It records the result in `message/log.jsonl` before removing the entry.
An interrupted or unconfirmed attempt moves to the archive. A confirmed failure keeps the entry for retry.
The drain prints and flushes each completed result before it removes the entry.

### The message guide

- The guide is 13 rule files in `~/rust/nate_style/message/`, plus a `README.md`. The README has no `test:` line, so the loader skips it. Each rule file has frontmatter with `date_created`, `date_modified`, `tags`, `mechanism: llm`, a yes/no `test` that a cold reader answers from the message alone, and a `source` that quotes the user's words with their date. The body has `## Title`, a paragraph, `### Bad` and `### Good`.
- The tags are `all`, `push`, `question` and `reply`.

| Tag | Rule stems |
| --- | --- |
| `all` | `reader-starts-cold`, `what-happened-why-what-you-do`, `short-plain-sentences`, `before-and-after`, `times-carry-zone` |
| `push` | `title-names-the-stake`, `first-150-stand-alone`, `push-body-under-500`, `push-only-what-the-user-must-do`, `every-choice-says-what-it-does`*, `say-where-to-act`* |
| `question` | `ask-once-then-count`†, `every-choice-says-what-it-does`*, `say-where-to-act`* |
| `reply` | `ask-once-then-count`†, `explain-means-explain` |

\* tagged both `push` and `question`; † tagged both `question` and `reply`.

- A tag filter always includes `all`. That gives 11 rules for `push,all`, 8 for `question,all` and 7 for `reply,all`.
- The loader is `zsh ~/.claude/scripts/ux_style/load-ux-style.sh --guide <dir> [--tags t1,t2] [--checklist]`, the same loader the UX guide uses. It prints each rule body, then a `=== UX_CHECKLIST ===` block with one `stem — title — test` line per rule. The header name only matters for display.
- `commands/message_style.md` runs the loader on the whole guide and confirms the rule count. `/alert_user`, `/message`, `/message_review` and the `<Notify>` section of `commands/showrunner/produce.md` load it before their first message to the user in a session.
- `/message_style` requires Simplified Technical English. The session hook loads the rule from `~/.claude/config/simplified-technical-english.md`.
- Push form:
  - The header starts with `Session: <name>` when a session is present. It includes `Action: <what the user does>` when there is an action. Every order rule in the guide applies to the body.
  - On the phone, one empty line separates the header from the body. The phone post, its log line and the length checks use the empty line. Kept and held messages keep one line break. A reader of a saved header drops the empty line.
  - The title is under 45 characters, names what is at stake and has no fixed prefix.
  - The first 150 characters make sense on their own.
  - The header plus body is under 500 characters.
  - The two approved decision templates can use up to 1024 characters.
- `ask-once-then-count` limits only the end-of-reply reminder, never an answer the user asked for.

### Push data flow

```
session ──send.py --to user --text-id ID──┐
script ──push_texts.user_send_argv → send.py --to user --text-id ID --value k=v──┤
nixos ──pushover.py --text-id ID --value k=v──┤
                                              ▼
pushover.py send(): parse → template admission → action checks (refuse = exit 2) → legacy hold lookup (free text and agent-written ids)
  → approved registered text, except agent-written ids: no review | review_off: no review | else review.review(draft)
  → agent-written nate.adhoc is checked like free text: apply rewrites; failed review means exit 6
  → print "pushover: reviewed JSON: {…}"
  → not sent (exit 6) | post via deliver() → post_message() adds Sent by / Template → pushover.jsonl
                                              ▼
send.py user(): map exit code → SENT / HELD / REPLACED / REFUSED / FAILED
  → on FAILED or failed-review HELD under a Claude session: write failed/<session_id>.json
                                              ▼
```

The fallback gate requires a reviewed blocked push whose delivery failed.
Its marker contains a registered template id and the full rendered text.
The text contains the title, action, body, and sender/template footer.
The gate permits only an exact match. A missing template id or failed gate check denies the fallback.

### The reviewer: `scripts/notify/review.py`

- `review(draft: Draft, revision: bool, *, runner=run_process, limit=math.inf) -> ReviewOutcome`. `limit` caps the seconds of the whole review, the check of a rewrite included; a review that runs out of time gives `Unreviewed("timeout")`.
- `Draft(source, priority, title, action: UserAction, body, answerable, session: NotificationSession = NO_SESSION_LINE)`.
- `ReviewOutcome = Approved | Rewritten | Questions | Unreviewed | Failed | Withheld`:
  - `Approved(draft)`
  - `Rewritten(version, failed_rules, …, failures)`
  - `Questions(best_version, questions, failed_rules, …)`
  - `Unreviewed(why)`
  - `Failed(best_version, failed_rules, …, failures, questions)`: `questions` are the reviewer's, when it asked instead of rewriting
  - `Withheld(best_version, why, …)`

  Each outcome also carries `ReviewMetadata(seconds, account, model, binary)`. Each failure is a `RuleFailure(rule, quote)`.
- Each review runs `claude -p` once, through `_review()`:
  - **Binary:** `reviewer_binary()` runs `agent_program.resolve_program("claude")` over PATH, then `~/.local/bin/claude`, `/etc/profiles/per-user/$USER/bin/claude` and `/run/current-system/sw/bin/claude`. It never returns a launcher from `scripts/accounts/bin`. If none is found, the result is `Unreviewed("no claude binary: <paths tried>")`. The `review.jsonl` line records the resolved path or the paths tried.
  - **Account:** `reviewer_environment()` removes the caller's `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` and `CLAUDE_CONFIG_DIR`, then applies `accounts.prepared_account(accounts.role_account("unit").label)`.
  - **Model.** The reviewer has 2 seconds to resolve the Claude profile at `message_review.reviewer` in `[roles]`. An empty effort uses the Claude client default. If the Claude profile is absent, the reviewer uses Opus at medium effort.
  - **System prompt:** the guide filtered by tag, followed by an instruction. Pushes use `push,all` and `reviewer_prompt.md`. Replies use `reply,all` and an inline prompt. Questions use `question,all` and an inline prompt.
  - **Zone:** the draft prompt of each review (push, reply and question) starts with `zone_line()`: `User zone: AST (America/Curacao). Today: 2026-10-25.`, from `scripts/lib/user_zone.py`. Each system prompt says times are in that zone. The reviewer never assumes a zone (2026-10-25: a reviewer refused AST times as not EDT).
  - **Flags:** `--json-schema SCHEMA --output-format json --tools "" --no-session-persistence --setting-sources ""`.
  - **Time:** the whole call shares one budget of `review_timeout_seconds()`.
- The schema returns `verdict` (`send|rewrite|ask|withhold`), `title`, `action` (string or null), `body`, `questions` (at most 3) and `failed_rules` (a list of `{rule, quote}`).
- `validate()` turns the JSON into an outcome:
  - It removes an `Action: ` prefix from `action`. In push mode it removes a `Session:` line from the body when that line matches the draft's session (a different session makes the result `Unreviewed`). It also removes a first body line that repeats the action line.
  - The action form must not change. A `send` verdict must return the draft unchanged. The title must be ≤ 250 characters and the posted message ≤ 1024. `questions` are allowed only with `ask`. Any violation makes the result `Unreviewed`.
  - Code counts the length rules, `push-title-under-45` and `push-body-under-500`, against both the original and the proposed text. Any length failure the model reports is dropped and replaced by the code count. A failure whose quote is not in the original text is dropped. Each rule counts at most once.
  - Code also decides `push-one-action` (no rule file), against both the original and the proposed text: `code_failures()` adds it when `user_action.action_conflicts(action, body)` gives a reason, with the reasons as its quote. The draft prompt lists the reasons on a `Code-found second actions:` line, and `reviewer_prompt.md` tells the reviewer to remove them from the body.
  - `send` with supported failures becomes `Failed` for a push. For a reply it becomes `Unreviewed`.
  - A proposed version that fails a length rule becomes `Failed`.
  - `withhold` needs a supported failure and is allowed only in push mode.
  - `ask` becomes `Questions`. In a reply revision it becomes `Rewritten`.
- `review()` runs a second check on any rewrite. It runs `_review()`, and if that returns `Questions`, the result is `Failed`. If it returns `Rewritten`, it reviews the rewrite again with `revision=True`:
  - `Approved` keeps the `Rewritten`.
  - `Unreviewed` or `Withheld` passes through.
  - Anything else becomes `Failed(best_version)`.

  Times are summed across both passes, so wait budgets allow for two reviews.
- Any exception, of any type, becomes `Unreviewed(why)`.
- Log: every review appends a `ReviewRecord` line to `review.jsonl`. The `verdict` is `send`, `rewrite`, `ask`, `failed`, `withhold`, `unreviewed: <why>` or `review: off`. A line can also carry `failures`, `binary`, `text_id`, `detail`, `replay`, `dry`, `sample`, `kind` (`reply` or `question`), `transcript`, `reply_time` and `previous_reply`.
- Subcommands:

| Command | Does |
| --- | --- |
| `check --title T (--action A \| --no-action) --text B [--priority N]` | Dry full review (including the second check). Prints the outcome and logs `dry`. Exits 0. A `Session:` line at the start of `--text` is kept. |
| `replay [--limit N]` | Reviews sent pushes again from `pushover.jsonl`, newest first. Logs `replay`. Posts nothing. |
| `texts [--id X]… [--approve [--user-spec SOURCE]]` | Reviews each selected example. Uses any current user approval when `--approve` has no `--user-spec`. Exits 1 if any review fails. |
| `texts --ask --id X` | Prints each example and saves an approval request for the current herdr pane and Claude session. |
| `sample <transcripts…> [--limit 20] [--since ISO]` | Reviews recent replies without sending them. Skips replies whose trimmed text is exactly `-` before selecting the sample or saving reply context. |
| `release --identity I -- SOURCE` | Prints one `ReleaseOutcome` word. |
| `due` | Posts expired holds (legacy, see below). |
| `switch on\|off\|status` | Creates or removes `review_off`. This is the only way to turn the review off. `/message_review` wraps it. |

### `scripts/notify/pushover.py`

- Usage: `pushover.py --text-id ID --value k=v… [--priority 0|1|2] [--source NAME] [--key KEY] [--answerable] [--through-silence]`. The template supplies the title, action, and message.
- Footer (user ask, 2026-10-27: an emergency push from the hana session did not say who sent it). `post_message()` is the one place a push goes out, also a push kept during silence (`post_kept()`) and a held push sent at hold expiry. It adds one last line after the review and the length checks, so a reviewed text and its approval do not change:

  ```
  <message>

  Sent by: hana · Template: session.needs_go
  ```

  - `Sent by` shows the source on one line. `notify.pushover.max_source_chars` limits the sender name and the parent command to 80 characters. The parent command is the source when the command has no `--source` option. A source of the form `send.py in <session>` shows the session name.
  - `Template` is the `--text-id`, or `none (free text)` for a push with no text id.
  - The footer always fits in 1024 characters: a long message is cut at the end first, never the footer.
  - An empty sender is refused: nothing is posted, the log outcome is `refused before sending: no sender`, and the exit is 2.
  - `pushover.jsonl` logs the posted message, footer included. A kept push logs its message without the footer when kept, and with it when posted.
  - Only `pushover.py` holds `api.pushover.net` under `scripts/` (`test_push_texts_sources.py`), so no path posts round the footer.
- An emergency push (priority 2) repeats every 300 s for 3 h until the user taps Acknowledge. Deleting it on the phone does not stop it. With `--key`, the post carries `tags=push_tag(KEY)` (`key-` and the first 16 hex digits of the key's SHA-256: the same key gives the same tag). Below priority 2, or with no key, there is no tag. Priority 2 is never kept during silence, and `post_kept()` passes the kept key, so a tag is never lost.
- `pushover.py cancel [--source NAME] KEY` posts `token` to `receipts/cancel_by_tag/<tag>.json`, which stops every emergency push with the key's tag. It logs to `pushover.jsonl` with title `cancel emergency push` and outcome `cancel: cancelled N`, `cancel: nothing to cancel`, `cancel: refused: …`, `cancel: unreachable: …` or `cancel: keys missing`. It prints `pushover: cancelled N` or `pushover: nothing to cancel` and exits 0; it exits 1 when Pushover refused it or could not be reached, and 2 on usage or keys missing. No receipt is stored. (2026-10-23: a stall-watch prompt push kept repeating after the user answered the prompt.)
- Silence keeps a push below priority 2 in `silence-kept.jsonl` unless it uses `--through-silence`. Silence end posts the kept pushes. `deliver(…, key=, text_id=)` puts `--key` and `--text-id` in the `KeptPush`, so a released push gets the same footer. A kept push with the same non-empty key from the same source replaces the older kept one (`silence.keep_here()`), so silence end sends only the newest. On the Mac `deliver()` and `cancel()` run on natedev over ssh (`pushover.py deliver` with the push JSON, `pushover.py cancel`); the Mac has no Pushover keys. When natedev cannot be reached, the Mac logs the cause and returns 1. A held push sent after its hold expires has no key (`""`), and an old kept line with no key reads as `""`. An old kept line with no text id reads as `""` and is sent as free text. `silence.py drop --source S --key K` (`silence.drop()`) removes the kept pushes with that source and non-empty key and prints how many; on the Mac it asks natedev over ssh, and gives 0 when natedev cannot answer. `send.py retire --to user` runs it, so each kept push goes out once, and the alert of a closed rca.py case is gone before silence ends. When auto silence ends (`auto_silence.come_back()`), `silence.auto_off` goes first and the kept pushes follow: title `{sender}: you are back`, body `{held}`, one of `No pushes were held while you were away.`, `The push held while you were away comes next.` or `The N pushes held while you were away come next.`
- `/nate adhoc [delay] through silence <instructions>` adds `--through-silence` to `send.py` and `pushover.py`. The push keeps its normal priority and review. A normal push does not repeat or need acknowledgement. `KeptPush.silence_policy` carries `SilencePolicy.SEND_THROUGH_SILENCE` in the Mac JSON sent to natedev. A record without this field uses `SilencePolicy.KEEP_DURING_SILENCE`. Every adhoc description starts with the user's request: "You asked ...". The reviewer never withholds such a note. Without `through silence`, silence keeps the requested note until silence ends.
- With `--text-id`, the push is rendered from the catalog. The template sets the sender, the action and the Session line. The priority comes from the template's `need` (`note`→0, `decision`→0, `blocked`→2), unless `--priority 2` is given.
- Refused before sending (exit 2, logged as `refused before sending: <reason>`):
  - no action stated
  - both `--action` and `--no-action`
  - an empty or placeholder action (`none`, `n/a`, `nothing`, `no action`, `-`)
  - `--no-action` at priority > 0
  - an action longer than the space left in 1024 characters

  This logic lives in `user_action.py`: `parse_user_action`, `refused_at`, `FIX` and `REFUSED_BEFORE_SENDING`.
- `action_conflicts(action, body)` gives a reason for each second action in the body (the text after the `Session:` and `Action:` lines) of a push with an action. A second action is a thing to type that the Action line does not hold: `type` or `type:` and its text, or a `! <command>` shell escape (`typed_texts()`). It is also a pane or session name that is not the one the Action line names: `in the X pane`, `X session`, `session named X` (`named_places()`). `a type of`, `type the go`, `the pane` and `a Claude session` name nothing. When the Action line names no pane or session, only the first check applies. Every catalog example gives no reason (`test_user_action.py`).
- `user_action.py` also holds `SessionLine`, `NoSessionLine`, `NotificationSession`, `NO_SESSION_LINE`, `split_session`, `session_prefix` and `first_line(action, session)`. Every reader of the header keeps `Session: …` above `Action: …`.
- `push_texts.render_entry()` preserves each staff name in template values. `parse()` changes no text.
- Review order: the hold lookup runs first for free text and agent-written ids (`nate.adhoc`). Other registered ids skip it and, with a current approval (`push_texts.approval_date()`: every example's `sha256` in `push_texts_reviewed.json` matches `fingerprint()`), skip live review: outcome `Unreviewed`, detail `registered text, approved <date of the newest approval>`. Agent-written ids are checked like free text even with a current approval. Otherwise `review.review()` runs, unless `review_off` exists, in which case the push goes out as written with detail `review: off`. A `Questions` outcome is treated as `Failed`.
- `pushover: reviewed JSON: {title, action, body[, session, text_id, failed_rules, findings, held, sent_despite_failed_review, held_source, held_identity]}` is printed before any post. `send.py` reads it.
- Failed or Withheld:
  - When the priority is 2 or the push has a registered id that is not agent-written (one with no current approval), it is still sent. Such a registered id sends its rendered text and requests a template fix. The log detail is `sent despite failed review: <rules>`.
  - Otherwise, including `nate.adhoc`, nothing is posted. The command prints `pushover: not sent: <why>` and exits 6. Agent-written ids request no template fix, including at priority 2.
- `Rewritten` sends the rewrite and prints `pushover: sent as rewritten:`, followed by the title, the header line(s) and the body. This includes agent-written ids (`nate.adhoc`, `alert.blocked`, `alert.decision`). Other registered ids always send their rendered text; review is only a logged check, with detail `registered text sent as rendered, rewrite not applied`. Agent-written ids keep their `Template:` footer, reviewed JSON `text_id` and review.jsonl `text_id`.
- `deliver(draft, keys_file, post, *, detail, header)` posts a draft that has already been reviewed. `trimmed_body()` is the only body trim. Keys are read from `~/.config/pushover/env` and are never printed. `post: Post` is injectable, so tests never reach Pushover.

| pushover exit | Meaning |
| --- | --- |
| 0 | Sent (as written, rewritten, or despite a failed review) |
| 1 | Pushover refused the push or could not be reached |
| 2 | Refused before sending, usage error, or keys missing |
| 4 | Another sender's claim on this source's hold is live |
| 5 | Replaced: the claim was cancelled before posting, so nothing was sent |
| 6 | Not sent: failed review or withheld |

### `scripts/message/send.py` outcomes for `--to user`

| Output | Exit | From |
| --- | --- | --- |
| `SENT: to the user` | 0 | pushover 0 |
| `SENT: to the user, rewritten:` + the sent title, header and body lines, not truncated | 0 | pushover 0 with the rewritten block |
| `SENT: to the user, sent despite failed review: [rules]` | 0 | pushover 0 with `sent_despite_failed_review` |
| `HELD: not sent, failed review: <why> This push was not sent because it failed review. Revise it and resend it with send.py; no fallback is allowed.` | 4 | pushover 6 |
| `HELD: <pushover message>` | 4 | pushover 4 (no marker) |
| `HELD: not sent: an auto-mode refusal sends no push. Record it with <call>. If the refused step stops work, ask for a Go.` followed by the ask and send commands | 4 | `send()`, before the claim and pushover (no marker) |
| `HELD: not sent: this push reports paid credit use. Send it with the quota.paid_credits template: <call>` | 4 | `send()`, before the claim and pushover (no marker) |
| `HELD: not sent: this push asks for a Go.` followed by the ask and send commands | 4 | Before the claim and pushover |
| `REFUSED: <reason>. Open the ask first with <command>` | 2 | `pushover.py` finds no Go box on the List item |
| `REFUSED: ... Cannot read List record <path>: <error>` | 2 | `pushover.py` cannot read the List item |
| `REPLACED: a newer version replaced this push; nothing was sent` | 0 | pushover 5 (no marker) |
| `REFUSED: <why>` | 2 | pushover 2 with `refused before sending:` (no marker) |
| `FAILED: the user was not reached: <why>` | 3 | A channel error, missing keys, or a timeout; report the failure. |
| `not sent: probe sessions never push to the phone` | 0 | A session started with `accounts.py exec --probe` |

A failed phone send permits no other phone path.
Legacy failure records remain readable by the existing tools.

- An auto-mode refusal sends no push (List 659). `--text-id auto_mode.refused` records it:
  `send()` opens its RCA case and prints `SKIPPED: no push: …` with the showrunner step (exit 0).
  A session that continues its work sends the user nothing.
  When the refused step stops work, the session sends the block to its showrunner with `send.py --urgent`, and the showrunner unblocks it.
  A refusal sends no push and no `session.needs_go` (List 5663). `REFUSAL_STOPS_WORK` gives this step in the skip and hold details.
  A free-text refusal push is held before the claim.
  The check matches `auto mode` or `auto-mode`, plus `refused`, `denied` or `stopped`, in its title or text.
  A record after a hold is not skipped by `--repeat-minutes`.
- For a paid credit decision, use `--text-id quota.paid_credits` or `--text-id quota.paid_credits_queued`.
  `wrong_template()` holds a free-text or `nate.adhoc` push whose title, text, or action reports paid credit use.
- The ordinary decision accepts `account`, `machine`, `credits`, `refill`, `next_reset`, and `credit_accounts`.
  The queued decision omits `next_reset`. Older callers can omit `credit_accounts` to use the live config.
  `paid_credits_values()` uses the session name as the sender. Without a session record, it uses `--value sender`, then `--from`.
  It refuses the call if it has no sender.
- `--text-id auto_mode.refused` takes `session`, `machine` and one `command` for each refused command, and optional `waits` and `rule`.
  `parse()` accepts repeated `command` values in the order given.
  Give at least one command and make each command nonempty.
  Describe only the work that waits in `waits`.
  `parse()` rejects `waits` values that tell the user what to type or that name a pane or session.
  It also rejects `--value sender`, `--from`, `--machine`, `--need`, `--clears-when` and a send without a session record.
  `auto_mode_values()` uses the sending session's name as the sender.
  It counts the commands, selects the singular or plural noun and removes final periods from `waits`.
  `Options.commands` keeps each original command for the RCA case.
  `send.py --help` lists the templates in `SESSION_TEMPLATES`.
- After `parse()` renders a registered text, it refuses the run when `action_conflicts()` gives a reason: `<id> gives a second action: <reasons>`. A template value cannot add a second action. Registered texts other than agent-written ids are sent as rendered and skip live review when approved (2026-10-23: a `waits` value told the user to type `! kill …` in a second session).
- For a Go request, the item's producer first runs
  `the_list.py ask LN --kind go --target "<staff id>" --what "<change>" --why "<reason>"`.
  Then the session sends `send.py --to user --text-id session.needs_go
  --value "session=<session>" --value "item=N"`.
  Use the number in place of `N`.
  If the item has several Go boxes, add `--value "ask=<ask id>"`.
  `needs_go_values()` takes the sender from the session's record for the footer.
  `pushover.py` forwards Mac requests to natedev before it reads the List or renders the push.
  On natedev, it finds the box with `the_list.answerable_asks` and uses the box's What text on one line.
  It saves the selected ask ID in the kept push detail.
  Silence release drops the push if that Go box has closed and logs one line.
  Silence release also drops older Go pushes without an ask ID.
  A List read failure shows the record path and leaves a kept push available for retry.
  `wrong_template()` holds free-text Go requests and gives both commands.
- `user()` passes the message's `--key` to `pushover.py`, in the free-text and the `--text-id` forms, so a kept push with the same key from the same sender replaces the older kept one, and a `--need blocked` push carries the key's tag. `remote()` forwards `--key` to the far `send.py`. `push_texts.user_send_argv(…, key=)` adds `--key`.
- `send.py retire --to user --from SENDER --key KEY` stops the emergency push sent with KEY, once its reason has ended. It prints `retired N queued messages`, then `dropped N kept pushes` (`silence.drop()`: the pushes kept during silence with KEY from SENDER). Then it runs `pushover.py cancel --source SENDER KEY` (`cancel_user_push()`, through `run()` like `user()`, 30 s limit) and prints one line: `cancelled: the emergency push for KEY stopped` (exit 0), `nothing to cancel: no emergency push for KEY is repeating` (exit 0), or `FAILED: the emergency push for KEY may still repeat: <why>` (exit 3). The cancel is by tag with the app token, so it reaches a push sent from either machine that uses the same token. `escalate.py close KEY` calls it for a sent `--need blocked` hold; its pushes carry `--key escalate-KEY`.
- One event sends one emergency push (2026-10-27: two `--key github-cold` sends 23 s apart reached the phone twice). A `--need blocked` send with no `--key` gets `user-emergency:<sender>:<first 12 hex of the title's sha256>` (`user_emergency_key()`). With no `--repeat-minutes`, its window is `pushover.EXPIRE_S` (`emergency_lifetime()`), and `claim(…, live=True)` skips a repeat: `SKIPPED: an emergency push with key K went to the user at T and is still live until E; to send a new one, retire it first: send.py retire --to user --from S --key K`, exit 0. A push that is not `sent` releases its claim (`forget_sent()`), and `retire --to user` forgets the key's last send to the user. An emergency claim saves the owner pid and process start. Only a gone or replaced owner releases an unfinished claim, and a live owner or an unknown result keeps it, so only delivery starts the live window. `remote()` forwards `--repeat-minutes 0`, so only the sending host holds the window. An explicit `--repeat-minutes` wins; note and decision have no window without it.
- An emergency push stops by itself when its cause is fixed (2026-10-27: a `github-cold` push repeated after the user ran `github-warmup` three times). A `--need blocked` (or `--priority 2`) send to the user with neither `--clears-when CMD` nor `--self-clearing` is refused before the claim: `REFUSED: ` and `NO_CLEAR_STEP`, exit 2, nothing pushed, no key claimed. `--self-clearing` (hidden from `--help`) is for a script that retires its own push: `stall_watch.py` (`user_send_argv(…, self_clearing=True)`; `end_prompt()` retires) and `escalate.py deliver()` for a blocked hold (`close` retires). `remote()` forwards `--self-clearing` for every blocked push, and this host keeps the record. A push with `--clears-when` is recorded in `STATE/emergencies.json` under the lock (`record_emergency()`, one record per sender and key). An emergency writes the record at acceptance (`accept_sent`). A `github.keys_cold:` key, or a push that is not an emergency, writes it at the claim, so a warm check also clears an interrupted cold-key claim. The record fields are `key`, `sender`, `check`, `machine` (the host that posted it: this one, or the `--machine` host), `sent` and `expires` (sent + `pushover.EXPIRE_S`). `send.py clear-check` (`clear_check()`) prints nothing when the file is absent. It takes `.clear-check.lock` without waiting (a second run prints `clear-check: another run is in progress`), reads the records, and releases the lock while checks run. Each check runs as `/bin/sh -c CMD` in the home, stdin from `/dev/null`, with `CHECK_TIMEOUT_S` (20 s); past it the process group is killed. One line per record: `retired: KEY from SENDER: its check passed; <cancel line>` (record removed; `retire_user()`, the `retire --to user` path, or `ssh HOST send.py retire …` when `machine` is another host, after `forget_sent()` here), `kept: KEY from SENDER: its check exits N`, `kept: …: its check ran past 20 s and was stopped`, `dropped: KEY from SENDER: its push expired at T` (check not run), or `FAILED: KEY from SENDER: its check passed, but …` (record kept, exit 3). A file with no records is removed. `notifier.sh tick` runs it on both machines after its unlock while the file is non-empty, and logs only a failure to `notifier.log`; a tick with `NOTIFIER_STATE_DIR` set reads only `NOTIFIER_EMERGENCIES`. `github-warmup` runs it once the keys are warm (in /etc/nixos).
- The wait for a user send is raised to at least `review.user_send_seconds()`.
- `--answerable` is an internal flag, valid only with `--to user`. `send.py` sets it automatically when there is no `--from` and the default sender resolved a session name, and `remote()` forwards it. It is recorded in the `Draft` but no longer changes the outcome.
- Remote (`--machine HOST`): `remote()` runs `CLAUDE_PID= send.py --here …` over `ssh -o BatchMode=yes`, so the far side never writes a marker:
  - On failure, the far side prints `send.py: failed push JSON: {…, reviewed, need, held}` to stderr. The calling side reads that record first, so `reviewed` and `need` survive even when ssh drops stdout. It then writes the marker with `held_machine=<host>`.
  - The header is the first line starting with `SENT|HELD|SKIPPED|QUEUED|FAILED|REFUSED|REPLACED: `. Every later line is kept, and the detail is prefixed `on <host>: `.
- Template-fix requests:
  - `send.py template-fix <json>` starts the delivery child before it saves `template-fixes/<user-zone date>-<sha256(text_id)>` under a per-ID lock.
  - The stamp limits each text ID to one notice per day.
  - The detached `template-fix-deliver` sends `Fix push template <id>` to the `template-fix-notices` duty holder. The sender is `push template review`.
  - Errors go to `template-fix-errors.jsonl`. There is no retry.

`escalate.py close` keeps a sent blocked hold until `send.py retire` succeeds; a failed cancellation still reports its error, and the next close retries it. A review refusal saves `review_held` with a pending `review_reason`. `due` retries forwarding that result until the relay succeeds, then clears the reason; it never resubmits the refused user push.

Silence release discards saved `message.repeat_flood` pushes and records each discard in the push log. Other saved pushes keep their existing delivery rules.

Silence extension stops the old end timer before replacing its saved timer; a failed stop leaves that record for a retry. Each end timer runs `off --timer <unit>`, which checks the saved timer under the silence lock: when a saved silence names another timer it does nothing and exits 0. A stray timer from an interrupted extension cannot end the replacement silence or post its kept pushes. With no saved silence, timer `off` releases leftover pushes, so rerunning the same command retries failed or interrupted delivery. Plain `off` still ends any silence. `silence.claim()` ends silence but leaves the kept-push file intact. `release()` serializes posts under the silence lock and removes each push only after it posts successfully. Failed and interrupted posts stay saved for a repeated `off`; callers skip pushes another release already delivered.

### Legacy holds and claims

Sends no longer create holds: in production code, nothing calls `review.hold()`. The hold machinery stays so that any existing hold is delivered exactly once.

- **Hold file:** `held/<sha256(source)[:16]>.json` (`HeldRecord`). Lookups return `HoldLookup = NoHold | LiveHold(Held) | UnreadableHold`. An unreadable or inconsistent file is moved to `held/bad/<name>.<ns>` and logged.
- **Claim:** a stamped rename to `<id>.sending`, made under `review.lock`. The lock is an in-process `RLock` plus `flock` and can take a deadline. A claim older than `claim_stale_seconds()` is dead and can be taken over.
- **Posting:** `post_claim(held, send) -> ClaimSent | ClaimCancelled | ClaimFailed(code)`. Under the lock, it checks again that the claim still exists, matches `hold_identity` (the sha256 of the sorted hold record) and has no `<id>.cancel` naming that identity. Only then does it post. It writes `held/delivered/<identity>` before releasing the lock. A failed post restores the `.json`.
- **Release:** `release_if_matches(source, identity, *, timeout, clock, sleep) -> ReleaseOutcome`:
  - `delivered`: a delivered record exists.
  - `released`: a matching `.json`, or a stale matching claim, was deleted and a cancel mark was written.
  - `posting`: a matching claim younger than the stale limit exists.
  - `none`: no hold, or a hold with a different identity, which is left alone.
- `retire_claim()` cancels a claimed revision that was rejected and writes `<id>.held`.
- `due()` prunes delivered records older than 3600 s. It then posts holds older than `HOLD_SECONDS` (300 s), and stale claims, one at a time through `post_claim`, logging `expired send failed: …` on failure. Only `hold()` scheduled it, as notifier job `notify-review`, every minute.

### Registered phone admission

Every new phone push requires `--text-id` before review, credentials, claims, or posting.
Use `decision.choices`, `alert.blocked`, or `nate.adhoc` when no specific template fits.

For `decision.choices`, file the question with `/unit:question` or `/showrunner:question`, then pass its record path with `--question`.
Filing a question alone never sends a push.
Decisions use structured choices. Agent-written values receive live review.
Both send.py and pushover.py enforce admission.
A legacy free-text push already kept during silence still releases.
Escalate keeps legacy free-text holds unchanged and requests a template revision from their owner.
New escalate holds retain their registered template and values.


### Script push texts

- `scripts/notify/push_texts.py`:
  - `PushText(id, sender, need, title, action: ActionTemplate | NoActionNeeded, body, examples: tuple[PushExample, ...], purpose, session: SessionTemplate | NoSessionLine, header: bool = True, agent_written: bool = False, one_line: bool = False)` and `PushExample(name, values)`.
    The `purpose` field says when the script sends the push. It has one line of at most 72 characters.
    The fingerprint excludes `purpose`. An edit to `purpose` keeps the approval.
    With `header=False`, the phone shows only the title and the body.
    `catalog()` refuses `header=False` on an entry with an action or a session.
    `nate.adhoc` uses `header=False`. The fingerprint includes `header` only when it is False.
    `nate.adhoc`, `alert.blocked`, `alert.decision`, and `decision.choices` have `agent_written=True`.
    The fingerprint excludes `agent_written`. `agent_written(text_id: str) -> bool` returns False for unknown IDs.
  - With `one_line=True` (item 172, 2026-11-22), the phone shows the app name as its title. The message shows the rendered title and the `Sent by:` footer. `catalog()` refuses `one_line` on an entry with an action, a session or a body. `RenderedPush.posted_title` is empty, and `posted_body` holds the rendered title. `pushover.parse` and `review.py texts` build the draft from these fields. `pushover.fields` leaves out an empty `title`. `shown()` and `texts --ask` print `Title: none (the phone shows the app name)`. `fingerprint` includes `one_line` only when it is True. `quota.codex_next_move` and `quota.codex_workers_stay` set it.
  - `render(id, **values)` and `render_entry(entry, values) -> RenderedPush`. An unknown id, a missing value or an extra value raises `ValueError`.
  - `user_send_argv(rendered, *, sender, machine, priority, timeout)` builds the `send.py --to user --from … --need … --text-id … --value …` argv. User-send wrappers take a rendered push, never a string.
  - `fingerprint(entry)` is the sha256 over the templates and every example's values and filled text.
  - An example stores no agent name (List 3021). Each value that names an agent (session, unit, producer, owner, agent, holder, an agent sender, a tab name) holds the marker `push_texts.SAMPLE_AGENT`. The fingerprint covers the marker, so a new duty holder or a rename ends no approval.
    `push_samples.example_values(example)` puts in the current name of the `sample-alert-message-agent` duty holder. `review.py texts --ask` and `show` use it.
    `push_samples.review_values(example)` puts in the made-up name `MADE_UP_NAME`. `review.py texts` uses it, so the saved quotes name no session (List 6139).
    With no holder, `show` and `texts --ask` exit 2 with: "No showrunner holds sample-alert-message-agent, so the examples have no agent name. Run: agents duty move sample-alert-message-agent --to <showrunner>".
  - `listing(entries)` gives one line per entry, sorted by id: the id in one column, then its purpose. `shown(entry)` gives the entry's purpose, its template with the `{placeholders}` (Title, Session, Action, body, as the phone lays them out) and its first example filled through `render_entry`. `review.py list` and `review.py show <id>` print them with no network and no reviewer; an unknown id prints `No template named <id>.` and the list, and exits 1. `/nate`, `/nate help` and `/nate usage` print the `adhoc`, `silence` and `show` lines and then `review.py list`; `/nate show <id>` prints `review.py show <id>` (user request, 2026-10-21).
  - `REVIEWED_FILE` and `catalog()`, which loads `push_catalog.ENTRIES` and checks for unique ids and named examples.
- `scripts/notify/push_catalog.py` holds every fixed phone text, from scripts and from nixos, each with realistic examples. A comment says where the examples come from. Entry ids include `accounts.*`, `quota.*`, `rust.*`, `sweep.disk_floor` and `nixos.{gpu_stopped,ups_battery,ups_shutdown}`.
- The `aws.snapshot_failed` push ends with a **For you** link to the console.
  It uses the Review Links host and `server_port` setting.
- `accounts.restart_failed` uses the title `{session} did not start on {account}`.
  The title uses an ellipsis when it shortens a long name or account.
  The title fits 44 characters.
  An unnamed session appears as `A session` in the title.
  The action is `In the natedev session, run: /agents resume {session} --to {account}`.
  The command uses the full name when it is unique.
  The command uses the session ID when the name is missing or shared.
  The push has no body.
  Only a failure without a known account move uses this push and `accounts.restart_waits_for_quota`. After a move, alert 82 goes to the `move-faults` duty holder.
- `accounts.restart_waits_for_quota` uses the title `{session} did not start: account used up`.
  The body names the account and the reset time. The action names a move to another account or a resume after the reset.
- `nixos.gpu_stopped`: sender `gpu`, need `decision` (priority 0 without an in-window `--due`), values `xid`, `meaning`, and `time` as `HH:MM <zone>` in the user's zone; wording lives in `push_catalog.py`. `scripts/notify/gpu_xid.py` owns the code-to-meaning table and CLI: `gpu_xid.py <code>` prints the meaning and exits 0; an unknown code exits 2.
- The gate assigns failed scheduled type checks on `main` to a unit.
  It sends `nightly.unassigned` only if it cannot assign a unit within `nightly_assign_minutes`.
  The key is `nightly-result:<result ID>`.
  Silence can deliver saved `nightly.result` pushes.
- `nightly.not_run` shows `Nightly check did not run`, the reason, and the next scheduled run in the user's time zone.
  It uses the key `nightly-result`. Silence keeps the newest push for each key.
  The gate omits the action line. The timer sends its own push with the `github-warmup` action when GitHub credentials are cold.
  This push uses sender `nightly` and need `note`.
  Set `nightly_result_push` to `off` in `gate.conf` to disable both gate pushes.
- The user approved `session.needs_go` on 2026-11-24. Its need is `decision`.
  The title is `{session} waits for your go`.
  The text shows `Session: {session}` and `Action: Press Go on List item {item}: {what}` above the standard footer.
- `quota.codex_workers_moved` has only a title. It names the exhausted account and the account that takes the work.
  The title says when the target spends paid credits.
- `quota.paid_credits` shows `<account> now spends paid credits: <balance> left` for a known balance.
  Its action gives the `/tune accounts codex_credit_accounts` command to run in a natedev Claude session.
  The command lists the other accounts from the live config or gives `none` for an empty list.
- `quota.paid_credits_queued` uses the same action. For a known balance, its title is `<account> uses credits until move: <balance> left`.
  The alert uses this decision while a workers move is queued. The held-push message names both send commands.
- `scripts/notify/push_texts_reviewed.json` has the form `{text_id: {example_name: {sha256, time, reviewer, objections?}}}`:
  - It is read only through `review.text_approvals()`.
  - `texts --approve` writes approvals for examples that pass review or have a current user approval.
    After the reviews, it reads the file again under `text-approvals.lock` and changes only the entries of this run.
    Thus two runs at the same time keep the approvals of both.
  - `texts --ask --id X` saves one request per pane under `text-asks` in the notify state folder.
    The command saves the request before it shows the examples. If the save fails, the command clears the request for the pane.
  - `text_asks.answer()` accepts a typed approval from the focused pane and session that made the request.
    The request expires after `text_ask_minutes`. The prompt must start with yes, go, ok, approve or approved and contain no negation.
    The function refuses approval after a script sends printable keys to the pane during the request or within one request time limit before it.
    The function deletes the request before it saves the user's exact words under `text-approvals`.
    The prompt hook still needs to call this function before it can record live approvals.
  - A matching text ID and fingerprint let `texts --approve --id X` skip the reviewer.
    The command records `user-prompt: <words> (<session>, <time>)` and an empty list of objections for each example.
  - `--approve --user-spec SOURCE` writes every example whatever the verdict. The `reviewer` field is `user-spec: <source>; reviewer: <model>` and `objections` lists `{rule, quote}`. The command still exits 1 when there are objections.
  - Approving an id keeps records only for its current examples.
  - Hand-written user-spec entries use `push_texts.fingerprint(entry)`.
- `scripts/notify/test_push_texts.py` requires that:
  - every example has a current approval;
  - the title is under 45 characters and the header plus body is under 500 (the Session line counts);
  - no rendered push contains `@`.

  `scripts/notify/test_push_texts_sources.py` fails any literal phone send under `scripts/`, `commands/`, and `codex/` outside `push_texts.py`, `pushover.py`, `send.py`. A literal phone send is `--to user`, `--to=user`, a `pushover.py` path, or `broadcast.send("user", …)`, and the test tracks list mutations and aliases.
- A status note that asks nothing goes to a log or to the requesting session, not the phone. For example, `quota_alert.py` logs `quota status <name>: …`.

### Repeated machine messages

`repeat_guard` counts a new send once per resolved recipient across `send.py` and the detached result routes.
An ordinary director fallback counts when the message reaches the director route.
A director handoff for a saved detached result skips the guard, even if the old guard held the row.
An updated peer recognizes the handoff from the result context. An older peer can still count the handoff.
A producer needs no separate repeat key.
The guard passes the first two exact copies and holds later copies to the same receiver.
It compares all text literally, including times, timestamps, PIDs, socket paths, message IDs and placeholders.
Counter identity version 2 retires the old masked counters and keeps unfinished notices.
Exact-text replay retained all 746 historical watchdog holds.
A held copy with a `--key` keeps its key claim. Thus the key window skips the next copies with that key, and the sender reads `SKIPPED`.

`config/send_repeat_guard.conf` owns holding policy and notice deadlines.
The caller uses a fixed 750 ms deadline for checks and events.
The caller reads no configuration file.
The check and event workers use Python `-I -S` to skip site hooks.
They load local modules from the checkout that contains the worker.
The worker reads policy and state, takes nonblocking state locks, and publishes state.
Send normally appends each row with one `os.write` on a file open with `O_APPEND`.
After a short write, Send writes the remaining bytes.
Send checks that each row starts on a new line and that no other writer split it.
If either check fails, Send repeats the row on a fresh line. Readers skip incomplete lines.
Neither Send nor `escalate.py` takes a file lock to append to `log.jsonl`.
Errors, busy locks, corrupt state, and timeouts admit the message and print a diagnostic.
Person and phone exemptions precede worker launch.
Lock identity is independent of reloadable capacity.
The guard limits record and preview sizes.

Recipient counters and aggregate `(sender, literal text)` episodes expire after a full window without a copy.
The sender record holds one owner notice per literal-repeat flood across receivers.
Each receiver-rate flood also has one owner notice.
The guard sends no phone push.
Reading saved state drops old phone notices, regardless of their delivery status.
Completed owner notices stay through the active episode.
Exit 0 with `SENT:` proves delivery. `QUEUED:` means the queue holds a copy.
`KEPT:` means Send saved a copy for a batch, a pause, a retry or a reader notice.
This does not confirm delivery to the original recipient.
Abnormal termination, empty success and `SKIPPED:` remain unknown and retry until confirmed or the configured age limit.
`notice_max_age_seconds` sets that limit to 86400 seconds after notice creation.
Unfinished entries survive episode expiry and keep an inactive sender record alive.
Completed entries expire with their episode.
The bounded outbox never removes unfinished notices to make room.
At capacity, new attempts admit delivery.
Notices disable expiring repeat claims.
Owner delivery can repeat after a lost acknowledgement.
The rate check counts each sender–receiver pair in its own fixed window.
`receiver_rate_count` sets the threshold in config.
Traffic to different receivers never adds up.
A receiver that reaches the threshold gets one owner notice per active episode.
The notice names that receiver and reports one session.
Rate notices never hold delivery.
Rate counters expire after receiver inactivity.
Each sender keeps at most `max_keys` rate counters.
Decoding removes saved sender-wide rate counters and their active outbox entries without a warning.
Literal counters and owner notices keep their existing rules.

`--from user`, `--human`, phone destinations and the reserved `send-repeat-guard` sender bypass counting. Accounting ownership is chosen before forwarding: the originating send.py records its outcome, including failures; internal SSH calls suppress duplicate rows and return their canonical receiver when available. Standalone transports record themselves. All event writers share one JSONL append helper, with original text, canonical receiver, provenance and observed outcome. An accounting fault never disables delivery.

The notifier detaches one supervised notice job with explicit HOME, XDG, configuration and repeat-state paths. The supervisor owns its process group, including delivery children, and kills descendants at its configured deadline or normal completion on Linux and macOS. Delivery subprocesses inherit this group. There is no nested drain worker or alarm. The nonblocking drain lock prevents overlap. Scheduling progress records admitted attempts, never inspection: insufficient budget leaves the sender cursor and notice order unchanged. An admitted attempt persists its claim and rotation to the tail of the sender’s notice list, then advances the sender cursor before discovery or delivery. Discovery and delivery share one bounded child attempt. A new attempt starts only when the supervisor deadline leaves its full configured budget plus subprocess cleanup; otherwise it stays pending for the next job. No synchronous launcher fallback runs.

With recurring jobs that have enough budget to admit work, accessible state, and notices still within retention, rotation gives later senders and notices their turn despite interrupted attempts. It cannot guarantee acceptance by an unavailable destination or service before expiry under an arbitrary backlog.

### Permission root cause: `scripts/message/rca.py`

A permission alert can open a case.
A later permission alert can join an open or started case with the same session and commands.
The `start` and `fixed` commands send no follow-up push.

- Each machine stores its own case files in `$XDG_STATE_HOME/message/rca` or `~/.local/state/message/rca`.
  Run the `rca.py` commands on the machine that opened the case.
  Each case uses one JSON file named `<id>.json`.
  The case ID uses the date in the user's time zone and a counter.
  For example, `261023-1` is the first case of 2026-10-23.
  Updates take an exclusive lock on `.lock`.
  A case records `id`, `session`, `machine`, `production`, `commands`, `kind`, `transcript` and `opened`.
  It also records `status`, `owner`, `cause`, `fix`, `commit`, `reminded`, `owner_told` and `alerts`.
  The status can be `open`, `started` or `fixed`.
  The kind can be `prompt` or `auto_mode`.
  The case stores the event time in `stopped` and the alert's waits sentence in `waits`.
  It stores the alert's sender and key in `alert_source` and `alert_key`.
  If an older case has no event time, `read_case()` uses `opened`.
  It supplies empty strings for missing alert fields.
- `rca.py open --session S --machine M --kind K [--command C …] [--transcript P] [--production <showrunner name>]` makes a case, or, when an open or started case has the same session and the same set of commands (whitespace collapsed, order ignored), adds 1 to its `alerts`. It prints `rca: opened <id>` or `rca: joined <id>`. `open_case(Report)` never raises and the command always exits 0: the alert already went out, so an error only prints `rca: no case opened: …` to stderr.
- The transcript belongs to the selected session. The current staff row supplies its production and unit labels.
- The owner message says `stopped at a permission prompt` for a prompt case.
  For an auto-mode case, it says `had a command refused by auto mode`.
  Both forms say `Find why this happened and fix the source.`
- The production's showrunner receives the owner message.
  When the production has no active showrunner, the `natedev` session receives it.
  A new case sends one message with `send.py --to <owner> --from rca --key rca-<id> --text …`.
  The message gives the case ID, session, machine, commands and transcript path when available.
  It gives the owner four steps.

  1. Run `rca.py start <id> --owner <unit>` on the machine that opened the case.
  2. Find the source of the command.
  3. Assign the fix to the unit that owns the source.
  4. Run `rca.py fixed <id> --cause TEXT --fix TEXT --commit SHA` after the fix merges.

  Use an allow rule only for a safe and expected command.
  `tell_owner()` waits for `send(argv)` and records the UTC time, key and outcome in `owner.log`.
  A new case starts with `owner_told=false`.
  It sets `owner_told=true` only after successful delivery.
  The watcher and the auto-mode refusal record defer owner delivery to the next concurrent RCA batch.
  The batch shares the time that remains in the 110-second tick budget.
  The outer watchdog allows 120 seconds.
  Failed and timed-out owner notices remain pending for the next pass.
  Direct owner sends use the configured send limit of 300 seconds.
- `rca.py start <id> --owner <unit>` sets the status to `started` and records the owner.
  `rca.py fixed <id> --cause TEXT --fix TEXT --commit SHA` sets the status to `fixed` and records the cause, fix and commit.
  It then runs `send.py retire --to user --from <alert_source> --key <alert_key>` if the case has an alert key.
  It prints the retirement result.
  Retirement removes a kept alert and stops an emergency alert from repeating.
  If retirement fails, `fixed` exits 1 and keeps the saved cause, fix and commit.
  The alert can still repeat.
  Run `fixed` again to retry retirement.
  An unknown case ID exits 2.
  A `start` command for a fixed case also exits 2.
- `rca.py list` prints one line per open or started case.
  `rca.py remind` sends one owner reminder for each case still open after 30 minutes.
  Its key is `rca-<id>-remind`.
  The watcher calls `rca.remind()` at the end of each pass.
  First notices and due reminders run concurrently.
  They set `owner_told` or `reminded` after a successful send.
  A failed send stays pending for the next pass.
- Hooks:
  - `stall_watch.permission_prompt` uses the title `<unit> is stuck at a permission prompt` and keeps the Session line.
    The action tells the user to open the unit's herdr tab and answer its prompt.
    The body shows the request in one line.
  - `stall_watch.py`: after a 60-second prompt wait, its owner receives the unit, machine and request first. The saved `told` mark stops repeated owner notices. The prompt start plus 60 seconds plus `prompt_grace_seconds` from `config/stall_watch.conf` determines user escalation, even if owner delivery keeps failing. Missing or invalid grace is reported and uses zero grace. A prompt that clears before that deadline sends no push. A prompt alert's `Delivery` carries an `rca.Report` (`prompt_report()`: the unit, the machine, kind `prompt`, the pending Bash call's command or else the pending tool's name, the session's transcript, the showrunner staff name, `stopped` (the wait's start), source `stall-watch` and key `stall-watch:prompt:<showrunner name>:<unit>`). `send_all()` immediately saves a successful alert's `alerted` flag and its report as `case_pending` in the prompt state. After the batch, `retry_cases()` attempts each pending case and clears its report only when the case opened or joined. A failed case retries on later ticks without another alert. When the prompt clears, its alert is retired as usual; successful retirement atomically moves a prompt with a pending case to `<report hash>.case.json` in the same stall-watch state directory. This saved snapshot is solely a case obligation, so a new prompt starts its own wait and can alert while the old case still fails. `retry_cases()` also reads these case files and removes each only after its case opened or joined. With no pending case, retirement deletes the prompt state. Failed alerts still retry with the same alert key.
  - `send.py`: for each local `auto_mode.refused` record, `send()` opens a case with `refusal_report()` before the alert switch and any push: the `session` value (the session with refused commands, not the sender), the `machine` value, kind `auto_mode`, each `--value command=` as given (`Options.commands`, not cut), the `waits` sentence, and the sender. No alert went out, so the case has no alert key and `rca.py fixed` retires nothing. It defers owner delivery to the next `rca.remind()` pass, so the record does not wait for the owner. It gives no transcript, so rca.py finds that session's transcript by the `session` value. `auto_mode.refused` takes no `--machine`, so no remote send opens one.

### Question review in showrunner replies

- **Registration** (`scripts/production/update_registration.py questions --state`):
  - An `open_for_user` entry is either a reminder (a plain one-line string) or an object `{text, after?, question?}`.
  - A new object item (its `text` not already outstanding) must carry `question`. Registration refuses one without it, before any review runs.
  - Duplicate texts are handled once, at their first occurrence.
  - `update_registration.plumbing(line) -> str | None` checks each `text` against `PLUMBING` when registration writes it.
    It performs no read-time check.
    A new or changed text that fails the check prints `questions: failed — <text>: …` and prevents the write.
    A stored text that fails the check prints `questions: reword — <text>: …` but permits the write.
    Read-time checks were removed on 2026-10-18 because one stored word blocked every update to hana's list.
  - Each new question is reviewed once with `review.review_question(QuestionKey(name, text), question, revision=False) -> QuestionOutcome`. This uses guide tags `question,all`, no push header parsing, no length limits and no `withhold`.
  - The Console question review reuses approval when the key, title, body, Console kind, rules, caption layout, date, and time zone match.
    The review reads saved approval before it selects the account, binary, or model.
  - Outcomes:
    - `QuestionAccepted(question)`: the original, or the rewrite if it passed a second check.
    - `QuestionAwaitingFacts(question, questions)`
    - `QuestionReviewFailed(question, details)`
    - `QuestionReviewUnavailable(question, reason)`: stored as written. A blank rewrite from the reviewer lands here.
  - An awaiting-facts or failed outcome fails the whole registration with `question held for review: …`. Nothing is written: outstanding and history stay unchanged.
  - Such a question is held in `~/.local/state/notify/questions/<sha256(name+text)[:16]>.json` (`QuestionHoldRecord`). Running the same item again counts as its revision. Question holds never reach the post path.
- **Stored fields:** a canonical question record carries `question` and either `reviewed` or `review_unavailable`.
  The [production question store](showrunner-automation.md#updates-time-log-and-questions-update_registrationpy) owns question files and fixed asker ids.
  Existing questions retain their fields without another review.
  Accepted text prints as `reviewed question: <text>`.
  The reply carries that reviewed text.
  `commands/showrunner/produce.md` defines registration before a reply asks the user for input.
- **History:** `record_question_history()` records each new open item in `~/.local/state/showrunner/outstanding/<showrunner staff id>.history.jsonl`.
  Each record contains `text`, `question` and `reviewed`.
  `withdraw` sets `withdrawn` to the withdrawal time on the item's history record.
  History remains for 48 h.
- **No Stop hook checks a reply** (user, 2026-10-19: "i have already asked you to get rid of the stop hook that does this"). The hook file was deleted after `settings.json` stopped naming it. Registering a question and carrying its reviewed text is the showrunner's rule in `commands/showrunner/produce.md`; the nightly count still reads the history.
- **Question detection** (in `review.py`):
  - `question_prose(text)` removes inline code and collapses whitespace.
  - `reply_questions(text) -> ReplyAsks(sentences, has_choices, choice_lines)` skips fenced code and `>` quotes. It finds sentences ending in `?`, and requests that start with reply, choose, pick, confirm, decide, approve, tell me, let me know, say, would you, do you want, shall I or should I. `(recommended` lines are counted as choices.
  - `user_reply_questions(text)` blanks paragraphs addressed to another session before it calls `reply_questions`. `peer_question_lead` recognises:
    - a heading or lead-in that names a recipient with `to` or `for` (unit, unit director, session, worker, agent, showrunner);
    - "sent/relayed/forwarded/message/question to …";
    - "quoted from …" or "… quote/choice/message from …";
    - "… said/wrote/asked/in its own words/own words".

    A user-return marker (`back to you:`, `for you:`, `to you:`, `to the user:`, `question for you:`, `your decision:`) gives the rest of the line back to the user.
- `update_registration.read_open_items()` reads typed questions and reminders from the production question store.
  Timing uses `DueNow` or `DeferredUntil`.
  `open_items()` prints each stored full question.

### State and config

Send stores delivery locks in `~/.local/state/message/delivery-locks/`.
Each lock covers a key alone or a key with a recipient or pane.
Send tries to lock the file without waiting.
Only the owner removes the file when delivery ends, before it releases the lock.
If another sender opened the old file, it checks the link count after it takes the lock.
A zero count prevents that sender from starting delivery.
If the operating system kills the owner, the file can remain until the next owner finishes.

| Path (`~/.local/state/notify/`; `NOTIFY_STATE_DIR` names another base for review.py, send.py's marker and the gate) | Role |
| --- | --- |
| `pushover.jsonl` (fixed path) | Each post or refusal: time, source, priority, title, posted message, outcome and detail |
| `review.jsonl` | Each review verdict |
| `review.lock` | Hold state lock |
| `text-approvals.lock` | Lock for writes to `push_texts_reviewed.json` |
| `review_off` | The user's switch |
| `held/` (`.json`, `.sending`, `.cancel`, `.held`, `bad/`, `delivered/`) | Legacy holds |
| `failed/<session_id>.json`, `failed/.lock` | Fallback markers |
| `questions/<digest>.json` | Held registration questions |
| `template-fixes/`, `template-fix-errors.jsonl` | Daily template-fix stamps and errors |

- `config/notify.conf` holds `review_timeout_seconds=60`. Tests patch `review.NOTIFY_CONFIG`.
- Worker agents are called "workers", not "seats". Worker naming and its migration are in `docs/as-built/long-lived-workers.md` and `docs/accounts.md`, not here.

## Invariants

- **No test or live check reaches the phone.** Tests fake the reviewer `runner` and `post`. Live checks use `review.py check`, `replay`, `texts` or `sample`, and none of these posts. Probe sessions never push.
- **A push is never lost to the reviewer.** A missing binary, timeout, error, quota or unreadable JSON gives `Unreviewed`, and the push goes out as written, logged `unreviewed: <why>`. A failed phone send permits no other phone path.
- **The reviewer never adds a fact.** It may cut, reorder and reword. When facts are missing it asks, and a session push that needs facts is not sent.
- **No skip flag.** Only the user's `review_off` switch turns review off.
- **Form is kept.** An action push stays an action push and a no-action push stays one. The Session line stays above `Action:`. Priority never changes. Pushover limits are a title ≤ 250 and a message ≤ 1024, header and footer included.
- **A push that fails review is not sent** (exit 6, `HELD`). Only registered ids that are not agent-written and emergency (priority 2) pushes still send, logged with the failed rules. A failing registered text requests a template fix only when it is not agent-written. `nate.adhoc` is checked like free text.
- **Use registered phone paths only.** A failed send permits no other phone path.
- **Every script phone push is a catalog entry** sent through `push_texts.user_send_argv` or `--text-id`. A literal phone send under `scripts/` fails `test_push_texts`. Question review is not a push and needs no catalog entry.
- **The approval file is read only through `review.text_approvals()`.** User-spec approvals carry `objections`. Approving an id keeps records for exactly its current examples. The reviewer's rewrites of the user's own text are never applied; agent-written `nate.adhoc` values take the reviewer's rewrite.
- **Every reader of the `Action:` line** (review.py parse, record and check; send.py; pushover.py) keeps a `Session:` line above it, and the length rule counts that line.
- **Question mode never goes through the push first-line parser** and has no phone headers or length limits.
- **Outer waits come from `review.py` helpers** (`user_send_seconds()` and the others), never from literals. Each reviewer call can take up to `review_timeout_seconds()`, and wherever a rewrite is checked again, the budget allows two reviews.
- **A terminal non-delivery** (`SKIPPED`, `REPLACED`) exits 0. Callers treat a nonzero exit as worth a retry or an alarm.
- **Changes to `questions()` keep calling `record_question_history`** with `question` and `reviewed`, so the nightly count matches the reply. Question detection elsewhere reuses `reply_questions`. Recipient context applies only to the Stop hook, through `user_reply_questions`. `reply_questions` and `sample` stay unchanged.
- **Do not commit `settings.json` or `config/models.conf` from a unit worktree;** the showrunner applies the exact lines a change proposes.

## Calibration and gotchas

**Time limits** (R = `review_timeout_seconds`, default 60; P = `pushover.TIMEOUT_S`, 15), all from `review.delivery_waits()`:

| Helper | Formula | At R=60 |
| --- | --- | --- |
| `revision_seconds()` | 2R + P | 135 s |
| `user_send_seconds()` | revision + 10 | 145 s |
| `claim_stale_seconds()` | max(`CLAIM_STALE_SECONDS` 120, revision + 10) | 145 s |
| `posting_wait_seconds()` | min(110, revision + 5) | 110 s |

- `review_timeout_seconds()` reads the file once per call. A missing file, a missing key, or a non-positive or non-finite value gives 60 and a stderr line.
- The 110 s posting cap keeps the gate inside its 120 s hook timeout. Claude Code's default hook timeout is 60 s.
- Other timing values:
  - `MARKER_MAX_AGE_SECONDS` 600.
  - `HOLD_SECONDS` 300.
  - `DELIVERED_KEEP_SECONDS` 3600.
  - 2 s cap on the model lookup.
  - `send.py` `TIMEOUT` 40; a user send waits at least `user_send_seconds()`.
  - ssh wait: timeout + `KILL_GRACE` 10 + 30.
  - Priority 2 repeats every `RETRY_S` 300 s for up to `EXPIRE_S` 10800 s.
- Live reviews take about 10–13 s each.

**Lengths:**
- The title is under 45 characters and the header plus body is under 500, counted by code. In code the title rule's stem is `push-title-under-45`, which has no rule file; the guide's title rule is `title-names-the-stake`.
- The first 150 characters make sense on their own.
- At most 3 questions.
- The full holdout example sits near the 500 limit with the Session line counted.

**Nightly numbers:**
- Question history is kept 48 h.
- The sample limit is 20, and the default sample window is 24 h.
- The worst case for a sample run is about 20 minutes (20 reviews × 60 s). The subprocess timeout is `20 * user_send_seconds() + 15`.

**Reviewer behaviour:**
- Without explicit instruction the reviewer repeats the action line at the top of the body. `validate` removes it, along with an `Action: ` prefix on the action.
- Reviewer results can vary between runs. For reviewer approval, wait for three passing runs. Use realistic and consistent example values.
- A change to a template or example value invalidates its approval. Get a new approval for the new fingerprint.
- `--user-spec` without `--approve`, or with an empty source, is a usage error. The reviewer objects to the user's four-line holdout text on every run, and those objections are recorded, never applied.

**Holds and the gate:**
- A sender killed mid-post can cause one repeat post after the stale-claim time, because the remote accept and the local release cannot happen together atomically.
- A stale or mismatched marker denies the push and is left in place. A matching marker is consumed before the held and unreviewed checks.
- `--answerable` and the hold files are legacy. Sends no longer create holds, but an existing hold still blocks a second sender (exit 4) and is delivered once by `due`.

**Tests and imports:**
- Test fakes of the reviewer must match the resolved binary by basename (`Path(argv[0]).name == "claude"`), because the resolved path is absolute.
- Dry checks run the worktree's `scripts/notify/review.py`. The installed `~/.claude` copy can lag with an older schema.
- Modules that load in copied trees import `review` lazily, because those trees lack `scripts/notify/`:
  - `sweep.send_floor_alert`
  - `update_registration.review_open_question`
  - `nightly_review.messages()`, with `showrunners` imported only in discovery

**Question checks:**
- A heading that only names a unit or session, with no `to` or `for` and no attribution, is a subject, not a recipient. Questions under it stay the user's. Status replies use such headings often.
- A dry check run against an outstanding snapshot taken after the replies over-reports. Questions registered before their reply and closed before the snapshot read as unregistered.
- The nightly unregistered count includes asks addressed to peers.

## Why

- **Use registered phone paths only.** A failed send permits no other phone path.
- **A headless `claude -p` with no tools, settings or session:** it reads every message cold, the way the user does, and cannot act. It runs on the unit account with the caller's credentials removed, so it never acts as the sending session.
- **Reviewer faults send the push as written:** an outage must never silence an alert to the user.
- **A failed session push is not sent; registry and emergency pushes are:** a live session can revise and resend. A timer or script has no session to revise in time, and holding its push loses it. So the push goes out and a template fix is requested. The hold code stays only so existing holds finish.
- **Code counts lengths:** the model reported false length failures on short bodies.
- **The time limit lives in `config/notify.conf`:** a fixed 20 s constant was too short and could not be configured, and `config/models.conf` is pinned.
- **User-specified texts are approved with recorded objections:** the user's own four lines win over the reviewer's rewrite.
- **No source tracking for example values:** the logs hold no real sends for those senders, so the catalog says where its examples come from instead.
- **No recipient filter in the nightly count:** one day's measurement found 29 of 578 showrunner replies with an unregistered ask. Only one (3.4%) was addressed to a peer only, well under the one-in-four bar, so peer asks are too small a share to matter.
- **No Stop hook for unregistered asks** (user, 2026-10-19: "i have already asked you to get rid of the stop hook that does this"). It once blocked 28 unregistered asks in one day; the nightly count still measures them.
- **One loader for the UX and message guides:** one way to do a thing.


Registered alerts and delivery footer (2026-11-01):
- Every posted push ends in `Sent by: <sender> · Template: <id>` on one line. Legacy kept free text keeps `none (free text)`. The audit reads both this and historical two-line footers.
- `mac.locked`, `github.keys_cold`, `build_hold.blocking` and `nixos.ups_power_back` carry the approved fixed wording. GitHub cold keys need no body. UPS battery and shutdown alerts also use their existing ids.
- `nixos.ups_replace_battery` asks the user to replace the worn UPS battery after REPLBATT.
- `nixos.ups_no_contact` asks the user to check the UPS USB cable after NOCOMM.
- `/alert_user` selects a fixed template first, else `alert.blocked` or `alert.decision`. These two use agent-written title, action and body: short and to the point, with live review like `nate.adhoc`.
- For agent-written pushes and legacy free-text records, the push review receives every fixed template's id and purpose. When one fits, it withholds the draft under `use-registered-template:<id>`, including emergency drafts; it names the required id instead of rewriting around it. Fixed registered live reviews and catalog example reviews do not get this instruction; fixed registered texts still send as rendered and report review failures.
- `send.py` gives `github.keys_cold` a shared `github.keys_cold:<machine>` key in its existing locked claim store. Every sender uses it. Under the claim lock, the warm-check record is saved before the key, so a sender crash before delivery cannot strand a claim without its check; a failed send releases the claim. A delivered event suppresses later sessions until the existing `github-warm-status` clear check retires it. The check survives phone expiry so a continuing cold spell cannot start a second event. Run the template on the machine with cold keys, forwarding delivery with `--machine natedev` on the Mac. No extra ledger or time window.
- New phone pushes require a registered template at both admission boundaries.

A decision uses priority 1 only before an explicit deadline within the configured decision window.
The channel recalculates this priority when it releases a kept push.

A kept decision carries its question path and opening time (`since`).
At release, a closed question drops its push.
An open question with a different `since` also drops its push.
A same-minute reopening keeps `since`, so release sends the push because the question is open again.
A missing or unreadable question record permits delivery and adds an anomaly to `pushover.jsonl`.
Legacy kept pushes without a reference still release.
The release output counts delivered pushes and dropped pushes separately.
Immediate delivery does not apply these release checks.

The 2026-11-24 change removed the review watch and its push.

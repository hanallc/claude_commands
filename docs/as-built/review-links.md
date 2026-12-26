# Review links

Review links let a session on natedev or on the Mac show files to the user in a browser. The session copies the named files into a snapshot folder and prints one short URL per file. The user clicks the URL in a terminal, often an ssh session from the Mac into natedev, and the file opens in a browser on the Mac. The URL holds the Tailscale IPv4 address of the machine that has the files, so no file goes from one machine to the other. Markdown files open as rendered pages.

## Record pages on the Mac

The Mac redirects a document request to the same path and query on natedev.
This applies to the default console, Studio, List, Review, For you, Delivered, Mockups, Questions, Changes, Investigations and Settings.
These pages include proposals and efficiency records.
A Changes snapshot also opens natedev, because its form can save an answer.
Accounts, Disks, Builds, AWS, Alerts, Branches, local files and file links stay on the Mac.
The Mac also serves the local badges.

The Mac checks the address and origin of a request from an open form or frame.
It sends record requests, refreshes, attachments and Undo requests to natedev.
It replaces a valid Mac form token with the matching token for natedev.
Only natedev stores new record presses.
The Mac sends a stored press with its original request ID.
It removes the two fields that the store adds to a List form, because natedev accepts only the form of the page.
It sends the press again at the usual interval when natedev gives no answer or a server error.
A picture goes to the machine that has its words.
When natedev refuses the press, the Mac keeps the words beside the file and does not send the press again.
The Mac leaves all other pending records on its disk.
If the Mac cannot connect to natedev, it returns HTTP 503.
If the answer of natedev is lost, the Mac closes the connection with no reply.
The form keeps the words.
A lost answer does not confirm a save.

## Questions on work items

Ask question on a linked Change, Picture, Investigation, Bug, Proposal or Efficiency card.
The List item shows your question before the owner replies.
The Change and Picture cards show the messages from the List item.
A Picture retry uses the saved question ID for the same form, recipient and words, even after a reply.
The Picture leaves the editable cards while delivery or a reply is pending.
A delivery failure restores the card with the failure notice. A reply changes the notification key.
Cards without a List item keep their own question route.
Phase 4 moves the earlier records. Until then, old reply commands still use those records.

## How it works

| File | Role |
|---|---|
| `commands/review_link.md` | The `review_link` skill. It runs the publisher, checks each link with `curl` and gives the links. |
| `scripts/review_links/review_link.py` | The publisher. It copies files into a snapshot folder, renders Markdown and prints the URLs. |
| `scripts/review_links/serve.py` | The server. It serves the snapshot root on the Tailscale address and deletes old snapshots. |
| `scripts/review_links/test_review_link.py`, `test_serve*.py` | unittest suites. The publisher tests use a fake `tailscale` on `PATH` and a temporary home. The server tests bind `127.0.0.1` on port 0. |
| `test_list_page*.py`, `test_review_page*.py` | The gate runs the List and Review tests in separate processes. |
| `test_list_page_firefox*.py` | Four modules test layout and tags, Studio updates, linked pages and actions. |
| `test_list_page_delivery*.py` | Three modules test delivery actions, repairs and recovery. |
| `list_page_test_support.py` | The List tests share `ListPageFixture` and use `load_tests` to order browser tests. |
| `review_links_test_support.py` | The server and Review tests share fixtures. Each server module imports `setUpModule`. |
| `scripts/review_links/test_review_links_conf.py` | A source scan. It fails when a module in `scripts/review_links/` reads a key that has no row in `config/review_links.conf`. |
| `/etc/nixos/modules/common/review-links.nix` | The shared job `nate.jobs.review-links` for both machines. |
| `/etc/nixos/modules/linux/review-links.nix` | The natedev restart settings and the firewall line. |

Run the tests through the queue from the repository root. Use Python 3.12 or later.

```sh
(
  set --
  for file in scripts/review_links/test_*.py; do
    set -- "$@" --module "${file#scripts/}"
  done
  ~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run \
    --repo "$PWD" --commit HEAD --apply-uncommitted "$PWD" -- \
    scripts/lib/py scripts/production/gate.py --tests-only "$@"
)
```

The flow:

1. The skill runs `~/.claude/scripts/lib/py ~/.claude/scripts/review_links/review_link.py <file>... [--new]` on the machine that has the files. `scripts/lib/py` finds Python 3.12 or later. Inline programs import from the shim’s repository root through `PYTHONPATH` and `-P`. File scripts keep their existing import path behavior.
2. The publisher checks every input, gets the host, writes the snapshot under the index lock and prints one URL per file.
3. The skill fetches each URL with `curl` on the same machine. It gives only the links that return `200`, each as the full URL in plain text. The user's terminal cannot open a Markdown link.
4. The browser on the Mac gets the file from the server on that machine, over the tailnet.

### Publisher

`review_link.py FILE... [--new] [--name LABEL]`

- `--new` makes a separate link for the file set. Without it, a run on a known set refreshes its link.
- Older callers still pass `--name`. The publisher accepts it and ignores it.
- On success it prints one URL per input, in argument order, and exits 0. On an error it prints `review_link: <error>` to stderr and exits 2.

The URL form is `http://<host>:<port>/<id>/<file name>`, with the name percent-encoded.
The `server_port` setting starts at 8765.
For example, a rendered link is `http://192.0.2.254:8765/k3x9qa/herdr-issue-draft.html`.
The URL of a `.md` input names its rendered `<stem>.html`.
The host comes from `tailscale ip -4`, parsed as IPv4.
Every tailscale command is built by `scripts/lib/tailscale.py`. On macOS it adds `--socket=/var/run/tailscaled.socket`, so the command asks the nix-darwin `tailscaled` and not the Tailscale app.
The `tailscale_timeout_seconds` setting starts at 10.
Empty output, an IPv6 address, a host name, or a nonzero exit refuses the run.

Two environment variables change the defaults. Neither changes the address the server binds.

- `REVIEW_LINKS_ROOT` sets the snapshot root for both scripts. The default is `~/.local/share/review-links`. An empty value counts as unset.
- `REVIEW_LINKS_HOST` sets the URL host, and the publisher then does not run `tailscale`. It uses the value as given and removes only a trailing dot.

Each snapshot is a flat folder `<root>/<id>/`.
The ID has six lowercase hex characters from `secrets.token_hex`.
An exclusive `mkdir` creates the folder.
If an ID already exists, the publisher tries another ID.
The `snapshot_allocation_tries` setting starts at 10.
After that many tries, the publisher refuses the run.
Each output keeps the name of its source file.
A `.md` file, with a suffix in any case, gives two outputs: the source bytes and a rendered page `<stem>.html`.
The publisher copies all other files, including HTML and images, byte for byte.
Files in one snapshot can link to each other by name.

The publisher refuses the whole request, and writes nothing, for:

- a path that is not a regular file, for example a missing file or a folder;
- a `.md` file that is not valid UTF-8;
- a reserved output name, in any case: `.index.json`, `.index.lock`, the `.review-link-` prefix, or an atomic temporary name;
- two outputs whose names are equal after `str.casefold`, a generated `<stem>.html` included. The error names both source files;
- no valid Tailscale IPv4 address.

`<root>/.index.json` maps a file set to its ID. The key is the JSON text of the sorted list of `(resolved source path, published file name)` pairs, so the argument order does not change the ID. The publisher first reads the inputs, renders the Markdown and gets the host. Then it takes an exclusive `fcntl.flock` on `<root>/.index.lock`. Under that one lock it does these steps:

1. Read the index. Drop each entry whose ID is not six lowercase letters or digits, or whose folder is missing or is a symlink.
2. Reuse the folder of the set. Pick a new ID when the set is new or `--new` is set.
3. Write each output through `atomic_file` to a temporary file in the same folder. Publish it with `os.replace`.
4. Delete the files and symlinks in the folder that are no longer outputs. Subfolders stay.
5. Set the modification time of the folder to now.
6. Write the index through `atomic_file` to a temporary file in the same folder. Publish it with `os.replace`.

The lock file stays on disk. Closing it releases the lock, also on an error. If an `OSError` occurs in steps 3 to 6 and the folder is new, the publisher deletes that folder and the index does not change. In a reused folder, the files already replaced keep their new bytes.

### Markdown page

- The page uses the source file name, for example `notes.md`, as its `<title>`.
- A viewport meta tag and a centered 48rem text column make it fit a phone. Long words and URLs outside tables wrap with `overflow-wrap: anywhere`.
- It follows the system light or dark mode with `color-scheme: light dark` and `light-dark()` colors.
- It loads `marked` 12.0.2 from `https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.2/marked.min.js`.
- It holds the HTML-escaped source in `<pre id="markdown-source">`. The `<pre>` shows until `marked` renders the page. It stays if the script does not load or throws an error.
- Code blocks and the `<pre>` fallback scroll sideways without wrapping. Tables are centered and use as much of the window width as their content needs; wider tables scroll inside the page. Cells wrap at spaces, never inside a word or number. Images fit the width.
- A custom `marked` renderer escapes raw HTML. A `<details>` or `<script>` block shows as text and does not run.

### Hana console

Each control has one name across the console.
Use one shared function for a control that appears on multiple pages.
A console phase reads this section before it starts.

Review and The List open a record below its summary row.
A refresh updates the open row at once.
The open row keeps its place on the screen, the draft, focus, and text selection.
The New item dialog uses the console dialog frame.
Select **Close**, press Esc, or select the backdrop to close the dialog.

Staff names and explicit role labels use the current role colors from the Accounts reader.
The reader gets the colors from `statusline.conf` through `account_colors.role_colors()` and `account_colors.role_color()`.
`staff_names.StaffNames` shares one staff snapshot and one color reading across each server render.
It resolves fixed IDs, session IDs, and unambiguous staff names.
The shared renderer escapes unknown names and free text without a role color.
`StaffNames.role_label(role, text)` escapes the label and applies the configured color.
Unit, unit director, merge director, and style director use the same unit color.
Without a valid color, the label uses plain text.
Button text, accessible names, filter keys, sort keys, and exports stay plain.
The owner corner shows the active unit, showrunner, or producer set in `page.<page>.owner`.
It uses the owner's staff color.
If the configured owner is unavailable, the corner shows the default recipient.
An item for a unit goes to its showrunner.
Showrunner and producer owners receive their items directly.
The page owner button names the default recipient and opens one shared dialog.
Settings uses the shared owner corner and New item dialog.
`page.settings.owner` names morty in the shipped config.
The New item dialog captures Settings as `/console/settings.html`.
Settings shows **Theme** above **Undo time**, with the chips **Dark**, **Light** and **High contrast**.
**Undo time** is the shared Slider in whole seconds, from `undo_seconds_slider_min` to `undo_seconds_slider_max`.
The page saves the time when you release the slider or press an arrow key, and shows Saved with Undo.
The Now mark shows the saved time. A failed save returns the slider to that time.
The server saves the choice in `.review-link-theme.json` in the store folder. A choice has no Undo; select another chip to change it.
The server adds `data-theme` to the `<html>` tag of each HTML page that it serves, so every console page uses the saved theme.
Without a saved theme, each page follows the light or dark mode of the system, and Settings selects the matching chip.
A choice changes the shell and every open console page at once, without a reload.
`console_theme.palette` gives each color token its light, dark and High contrast values.
High contrast uses a black background, white text, a light blue accent, underlined links and strong control borders.
Below **Undo time**, the macOS-style switch **Show closed items in The Studio** is off by default (item 1009).
The server saves it in `.review-link-studio-closed.json` in the store folder. The switch moves at once; a refused save moves it back.
When the switch is off, the Studio hides the Closed chip and its rows.
A closed question with an unread reply stays under Answered and counts there.
A link to a closed item in an open item still opens it.
An open Studio takes a new switch state on its next refresh.
The **GitHub unlock** card follows this switch. Its Days slider and Go button set `github_unlock_days`.
The card shows the last saved check for each machine.
It shows the unlock end and days left, locked, or unknown.
A late check shows unknown.
The card shows how many days before a lock the Accounts page warns you.
Both pages use `github_unlock_notice_days` in `config/accounts.conf`.
A Go confirmation says "Change from <live> to <choice> days." The change writes the key on both machines through `tune.py`.
The Settings page refreshes the dates as soon as the save succeeds.
It uses the same end as `github-warm-status`. The end is unknown for a warm cache with no warm-up time.
The `github-relock` job reads the new setting at its next five-minute check.
A locked machine stays locked until `github-warmup` runs on it.
The dialog offers Bug, Question, Proposal, Investigation, Enhancement, Feature, Task, and Scheduled.
For the meaning of each type, see "Type" in `commands/new_item.md`.
A Task files a List item of type Task, and the chosen assignee owns it (List 1114). It asks for no mockup.
The dialog has no Feedback type. The server still reads old Feedback records and drafts.
The **To** row offers chips for all eligible producers and showrunners in the staff record.
For a new draft, **To** selects the page owner or the showrunner who receives items for that unit.
On an unavailable AWS page owned by the AWS unit, **To** selects its showrunner, builds.
On the **To** line, at its right side, a muted reason says why the server chose that recipient, such as `(why morty? because morty owns the Studio page!)` and a duck emoji.
The reason shows only while that chip is selected; a long reason wraps onto more lines, aligned right.
The To group's accessible description reads the reason without the emoji.
The active List producer appears in the row when `page.list.owner` names its staff ID.
The row can show that producer when its production document is unavailable.
Send checks the selected recipient again.
If the recipient's production document is missing, Send names its path and the parent showrunner, or you, who must fix the staff row.
If the page has no default recipient, the button opens the dialog with no recipient selected.
Select a recipient to enable Send.
Select any other chip to change the recipient.
On the `source` route, a Proposal needs a native proposal folder and gets a P number.
On the `moved` route, a Proposal needs a List route and gets only an L number.
The proposal writer checks the title and body before it creates the record.
`/issue` passes a private draft to `proposal_issue.py number --draft-file`.
Numbering checks the title and body before it takes the locks.
It verifies the draft under the locks and publishes the new proposal with its number.
Generated style decisions use their own filing path.
When the selected recipient becomes unavailable, the dialog clears the selection and disables Send until you choose a recipient.
Changing the type or reopening a kept draft preserves this empty selection.
Feedback uses the native Investigation record.
Bug, Enhancement, and Investigation use the same List workflow.
Review files a Change on the List when you send feedback or return the change to a team.
**Ask showrunner to check** files a Validation on the List for the showrunner.
These paths save the List number, owner, and producer in one row write.
The List keeps the report type and shows the original words and picture.
The state shows when the item entered New, Working, or Delivered.
The producer uses `the_list.py update --state Delivered --next-step "How to try the repair"` after testing.
Needs me shows the repair instructions and the Works and Not fixed buttons on a Delivered report.
An unread answer moves the item to Answers. Mark read returns the item to Needs me for a verdict.
Works closes the item after the Undo timer expires.
Not fixed sends a notice to the owner and producer through the same Undo control.
The notice includes any words the user enters.
An empty or blank box sends the notice with no words.
The box keeps all the words within the request byte limit.
Both verdicts clear the repair instructions from Next step.
A saved Not fixed verdict puts the item under All and Working while the owner and producer receive the notice.
The row stays off all chips during Undo. When Undo ends, including when the server rejects Undo, the row returns as Working before the server reply.
So the row does not come back to Needs me. If the server does not save the verdict, the row returns as Delivered.
The action releases a direct link that kept the item visible outside the selected filter.
The browser stores the signed Not fixed request and its hold ID before sending.
The card keeps Not fixed available after an unknown result, including after a reload.
A confirmed Undo of the original hold or an exact refusal ends the request before acceptance.
A refusal keeps the draft so the user can correct it and start a new request.
A retry sends the original words and keeps any newer edits in the draft.
The List receipt identifies the exact request and distinguishes acceptance from confirmed delivery.
The hold reports the saved row while delivery is pending.
The hold stores the final delivery outcome and any refusal reason.
A retry reads the original hold if the browser has not received its result.
A code restart waits for the replay to finish.
A sender timeout shows that the item was saved and delivery is unconfirmed.
A definite delivery failure shows the sender's reason.
When the row leaves the selected chip, Studio shows pending delivery, a timeout, or a refusal below the chips.
Confirmed delivery clears the draft if it still contains the unchanged submitted words.
The page reads the delivery of a typed Tell again until the server confirms it, also when the card is closed. After five faster reads, it reads every 15 seconds.
When Tell or Ask clears the draft, the browser also clears its stored copy.
Server recovery retries pending notices with the same delivery key.
Review and Changes use Does not work for a change verdict.
Server recovery finishes an interrupted report filing before it sends the first notice.
The dialog keeps a report's draft ID across a reload.
Run `the_list.py move-review-bugs` from the Morty session to move existing open Review bugs.
A migration marks the native record before it writes the List item.
The command keeps the original words and attachments and records the List number on each completed Review record.
Run the command again to finish an interrupted migration.
Run `the_list.py move-review-waits` from the Morty session to move Waiting and Validating Review records.
The command links the source record or uses it as evidence on the List.
The source retains its words and records `moved to List item <n>`.
The command checks the source state under its lock before it files the report.
Rows that become Open before filing stay in Review.
Replies to moved records appear on the List.
The moved records stay out of Review counts and `/next`.
Run the command again to finish a move that stopped before the source log was saved.
`investigation_items.py move` counts the Review investigations that move and writes nothing.
`investigation_items.py move --write` files each one as an Investigation report, so the item has the type Investigation and no tag.
The item shows the question and, when it comes, the answer. A read investigation becomes a closed item.
An investigation whose answer is already a List item keeps that item.
The native record stays and records `moved to List item <n>`, so the Review page shows no card for it.
Run the command again to finish an interrupted move.

Select **Scheduled** to create a List item directly.
Select the owner in **To**.
Enter only the instruction in the words box.
Select the start date and time below the instruction.
The first start uses tomorrow morning at `later_morning` in your time zone.
The label beside the time shows the UTC offset for the start.
The start uses the present user time zone.
If the zone changes while the dialog is open, the server refuses the Send and names the new zone.
The dialog keeps the date and time, shows the new offset, and waits for another **Send**.
Select a time from the list or type a 24-hour time.
The list uses `park_time_step_minutes`.
Select **Repeat** for a series.
The date controls the weekly, monthly, and annual choices.
Use **Custom…** to select the interval, days, and end.
**Send** needs a future start that matches the rule.
The message below the start gives the reason for a disabled **Send**.
If a time occurs twice on the selected date, the label beside it says that the first one is used.
If the server cannot read the time zone, the page keeps the owner name and **New item**, and the log names the error.
The browser keeps the instruction, start, time zone, and rule together.
During recovery, the dialog locks these fields and retries the same request.
The dialog hides page details and attachment controls for Scheduled.
**Send** closes the dialog immediately.
The server checks the start and repeat before the Undo time starts.
If the server refuses the schedule, the dialog shows the original values and the reason.
After the save, the toast shows the Scheduled receipt as plain text.
The first line names the recipient, the producer when different, and the List item number.
The receipt omits the source when it repeats the producer.
The next two lines show the start and repeat.
An assignment notice warning appears on the last line.
If the server does not confirm the save, the page sends the original submitted fields again by itself.
A repeated Send of a filed Scheduled draft returns the same List number.

The List colors Owner, Producer, staff names in log sources, and showrunner names in the count strip.
The log shows the staff name for a stored unit ID when the staff snapshot has the ID.
For a Plan conversion during an owner move, the log shows **Owner move** and omits the request ID.
The log omits an **Updated** entry if the page supports none of its saved fields.
The Producer filter, table headers, and narrow card label use the producer color.
The log colors Producer and Unit labels. The Go box colors the role phrase.
The status colors Producer in Producer answering. The waiting note and Go box color staff names.
List delivery notices and feedback log entries use role colors for the notice recipient.
Delivery notices also color the showrunner who received an alert.
They keep the notice words and time.
Review colors Owner, Source, staff log names, and owner menu options.
The Review action heading colors the word showrunner in Sends to showrunner.
Review colors the staff names in Sends to, Question for, and Answer from headings.
Proposal and efficiency cards show Assign next to Approve.
The default shows the card owner's name and sends the approval to that owner.
Assign lists current showrunners and unit directors by name in their role colors.
Approve sends only to the selected assignee when you select a name.
Mockups colors card owners and their roles. The group links use the colored names.
Legacy Changes and Questions color the Showrunner filter label. Changes also colors the feedback prefix.
Legacy question pages color each source and its parent separately.
Branch pages color the Unit prefix and unit names.
The branch list uses parked branches from staff and run history with a recorded unit owner.
It checks the worktree's repository or the parent production's repository for a missing parked worktree.
Rebuilds colors recorded requesters.
Each Builds data reading shares the name spans and role colors with the page.
Its tables, charts, target owners, queue priorities, and marked staff fields in tooltips use those spans.
The tooltip renderer escapes other fields as plain text.
The swap reader marks titles that name staff and keeps those markers in smaller-group members.
The swap chart and tooltips color only marked staff titles.
Program titles stay plain.
Swap details carry separate staff references and context text.
The swap display applies the existing public text filter and keeps the staff markers.
Grouped process labels and Disks lease labels also keep those parts separate.
Gate descriptions and Mac hold reasons keep their staff fields separate from the recorded prose.
The reader marks each staff field before it joins the display text.
The renderer colors marked staff parts and escapes paths, programs, and other context text.
Old readings without marked parts stay plain.
It renders each priority name before it joins the names.
Target availability and Builds tooltips color explicit staff role labels.
When a target has no unit or showrunner, the page shows the recorded holder with a plain Holder label.
The AWS costs table colors the Unit header and recorded staff names in the Unit column.
The Unit group control uses the role color before selection.
An open AWS day applies role and staff-name color changes on the next Builds data reading.
The refresh keeps focus on the same control in the open day.
Disks colors staff session names in the Sessions table and its tooltips.
The page uses the saved owner to color a session folder with a generated name.
Each page render reads the current role colors.
Held folder names and task names stay plain.
The console navigation shows no staff name fields.
The Units board emits Markdown through `unit_phases.py`; this checkout has no Units console route.

Saved role colors apply after the next page render or Builds data reading.
Color changes need no console restart.
The console and Builds processes need their normal code reload when this implementation is installed.
The renderer preserves each configured color in both themes.
It does not choose a different color when contrast is low.

`change_page.py` without rows prints one fixed link, `http://<host>:<server_port>/console/`.
`/console` without the final slash forwards to `/console/` with the same query.
The server renders `/console/` from the current code and configuration at each GET.
A merge to main thus changes the console with no new link and no restart step.
A render error gives a 503 page: **The console is not available.**
Selected-row links with `--production NAME C27` still open their own signed `changes.html` directly.
The console sends `Cache-Control: no-store`, a same-origin content policy, and permits same-origin framing.
Its title is **Hana console**, followed by the selected page title.

`GET /console/loaded-revision` uses the usual address check and returns JSON.
The server reads Git once at startup and again after each restart.

- `revision` gives the full commit ID at startup, even if the checkout moves. A Git failure gives `null`.
- `reason` gives the cause of a Git failure. Otherwise, the string is empty.
- `started` gives the process start time in ISO 8601 with the UTC offset.
- `files_changed` is true if any loaded module file meets one of these conditions.
  - The server cannot read its size or modification time.
  - Its modification time is at or after process start, even before the server records its first stamp.
  - Its size or modification time differs from the recorded stamp.

The navigation shows Accounts, Alerts, AWS, Builds, Disks, Jack panel, Machines, Mockups, Placement disk POC, Studio, and Workflows.
The desktop has no top bar: each page shows its title once, as its own heading.
The two POC pages use their own layouts and styles. Each has a title and owner control.
The other pages use `page_frame.STYLE`.
Each page centers its main column in the console frame, with a maximum width of 1124px.
Builds and Workflows use the `page-wide` class on `main` to use the full pane width.
The title starts 32px from the top and left edges of that column.
Each navigation page places `page_frame.title()` directly above its content.
The title, status line and content use the same centered column on all console pages.
Cards and form controls keep their page styles.
Review and The List label the state filter **Show**.
They share the chip markup and the chip control script in `record_table.py`.
The List uses the shared facet count code in `record_table.py`.
Review counts its chips in one pass over the table rows, because a Review chip click can also reset Show or Owner.
They share the parking menu, date picker, and browser script.
The timed park action saves to the item's store.
Every page uses the shared background and text colors.
The status line has the same background as the page.
The frame reserves scrollbar space, so short and long pages keep the same column position.
A successful action updates the page without a confirmation line by default.
List **Unpark** and Review **Done** show confirmation lines.
An action that fails uses the shared action failure notice.
Branches shows the remaining branches after deletion.
The page uses the shared notice for deletion or delivery failures.
The original address follows the latest saved list, including when report delivery fails.
If the manifest update and next-list publication fail, the POST response still excludes the branches it deleted.
Mockups uses the page notice if the image is deleted and the list cannot refresh.
The shared frame freezes the title, the action area, and the status line at the top of the page.
Review also freezes Search.
Search sits to the right of the status above 800 px and below the status at smaller widths.
On a desktop, the Studio frozen top holds the Producer picture tabs, Search and the count line.
The count line sits under Search.
The Tag, Owner and Show chips scroll with the table.
The Top priority card scrolls below these filters.
The frozen top has an opaque page background.
The content scrolls under it.
At widths of 640 px or less, only the title stays in view.
The action area and status line scroll with the content at these widths.
Review Search also scrolls with the content at these widths.
The Studio picture tabs, Search and the count line scroll with the content at these widths.
In short desktop viewports, the Studio lets the picture tabs scroll inside the frozen top.
The Studio table header scrolls with the rows.
When a refresh increases the frozen top height, the Studio keeps a visible open row below the frozen top.
The action area holds the owner name and the New item button.
The script puts the actions beside the title when they fit on one line.
When they do not fit, the actions stay above the title.
The frame measures the frozen top when its size changes.
It uses this height as the page scroll padding for anchor jumps and focused rows.
The root height property does not inherit.
The frame also sets the height on elements with `data-page-top-offset`.
The AWS region filter and the image group index use this height to stay below the frozen top.
A page can add action buttons between the owner name and New item.
`page_frame.page_action_button(action, icon, label, dialog_id)` makes one button, and pages pass it through `actions`.
`owner_control()` and `with_owner()` take `actions`. The names `new-item` and `owner` are reserved.
A press on a page action button opens its dialog with `showModal()` and binds it with `bindConsoleDialog`.
`bindConsoleDialog` binds each dialog one time. A second call for the same dialog does nothing.
When the dialog closes, focus goes back to the button that opened it, and the page does not scroll.
A press on the copy of the button inside its own open dialog moves the focus to the first control of the dialog.
The AWS region filter sticks directly below the frozen top.
The page gives targets below the filter a scroll margin equal to the filter height.
The Mockups group index uses the measured height on the index itself. It sticks 16 px below the frozen top.

The stacking order is as follows, from lowest to highest.

1. Page content and its sticky bars (z-index 3 or lower).
2. The frozen top (z-index 4).
3. Menus, tooltips, and the Builds paused badge (z-index 5 to 10).
4. The Undo stack.
5. Modal dialogs and the image zoom in the browser top layer.

The window rule in `page_frame.py` keeps New item available while a page window is open.
A page window is a `<dialog>` that a page opens with `showModal()`.
These are the windows:
1. The picture zoom window in `page_frame.py`.
2. The New item window in `new_item_dialog.py`.
3. The List review box in `list_page.py`.
4. The Accounts color picker in `accounts_page.py`.
A modal dialog makes the rest of the page inert, and a popover shown after it is also inert.
Thus the frame adds a copy of the action area to each window when the window starts to open (`beforetoggle`).
The copy is the last child of the window.
It follows the position of the action area and stays in view when that area scrolls off the phone screen.
The window removes the copy when it closes.
The copy has the same labels as the area. It has no `id` attributes.
The controls in the copy have no plate and no edge, so each part of the copy that shows is a control.
The copy itself takes no clicks: a click beside its controls goes to the window, as a click on the backdrop does.
A window meets the action area when a part of the window and the controls of the area overlap from left to right.
While a window meets the copy, the frame sets `--page-window-top` to the bottom of the copy.
On pages with frozen desktop controls, the value also clears the bottom of the frozen top.
The frame measures each open window at these times:
- when the window opens, and when another window closes,
- when the view or the action area changes size,
- when a picture loads.
It measures first with the current value. A window that meets with the value keeps it, so the measure keeps the scroll of the window.
Only when the window does not meet with the value, the frame removes it and measures again.
This second measure is necessary for the zoom panel, because its top and height follow the value.
A scroll does not change the left and right edges. On a scroll, the frame moves the copy and sets the value again only when it changes.
A centered window stays centered on both axes.
Its maximum height is `100dvh - 2 * max(16px, --page-window-top)`, so a tall window that meets the area clears the copy.
New item and the other console dialogs use this limit. The zoom panel starts at `max(16px, --page-window-top)` and ends 16px above the bottom of the view.
A window that does not meet the area has no value, so it keeps the place and the height limit of main.
The Accounts color picker keeps its place next to its swatch, and the copy covers none of its controls.
The List review box is placed at the top of the view, so it starts below the action area.
The keyboard reaches the copy in the window: press Tab after the last control of the window.
Escape, the backdrop and the focus return of each window do not change.
New item opened over another window opens above it.
When New item closes, the window under it stays open, and focus goes back to the New item button in that window.
A press on the New item button in the copy inside the New item window moves focus to the words box.
In the Saved state the words box is hidden, so the press moves focus to **Done**.
The shared `.page-status` line follows the title.
It shows the state, data time, round trip and server render time, in that order.
Live uses `radio` and `--room`; Reading uses `loader-circle` and `--accent`.
Late uses `clock-alert` and `--warning`; Failed uses `triangle-alert` and `--error`.
Paused uses `circle-pause` and `--ink-3`.
A hidden page or a replacement hold shows Paused before the other states.
Otherwise, the state order is Failed, Late, a busy Paused state, Reading, Live.
Late, Failed and Paused show a reason after the last data time instead of timings.
Builds and Disks keep the shown data time when a later read fails.
A first read shows only Reading until data arrives.
A slow read retains the last data time and timings.
The age increases each second without a request.
After one minute, the line shows the age in whole minutes, without a clock time or zone.
Round trip covers request start through the first frame after the data appears.
Render time comes from the server or the data writer.
The browser does not estimate render time.
Studio measures the request on the server.
For the first load, the timer stops before the server compresses the page.
It includes any wait for a new page. The warning uses this request time.
The hover shows the median build time and the count of up to 10 successful Studio renders.
`config/console.conf` sets timing limits, the Reading delay and each page's age limit.
`status.review.age_limit_seconds` supplies the age limit for Review and the legacy renderers.
Values above the timing limits use `--warning`.
Late and Failed remain at the top during scrolling.
The line wraps between its positions on a phone.
The status speaks only when its state changes.
Reduced motion stops the loader icon.
`page_frame.createPageRefresh` owns the refresh timers, visibility handling, failures and status drawing.
Each loader checks the request identity before it changes content.
An older response cannot replace a newer response.
Studio, List, Review, Changes, Questions, Investigations, Accounts, and Mockups pause a refresh while the focused text field receives letters.
The refresh waits before the request and before the page update.
`page_typing_quiet_seconds` in `config/review_links.conf` sets the quiet time to two seconds.
The latest refresh continues when the quiet time ends.
A page passes `page_version.script_version(*VERSION_PARTS)` to `title`, which puts it on the status line as `data-script-version`.
`VERSION_PARTS` holds the page's static script, style and markup.
The hash also covers `page_version.SHARED_PARTS`, the parts that each page shares: the frame style and refresh script, the owner heading assets (`PAGE_SCRIPT_ERRORS`, `HEADING_STYLE`, `OWNER_STYLE`), `CONSOLE_DIALOG_ASSETS` , the New item dialog script and style, and the shared date, time and schedule controls.
A page in `change_page.document` adds `change_page.DOCUMENT_ASSETS`, the style and script around each page.
`reloadForNewScript(page, held)` is the first step of each refresh after the loader's stale-request check.
It runs before any page early return and before the page swaps content.
When the fetched page has another version, it reloads the page.
Accounts, Mockups, The List, Review, the Changes and Questions pages, and Investigations call it.
An open page then never runs an old script on a fragment from a changed page script. No page has a second reload rule.
Review reads its snapshot version as JSON, so that answer names the script version as `script`, and Review passes the string.
A Review refresh reads only the index and the card bodies. Its version also hashes `SHELL_PARTS`, the fixed shell markup: the search field, the Type and Show chips, the notices, the table head and the open-row template (`record_table.render_inline_detail()`).
Only a visible edit or a save in flight holds the reload. The shared `pageHoldsInput` finds a visible edit:
- a shown text field with unsaved text,
- an open dialog, menu or date picker,
- a shown text selection that is not empty.
A text field marked `data-reload-safe` holds the reload only while it has focus, because the address restores its words after a short wait.
The List and Review search fields carry it.
Words in closed items or hidden cards do not hold the reload.
The reload discards words without a saved draft. Mockups restores saved drafts from hidden cards.
Each page passes its save in flight as `held`:
- Accounts: its `hold()`, which covers the color popup, the move menu, the quota panel and their pending saves,
- Mockups: `sending`,
- The List: `saving`,
- Review: `pendingSaves`,
- the Changes and Questions pages: `activeSaves`,
- Investigations: `sending`.
The New item dialog stays open while it sends, so the open dialog holds the reload.
Each save POST uses `page_request_timeout_seconds` from `config/review_links.conf`.
Pages write the duration in `data-request-timeout-seconds`.
The Review card frame and the New item dialog read the duration from their own settings.
A held save gives the result its own timeout and allows time for the server's Undo grace period.
The New item screenshot request has no time limit.
A request timeout ends one attempt. The browser keeps the same request ID and the pressed state.
The browser sends the request again until the server replies. A refusal shows the reason.
While the reload waits, the status shows no text about it. A hold never shows Failed or Late.
When `reloadForNewScript` holds a reload, it records the hold. When the hold ends, the page reloads at once.
The shared `reloadWhenHoldEnds` checks the hold on the 1 s status clock and on each `input`, `change`, `close` and `selectionchange` event.
The first held reload adds these event listeners, so the shared script has no effect on the page when it loads.
It listens in the bubble phase, so the page's own handlers run first. A `close` event does not bubble, so its check runs one task later.
Each save end calls the page refresh's `changed`, so the check also runs then.
A selection holds the reload only while it shows. A selection in a hidden row or a closed dialog has no client rects and does not hold it.
The check does not wait for a timed refresh, so a page with refresh period 0 also reloads.
There is no time limit on a hold.
A held reload answers with only the busy reason. A page hold does not keep this answer back.
The status keeps the data it shows and counts the answer as current, so a long edit stays Paused and never shows Late.
Before the first data, a held answer shows Paused with its reason.
The browser keeps the scroll place across the reload. The address keeps the open row, the shown card and the filters.
Accounts and List read their rendered page at `page_refresh_seconds` intervals.
Review checks the snapshot version at that interval.
After a quiet period, the first read gets the kept snapshot and wakes the worker even without a file event.
The page uses `data-checking` and the version response uses `checking` while the worker checks the sources.
Review checks the version each second until the worker finishes.
It requests the compact index only when the version changes.
The server starts the Review worker at startup. The worker prepares Question history before it builds a snapshot.
Review requests use the published snapshot.
A browser save wakes the Review worker.
The server records the save before it sends the first response byte.
It records the end of the request again to include changes from delivery.
Only the full Review page, `?index` and `?version` wait for a source check that starts after the save.
Cards, reports, links and `?filed` use the kept snapshot immediately.
A read that waits for the first snapshot also checks for saves that occurred during that build.
If the reads stay the same, the worker keeps the snapshot.
Otherwise the read waits for publication of the changed records, including a short List handoff update when possible.
If the check or build fails, Review returns the kept snapshot immediately.
Later reads use that snapshot while the worker retries.
After 5 seconds, a waiting read also returns the kept snapshot.
The first snapshot for a List view has a separate 15-second limit.
A save waits for this snapshot before it takes the save lock, because the worker publishes under that lock.
If the List view changes before the save gets the lock, the save releases the lock and waits again.
The 15-second limit starts with the save and covers all these waits.
The page and version response indicate a pending check until the worker succeeds.
This rule includes saves from Studio, Mockups and other console pages.
Studio reads only the requested Question keys when links are missing from the snapshot.
Review rejects a snapshot with a read time earlier than the newest one it has seen.
On machines that read staff over SSH, GET, HEAD, News polls, and background Review builds share a staff snapshot.
The server reuses this snapshot for `staff_snapshot_seconds`.
After a cache read fails, readers use direct staff reads for the same interval.
The staff owner reads its local file directly.
POST routes that can save answers, change staff, or send messages read staff directly.
A Studio Go or No reads staff once from its authority, and every step of that save uses this read.
These routes clear the snapshot when the action ends.
Accounts preferences, News polls, and Disks polls keep the snapshot.
Builds revalidates `memory.json` at its feed interval.
Each GET of `memory.json` marks the Builds folder with the empty file `viewed` (`memory_files.mark_view`). HEAD makes no mark.
The feed calculates the page only while this mark is younger than `status.builds.age_limit_seconds`.
The feed and the server watch the folder for file changes, so a page read ends the pause at once.
The first GET after a pause waits for a new reading, up to the same limit, so the page shows no old numbers.
The feed checks the Mac builds and sends the Mac alerts at all times.
Without an open page it reads no queue view, report or AWS cost.
The server uses only `If-None-Match` to decide whether to return HTTP 304 for a static file.
The server sends HTML responses, Review versions and Review indexes with gzip when the client accepts gzip.
Static HTML, CSS, JavaScript, JSON, SVG and TXT files also support gzip.
An explicit gzip quality takes precedence over the wildcard quality.
Responses that support gzip include `Vary: Accept-Encoding`.
Static files have different ETags for gzip and identity.
HEAD returns the headers for the selected encoding with no body.
Disks shows the drive cards and the session list.
Disks reads `disks.json` at `page.poll_seconds` intervals and requests a new measure when needed.
Disks shows Paused with the reason **Measuring…** while a measure runs and reads succeed.
The loader result carries `busy:'Measuring…'` while the measure runs within `wait_seconds`.
The shared component records the data, age and answer time from each busy result.
Failed and Late override this busy reason.
The `hold` function delays page replacement; a busy result does not delay it.
The old sizes remain visible during the measure.
An unsuccessful read shows Failed with the read error while the measure runs.
Old sizes alone do not make Disks Late because the page measures on demand.
Disks supplies `answeredAt` to the shared status component after a server answer.
The shared component uses that time for Late and keeps the size timestamp for the visible age.
Other pages use their data timestamp for Late.
A completed measure returns Disks to Live with the new size age.
A measure that exceeds `wait_seconds` clears the measure state even when reads fail.
The action failure notice shows **The measure did not finish.**
A refused measure shows its reason in the same notice.
A successful measure request clears the notice.
A failed data read uses the refresh status line.
If a read remains pending past the age limit, the status shows Late with the retained data age.
AWS reads its published page when shown; its hourly publisher sets the data time and render time.
Mockups reads its rendered page when shown.
Review retains typed text across refresh and holds replacement during an active save.

The title uses bold 26px text.
At 560px or less, the edge space is 24px at the top and 16px at the sides.
Accounts, AWS, Builds, Disks, Mockups, Studio and Review put the title and status line in the same place.
Its toggle collapses the labels into an icon rail.
Hover and keyboard focus show each collapsed label.
The browser stores the collapse state in `localStorage`.
Each storage operation catches failures, so blocked storage does not stop navigation.
The selected page fills a same-origin frame beside the navigation.
Each page that the user opens keeps its own live frame, and the console hides the others.
A navigation click back to a page shows it as the user left it: filter, card, type, scroll and typed text.
A hidden frame keeps its layout with `visibility:hidden`, so its scroll position stays.
The shell follows the system light or dark theme.
At phone width, a slim top bar shows **Hana console** and a menu button.
The frame uses the full page width below the top bar.
The menu button opens the navigation above the frame.
A page choice, the Escape key, or a click outside closes the navigation.
The phone navigation starts closed and does not change the stored desktop state.

`?page=<id>` selects a page.
Missing and unknown ids select the first configured entry.
Navigation clicks update this query with `history.replaceState`.
A plain click on a console link from a page frame selects the destination in the shell.
The console applies the link's recorded place and keeps the source frame open.

The console URL also records the place of each opened page as `at.<id>=<path, query and fragment>`.
A reload or a shared link opens each page at its recorded place.
The console takes a recorded place only when its path is the configured path of that page; otherwise it opens the configured URL.
A place equal to the configured URL removes its `at.<id>` key.
The console reads a frame's place when the frame loads and at each `hashchange` in the frame.
If a frame fails to load, the console retries its last place after `frame_retry_seconds` (2 seconds).
The console checks its health before it shows the outage page.
A page that changes its place with `history.replaceState` posts `console-place` to its parent, so the console reads the place again.

A page in a hidden frame can pause its refresh: `window.frameElement?.hidden === true` while the frame is hidden.
When the console shows a frame that was open before, it posts `console-shown` to that frame, and the page can load an update at once.
The Review page follows both rules.
The shared refresh component stops data requests in hidden frames and hidden browser tabs.

Older links forward to the fixed address with a 303 and keep their query.
The server forwards `/<snapshot>/console.html` to `/console/`.
It forwards an all-list `/<snapshot>/changes.html` to `/console/changes.html`.
It forwards `/<snapshot>/rebuilds.html` to `/console/rebuilds.html`.
A snapshot whose folder holds a selected-row manifest keeps its own `changes.html`.
A forwarded link can come from a folder that the sweep already deleted.
Older browser folders still accept answers that a page posts to them.

`config/console.conf` defines entries in file order.
The server reads it through `conf.read("console")` at each console request.
Each entry defines `page.<id>.label`, `.icon`, `.title`, and `.url`, and can define `.items`.
The configuration has no Changes, Investigations or Questions entries or age limits.
The console renders every configured entry.
The URL value has the form `python:<module>:<function>`.
The function takes no arguments and returns a URL path under the review root.
The console also accepts a full URL from the configured review origin and converts it to a path.
The URL function raises one of `review_link.SNAPSHOT_ERRORS` when the page is unavailable.
An absent function also makes the entry unavailable.
That entry remains visible and shows **Not available** when selected.
The unavailable view shows the configured owner and uses the shared New item dialog when a recipient is available.
Each console request resolves the current configuration and page availability.

A page joins with one configuration block and its URL function.
The page serves itself at that path and permits same-origin framing.
A link that leaves the page uses `target="_top"`.
The server must not send `X-Frame-Options: DENY` or `frame-ancestors 'none'` for these pages.
`change_page.page_url` returns the fixed `/console/changes.html` path.
`change_page.questions_url` returns the same page with `?type=questions`.
The Builds entry calls `memory_feed.page_url`.
That function returns the configured Builds page URL without publishing a reading.
The AWS entry calls `aws_page.page_url`.
That function returns the AWS page URL without publishing the page.
The AWS entry shows **Not available** until the publisher writes that page.
`serve.published_console_page` identifies the published path as `aws`.
The server uses the configured AWS owner in the published page and the unavailable view.
The New item button names the recipient resolved from that owner's staff record.
The Machines entry uses the Lucide `server` icon.

A page includes `__PAGE_SETTING_CONTROLS__` once in its head.
`page_frame.template` replaces that slot with the style and script from `setting_controls.py`.
The page renders these controls with the following functions.

1. `slider` takes the label, bounds, step, chosen value, live value, decimal places, and an optional unit.
   A unit such as `s` or `days` follows each shown value after a space, also in `format(value)`.
   `pageSettingControls.connectSlider(root)` connects the native range input to the display.
   Read `value` for the choice or `live` for the saved value.
   Use `setValue(value)`, `setLive(value)` and `format(value)` to update or display a value.
   Use `input` to listen for the native range input events.
2. `amount_box` takes the text before and after the USD field, its minimum, step and value.
   Read or write the field through `valueAsNumber`.
3. `go_button` takes the button label and the page and key for the setting.
   Call `pageSettingControls.connectGo(root, slider, describe)` with the slider. `describe` returns the confirmation sentence.
   Go uses the slider live value as the old value in each confirmation.
   The Go button shows the confirmation line before Confirm can send the choice.
   Cancel closes the confirmation. Confirm disables the controls while the server saves.
   Go updates the Now mark from the live value in the reply.
   A successful save with a live value emits `setting-saved` with `detail.value`.
   A refusal or failure shows one line below Go and keeps the proposed value.
   Use `setLabel(label)` to update the button and `cancelConfirmation()` to close an obsolete confirmation.

Go reads the request token from `GET /console/tune`.
`POST /console/tune` accepts the fields `page`, `key`, `value`, and `token`.
The POST requires a same-origin Origin header and the current request token.
A setting save has no Undo. The console refuses a request to hold one with HTTP 400.
The server checks the token before it stores a request that waits for an earlier save. Clear in For you and Kill use the same check.
A replay of a held request needs the hold replay proof in place of the request token.
`console_tune.SETTINGS` registers allowed page and key pairs with the target document, range and step.
The server validates exact decimal steps from the minimum.
It refuses pairs absent from the table.
The table holds `settings` with `github_unlock_days` in `config/accounts.conf`, whole days from 1 to 90.
The route calls `tune.py` with the page and Go button in the reason and user words.
It returns Saved with HTTP 200, Refused with HTTP 400, or SaveFailed with HTTP 503.
Each result includes `live_value` from a fresh configuration read.
An unavailable live value is `null`.

Needs me in the Studio shows the rows that stop work now above its item rows (List 3193).
For a question with fixed answers, name the answers with `ask --kind choice`.
The console has no For you page and no For you or Go menu entry.
The group heading says "Stops work now · <n> · oldest first". The oldest request comes first.
The group has four row kinds: Go request, refused action, command and rebuild.
Each row shows the number, owner, producer, item, state and next step in the Studio columns.
A pill names the kind. A refused action row shows who sent it, its item and what went wrong.
The title, the reason and the other sentences of each row link item numbers and `#tag` words. A command and an answer button have no link.
An item link opens the item dialog. A tag link shows the List filtered for that tag.
The page reads the known tags only when a text has a `#word`. It does one read for all the rows (`the_list.known_tags`).
The Studio reads the rows from `/console/for-you.html` and applies its `[data-for-you-cards]` block.
A window that opens `/console/for-you.html` changes to the Studio at `#show=needs-me`, so the rows always have their style and controls.
An old `?page=for-you` link and the old Studio place `#go-requests` open the same place.
The Needs me chip count adds the rows that stop work now.
While a stop row shows, Needs me hides the empty result and **Show all items**.
When neither group shows a row, the empty result returns without a reload.
Each command row shows the title, reason, machine, working directory, and command.
The Copy button copies the command and leaves the action open.
The card kind defines the close line below the reason.
The close line names the check or says the user clears the card when it is done.
Each row shows how long the request waits. The wait time turns gold at 24 hours.
A new or updated GitHub access step clears the last attempt time for the other machine if the step names it.
The notes timer checks that machine on its next pass.
The card closes when a current check after filing confirms access on that machine.
The Clear button hides the row and decreases the Studio count at once.
Undo restores the row and count until the hold time in Settings ends.
After the hold, Clear records completion for an action or saves a receipt for the rebuild occurrence.
A Clear checks which version of the action the user saw.
A rebuild receipt applies to the open requests on a request card.
For a comparison card, the receipt applies to the expected system path and the observed occurrence.
A changed expected system path gives the card a new ID.
Clear leaves the rebuild needs in their native store.
A failed clear restores the row and shows a notice with its title.
Studio hides the empty group unless it shows a source failure, a notice or a delivery confirmation.

The Studio menu entry shows one Needs me count. The phone header shows the same count as a **Needs me** link.
The Studio uses the total in `count` from `/console/for-you.json`.
The server counts each item once, even if it also has a refusal question.
A zero count hides the badge and the phone link. The phone link opens the Studio at `#show=needs-me`.
The Studio sends `for-you-snapshot` with its number of held rows when its rows change. The shell subtracts the held rows and reads the count again.
A count from an incomplete read is stale until a complete read. A failed read shows the last complete count as stale.
The shell refreshes at `page_refresh_seconds` while visible, on focus, and when a page frame sends `for-you-completed`.
A completion message during a shell read schedules a second read.
The Studio rows refresh at the same time, on focus and when the tab becomes visible.
Studio shows **Retry** when a read fails.
It keeps the rows from each unavailable store and updates the rows from the other stores.
A new tab has no rows to keep. The next successful read replaces the rows from that store.
The group and the Needs me filter count the visible rows. The server checks each action when the user presses its button.
Refresh keeps the selection and Copy confirmation on each unchanged row.
The JSON response uses `Cache-Control: no-store`.
Each count reads the rebuild comparison from disk.
The rebuild cache keeps each machine’s last successful running path and expected path, with a separate time for each.
The cache records the revision for each expected path.
Only an expected path for the current revision can update the comparison.
A path from an older revision leaves the comparison unknown and keeps any saved rebuild need.
A saved rebuild stays open until a successful probe matches that path.
A legacy cache adds no rebuilds and becomes due for refresh.
Each need marker has the form `rebuild <machine>`. Its second word identifies its machine.
An invalid machine record or a malformed marker for that machine makes its comparison unknown.
The cache becomes due for refresh.
The reader logs and ignores a marker if its second word is missing or names an unknown machine.
A failed probe or evaluation preserves the last successful value and time of that path.
The cache evaluates each machine in a separate Nix command.
A failed evaluation starts a retry delay. Running probes continue during that delay.
The cache reuses successful evaluations for the same commit and source when it retries.
If no confirmed probe exists, the reader can use the running path from the rebuild changes cache.
The reader saves a need from that path in a separate file for each machine before the count uses it.
If the save fails, the need still counts for that read.
The reader holds the machine’s lock while it reads the changes cache, compares the paths, and saves the observation.
Both cache writers take the same locks before publication.
A read, write, or lock failure makes only that machine’s observation unknown.
Lock failures include errors when the reader releases a lock.
The reader logs the failure and keeps the count from the facts it can read.
A refresh publishes the comparison cache before it reads or updates any observation file.
A failed observation update leaves the published comparison available and the refresh continues with the other machine.
The reader uses the current comparison and matching changes record to identify the running revision.
Needs me counts the requests that the reader can read.
If the reader cannot read the folder, it uses the requests from the last complete read when available.
Needs me skips unreadable records and shows a warning.
The reader keeps the last complete action count if the action read fails.
The count includes each machine once, even when it has an open request and a comparison shows a rebuild.
The server marks the count stale and identifies the affected parts in `kept_parts`.
The server marks a count from an incomplete source read with `partial: true`.
Each comparison says the machine needs a rebuild, needs no rebuild, or has an unknown result.
An unknown comparison adds no count or card. Open rebuild requests still count.
When only the rebuild comparison is stale or incomplete, the badge shows the count without a state word or outline.
The cache distinguishes successful, failed, and skipped probes. A skipped probe keeps the last comparison facts.
The background refresh writes one system log entry when a probe or evaluation fails.
A cache path failure leaves the comparison unknown and logs one entry until the path can be read again.
If the staff read fails, Needs me keeps its Go rows and updates the available actions and rebuilds.
The server sends no new count if the action or request store has no usable count.
If a request fails or gives no count, the navigation entry uses the latest complete count.
The entry marks a retained count as stale.
A partial count stays visible only until the next read result.
The browser saves only confirmed counts for this console origin.
A zero count hides the entry even if the count is stale.

#### Saved answers that wait

A pressed answer that is not applied yet leaves the rows that wait for nate (List 6213).
Its item goes to the end of Needs me, below the heading "Your answers · <n> · not yet applied".
The row has no button. It says "You pressed <button>. Your answer is saved and waits. You do not need to do anything."
For a press that gives no answer, such as Close, the text says "Your action is saved and waits".
If the save fails, the text is "Your answer is not saved yet, because <reason>. It stays here until it is saved. You do nothing."
For a press with words, the text is "Your words are not saved yet, because <reason>. They stay here until they are saved. You do nothing."
Go, No, Works, Not fixed, Tell, Ask, the answer to a question and **Later** give an answer. Each other press gives no answer. Without words, its text starts with "Your action is not saved yet".
If the browser cannot store the press, a reload loses it. The last sentences are then "Keep this page open until it is saved." or "Keep this page open until they are saved."
`save_fault.py` has one text for each reason:

| Cause | Reason in the text |
| --- | --- |
| The browser has no network. | "because this device has no network" |
| The server does not reply, or natedev does not reply to the Mac. | "because the Studio does not answer" |
| An older save got no reply before its time limit, and the server runs. | "because an earlier save is not finished yet" |
| The disk is full (`ENOSPC`, `EDQUOT`). | "because the disk of the Studio is full" |
| The server cannot write (`EACCES`, `EPERM`, `EROFS`, `EIO`, `ENOENT`, `ENOTDIR`). | "because the Studio cannot write to its disk" |
| Each other cause, and a name that the page does not know. | "because of a fault in the Studio" |

After a reload, a press that is on its way shows "The Studio is saving your answer. It stays here until it is saved." The text names the words or the action in the same way.
After a server restart, a press that failed shows "a fault in the Studio" until its next try.
Tabs that share browser storage can read the press before the server has it.
When the save ends, each tab removes the text at once.
While a press of the page is not saved, the page refreshes all other items (List 6338).
The item of the press keeps its row, its words and its text, and shows its other changes after the save.
A page with such a press does not reload for a new script before the save ends.
The text of a row follows the state of the answer without a reload.
An open item shows the same text in the ask and hides its buttons. The item keeps its composer.
`waiting_presses.py` joins two sources:

- The server lists the answers in its send hold. The list has the item, the ask and the button name, and no words of nate.
- The browser lists the answers in its own save outbox.

The page that sends the press shows its usual result until a save fails.
After a reload, the item shows whether the browser still sends the answer or the server holds it.
If the save fails, the item shows the cause in each window that knows the press.
This applies to these presses, under each filter:

- Go, No, Works, Not fixed, Retry, Mark read, Close, Park and Unpark
- Tell, Ask, the answer to a question and **Later**
- **Start now**, **Schedule**, the end of a schedule and **Clear**
- **Top**, **Clear top priority**, **Unpause**, **Work on now**, **Add to queue**, **Turn into**, a plan approval, a sequence change and **Send words**
- A mockup choice, the removal of a picture, and a change of the title, the description or a tag
- Works, Does not work, Mark read and the feedback on a linked change

`waitingPress` in `waiting_presses.py` is the one place that reads a stored save as a press. A new List action shows the text without more code.
An item with no message box shows the text at its status line.
A move in the queue of the Org view shows the text only in the List view.
A damaged press file is an exception after a restart of the server. The server cannot read the press, so its list does not have the answer.
Other browsers then show the item with its buttons. The browser that holds the press still shows the saved answer.
The producer gets one alert for the damaged file. See “Receipts for held saves”.
A press that is only in one browser does not show on a different device before the server has it.
If the server refuses the answer, the item goes back to its place with its buttons.
After a reload, the List shows each refusal reason above the rows unless the open item shows it.
The browser keeps a refusal only if it can write the refusal to its store.
One reader in a window claims the requests and replies that share a hold.
The browser marks pending requests when it clears that refusal.
If two windows send the same press, the second window can lose its reply.
A late reply can then show the reason once more after a reload.
A Studio frame that shows only an item reads the refusal when that item opens.
If a picture row is absent, the List shows the reason for the refused deletion.
If the sender closes before it gets the reply, the open List reads the refusal.
When the page returns words to a draft, it removes the refusal.
If the page is open when the refusal arrives, a reload keeps the words but loses the reason.
Words that return to the item message box after a reload keep their reason through each later reload. An edit or a new press ends it.
A refused tag stays in its field only until the next reload.
After a reload, a newer repair draft keeps both texts if it lacks the submitted words.
If the server refuses a repair while the page stays open, a different draft keeps only the newer words.
A failed Undo of a title shows the reason without creating a draft.
For other presses without an editor draft, the browser removes the refusal five seconds after the page gets the reply.
If the page or frame closes sooner, the next List can show the reason again.
Two open windows can each show the same refusal.
A refused title or description keeps its own draft and reason through each reload.
When its draft is saved, the reason goes away. A good save of a tag, a sequence change or a title also ends the older reason for that same press.
A refused tag goes back to the tag field with its reason, also after a reload. A newer text in the field stays.
The menu of the field stays closed then, so it does not cover the reason. It opens again when nate types or clicks in the field, or presses the down arrow.
The editor keeps the exact input when it receives the refusal. Before then, the stored request has the text without outer spaces.
Each change in the editor updates that draft until nate saves again or cancels the edit.
A closed item shows the reason and the draft on its status line. When the user closes that open item, the page discards the refused text.
If a different window changed the refused text, it stays.
If the page closes the item, or if the status line did not show the text, the text stays.
If you open a closed item through Builds, the item can hide the words that the page returned.
The words of a press in the item message show in the box of their item while the save fails. The words of a question card show with its text.
The Needs me chip, the total line and the Studio menu count leave out the saved answers.
`/console/for-you.json` gives the number of saved answers in `saved`. The shell subtracts the larger of `saved` and its held rows.

#### Other console parts

`rebuilds.url` in `config/console.conf` still names `change_page.rebuilds_url`.
That function returns `/console/rebuilds.html`.
`?page=rebuilds` still selects that page for commit details.
The shell refreshes its grouped details while that page is visible.
The status line shows only the session's adhoc review items under `Review:` (List 1096, nate 2026-12-01).
With no adhoc item, the status line has no `Review:` row.
Review saves the delivery recipient with each pending follow-up.
Ask question in Review sends to the showrunner.
Followup on the legacy Questions form uses the question's relay.
When staff answer a question from Nate, Review shows the answer under Responses.
The New item command uses `for_you.host` in `console.conf` to find the console peer.
`tailscale ip -4` returns the peer address.

A navigation entry shows the Lucide `sparkle` icon when its page holds an item added after the user last opened that page.
An optional `page.<id>.items` key names the page's items function, in the form `python:<module>:<function>`.
The function takes a `console.NewsRequest` and returns the keys of the items that wait on the page.
Mockups uses `images.waiting_images` for registered images without `feedback_at`.
The Mockups page and its items function share the same waiting-record filter.
Temporary change images stay outside the Mockups page and its new mark.
A page without an items function, or an unavailable page, never shows the icon.
The console posts `open=<id>` for the page it shows to `/console/news`.
While the Rebuilds page is open, it posts an empty `open=`, which records no page as seen.
A window without focus also posts an empty `open=`.
Linux browsers count a covered window as visible, so a second console window on a page does not clear that page's icon.
It posts when it loads, at each page choice, when the window gets focus, and at each `page_refresh_seconds` interval while the browser tab is visible.
The answer also names the version of the menu, a hash of the console document without the owner names of unavailable pages.
An open console with another version loads again at its address, so the open page and its place stay.
It waits while a page in a frame, or a frame in that page, holds typed words, an open dialog or a send without a result.
It loads one time for each new version.
The server shares one collection of item sets across news requests for `page_refresh_seconds` after the collection finishes.
It does not share a collection while a page has no result yet. The next request collects again.
A change to the configured pages starts a new collection.
Concurrent news requests wait for the same collection.
The server records the open page's item keys in the private `console/.review-link-seen.json`.
The server holds the seen-file lock during the record update only.
Page requests do not wait for the news collection or its lock.
It answers `{"new": [<id>, ...]}` with each other page that holds a key absent from its record.
The server keeps the record, so the phone and the desktop show the same marks.
A page with no record takes its present keys, so the first visit marks nothing.
Opening a page clears its icon at once.
An item that leaves a page and comes back after the user opens the page shows as new again.
An items function that fails writes one line to the server log, and its page shows no icon.
An items function returns `console.PageNotRead.NO_RESULT` while it has no result. The answer then also names that page in `"not_read"` (List 5924).
The open tab keeps the icon that the page has, until an answer has a result for it. It asks again at its normal time.
Such an answer does not change the record of the page, also when it is the open page.
In the open sidebar the icon's center lines up with the status dots of unavailable pages.
In the collapsed rail the icon sits at the top right of the page icon.
At phone width the menu button shows the icon while any page holds new items.
Items functions that use the same source can share its read through `NewsRequest.shared`.

The console vendors SVGs from `lucide-static` **0.468.0** under `scripts/review_links/lucide/`.
`torus.svg` comes from `lucide-static` **1.77.0**, because 0.468.0 has no torus icon.
The console navigation can use only the names in `console.ICON_NAMES`.
Other pages use more icons from the same folder.
That folder includes the versions, the sources, and the ISC license.
The console shell inlines the icons and makes no CDN, font, script, or stylesheet request.

### Builds memory tooltip

Hover over a running step with a memory trace to see its chart.
The chart fills the width of the tooltip at the normal text size.
On natedev, the chart shows program memory without the file cache for steps in `MEMORY_CHART_STEPS` and gate runs that run tests.

On the Mac, the chart shows the sum of the memory that the processes of the test run use.
Mac test runs have no reserve.
The chart shows one point every 30 seconds, so it can miss a short peak.

On AWS, gate test runs and Hana GPU runs show memory use for the whole machine.
The tooltip shows **Memory** with the value **whole machine** directly above **Reading age**.
For a merge group or a run without a reading, **Memory** appears directly above the chart key.
AWS runs have no reserve.
The chart shows one point every 5 to 7 seconds for gate runs and every 60 seconds for GPU runs.
A short peak can occur between samples and be absent from the chart.

- A gate run that runs tests has one part called **Test**.
- A nextest run has **Compile** and **Test** parts. Before tests start, a run without a peak run shows **Test** only in the table.
- Other steps with a chart have one part called **Compile**.

Only Hana nextest on natedev records a separate test reserve. The feed excludes nextest runs without a recorded test start from peak runs.
Blue shows this run. Purple shows the complete run with the highest memory peak for the same build shape within the chart age limit.
For a gate run, the shape includes the job. For a job with named modules, it also includes the module names.
If two peaks are equal, the feed uses the newer run.
The feed sends the start time of the peak run as `peak_run.started_at_ms`. The key shows it in the user's time zone, which comes from the AWS cost report.
Without that report, the key shows the time in UTC.
A dashed line shows the reserve for each part that has one.
A run without a reserve has no dashed line, **Reserved** key or **Reserved** row.
Before nextest starts the tests, the Test part shows the test reserve of the peak run if available.
The parts share one time scale, but each part is at least 64 px wide.
While nextest runs tests, the Test part ends at the next whole minute, or at the end of the peak run if that is later.
The **Now** line marks the elapsed time of the part that runs.
On the Mac, the last point can be to the left of this line.
A trace that ends before its step has no **Now** line.
Each peak has a dot and its value in GiB.
A shade and a bracket show the time when the peak run compiled the final `hana` crate. With two or more such times, the last label gives the total.
The table shows Elapsed and Now for each part. It also shows Reserved for runs with a reserve. Only the part that runs has a value for Now.
The Test column shows **not started** until the tests start.
If the page has read the chart, the New item action adds to the item the start time of the peak run, the table values, the peak and the `hana` crate time of the peak run, and the last sample of a part that does not run.
The tooltip shows **Past run** as **none recorded** when no whole run matches within the chart age limit. The chart then shows this run alone.
The `feed.past_run_max_age_days` setting in `config/memory_trace.conf` applies only to the chart.
A feed process reads each finished trace file one time. It reads a file again only after a read error, and it writes no error line. It does not open a file older than `feed.past_run_max_age_days`.
The feed writes each chart to its own file, `program_memory/<reservation id>.json` in the Builds folder. It writes a file only when the chart changed, without a disk flush.
The row in `memory.json` holds only the path of this file in `program_memory`. Each running row with a trace has its chart.
In each refresh the feed writes the chart files, then `memory.json`, and then removes each chart file that `memory.json` does not name.
A refresh that fails keeps the files of the last good reading. While no page is open, the feed changes no file.
The web server sends a chart file with the same access rules as `report.json`. This read does not mark the Builds folder as viewed.
A chart file that the feed cannot write or remove gives one line in the feed log in each refresh. Only the row of that chart has no chart.
The trace worker keeps old trace files.
After a reload, the worker continues the same live trace for each matching local reservation.
It saves an incomplete copy of an abandoned trace and keeps the live file.
For AWS runs after a service restart, the worker saves an incomplete copy, removes the original live trace and starts a new one.
The page reads a chart file only while the tooltip of its row is open: when the tooltip opens, and after each new `memory.json` reading.
The tooltip has its final size and place before the chart data comes. If a read fails, it keeps the last chart of that run, or shows **Chart not available.** The next reading tries again.
While the page is paused, an open tooltip keeps its chart. A tooltip with no chart yet reads its file one time.
The New item dialog opens at the press. If the open tooltip has read the chart, its values go in at once. If not, they come when the read ends, if the same dialog is still open and its item is not sent. A kept draft keeps its first values. A chart read stops after one refresh interval.
Disks uses the shared step tooltip fields.

### Review page

Select a Review row to show its detail and actions below the summary.
A refresh updates the table and the open row at once; there is no **Show updates** step.
Review and The List use the shared `record_table` function `preserveRecordRowTop` around each refresh, detail load, and save result.
The function measures the open row before and after the update and scrolls by the difference.
It turns off scroll anchoring while it sets its top space, and its scroll target keeps the current fraction of a pixel.
Firefox scrolls by whole pixels from a fractional position, so the row stays within 0.1 px there too.
The open row keeps edits made during a save, including the field selection.
A save response from before the row closed cannot replace the reopened detail.
The draft stays editable during the refresh and stays in the new detail.
The next open shows the latest detail.
A question or feedback on a change or a proposal keeps its row open, and the row shows its own saved result immediately.
A Tell that completes a proposal keeps the completed result in its open row.
Every other save fades the row out during the save and closes it.
If the response has no detail, the page requests the detail immediately.
A confirmed action that closes the item closes the row, even if the detail cannot refresh.
The response reports whether message delivery is pending.
Each refresh in the delivery window asks for the delivery state, through the first refresh that reports delivery ended.
The setting page_delivery_window_seconds limits the delivery window.
Review publishes the current question delivery notice before it reports that delivery ended.
Linked and standalone Review cards reserve a 52 pixel status row above the body.
The row shows the save failure and **Show updates** without moving the shown detail.
A long failure reason ends in an ellipsis, and its title contains the full reason.
The old form cannot submit while the update waits.
The card keeps edits when the user selects **Show updates**.
The open row shows a refresh error below the detail and keeps the shown detail and draft.
If a refresh removes the open item, its row leaves the table.
An item link in the address to an item that is not on the Review page closes the open row and shows the missing item notice.
A `data-record-jump` link inside a card to a missing item keeps the row open and shows the link notice in the row.
A linked item that a save handed off stays hidden until a snapshot shows it in its new state.
The exception is a row that its own save kept open with the result.
That row stays open and listed until the user closes it or opens another item.
A refresh, a chip that keeps the row listed, Back or Forward to the same open item, or a link to that item never ends it.
After that, a new link to the item shows no row until the snapshot arrives.
Closing the row returns focus to its toggle when focus was in the open row.
The open row's log scrolls in its own area, like the List log, with the same `list_log_max_height_rem` limit.
A refresh, a detail load, or a save result keeps the log's first visible entry at the same place.
The question cards show at the top of the open item, above the fields (List 1087).

A Review link with `type=for-you` and no action or rebuild key opens Studio with the Needs me filter.
An action or rebuild key in `item`, `jump`, `row`, `key`, `filter-key` or `body` opens Needs me in Studio.
This rule applies to the query and the fragment, with or without a type.
The link opens the console on Studio.
The Review snapshot reads the action files to report a Bug for each unreadable file.
The Review index excludes action records. It keeps saved questions about refused actions.

The console menu has no Review entry.
A console link that names Review, Changes, Questions or Investigations goes through the old addresses.
If the old addresses keep the link, the server opens its saved place as a full page.
A console link with no saved Review place opens Studio.
A console tab from before the removal still posts `open=review`. The server reads it as no page and sends the new menu version.
The tab then reloads on Studio. Typed words, an open dialog or a running save delay the reload.

`/console/review.html` accepts Review links, including old notices and evidence.
The server checks the family route for each selected record.
For a source family, Review handles the link.
The old Questions and Investigations pages select the Review type.
The old Changes page opens Review or the selected card.

For a moved family, `old_addresses.py` reads the query or the saved place in the console address.
A small page sends fragment fields to the same server on the same origin.
The Review lookup uses the owner or source unit to select a short ID.
A verified key opens its Studio item or stored question.
An unfiled record opens the shared Studio card by full key.
A missing or ambiguous ID shows a message and a link to Studio.

Studio keeps the supported type, owner, search, Show, sort and selection fields.
The source owner supplies the owner when the link has no owner.
The server translates each key in a linked set to its Studio item key.
It omits filters that have no Studio equivalent.
A filter without a type or record opens Studio only when all five families use the List.
The Review body, filed, index and version reads keep their response formats.
Selected-row snapshots retain their signed legacy forms.

`review_items.py` reads the existing question, change, investigation, proposal and efficiency stores.
It projects each record into one `ReviewItem`; it stores no second record.
Each item has an ID, type, owner, source unit, title, state, times, log and permitted actions.
Each item also exposes `waiting_why`, which is empty on older records without a reason.
Waiting filers must supply a reason.
The shared rule refuses empty text and text that contains only spaces.
Questions store the reason in their registration.
Investigations and proposals store it in their frontmatter.
Efficiencies store it in the review file beside the ledger.
The user's Ask question text supplies the reason.
Changes store the request reason with their delivery state.
Validation uses the user's feedback when the feedback contains text.
Validation uses the stated validation request when the feedback is empty or contains only spaces.
`waiting_why.py list` lists Waiting items without a reason, with their key, type, title and filer.
This command does not allocate question IDs or write records.
`waiting_why.py set --item <key> --text "<reason>"` uses the filer's writer and refuses items outside Waiting.
The writer checks the current state under its lock before it stores the reason.
Questions use the canonical owner lock, including questions without a current owner.
The command prints one plain error line for a refused update.
`investigation.py file` requires `--waiting-why` and files an Investigation on the List.
The caller owns the investigation.
The command saves the List row in the folder of the producer set in `page.list.owner`.
A producer who files an investigation also produces it.
For other callers, the command uses the producer map or the configured List producer if the map has no active producer.
The Python `followup` API stores the follow-up words as the reason.
`proposal_issue.record_review` and `efficiency_reviews.record` require `waiting_why` when setting the Waiting mark.
`candidates.py outcome E<n> deferred --waiting-why "<reason>"` stores the reason beside the ledger.
The states are **Open**, **Validating**, **Waiting** and **Done**.
Changes use Validating while the showrunner checks the change.
Records use Waiting while they await an answer or action.
List and Review use the queue rule in `question_path.py`.
An active Later value hides the item in Review and puts it in Parked on the List.
An unread answer puts the item in Open on Review and Answered on the List.
The row shows **New answer** while the answer is unread.
Review uses the saved answer time or the latest Answer event time.
An answer is unread if its time is after the last Mark read or Later.
During validation, a Change answer must also follow the current handoff and question.
An answer without either time remains visible in the record.
Saved positions and exchange IDs identify copies in the display.
Review keeps the legacy history when it cannot identify a copy.
Review, the question count and `/next` interpret legacy local times in the user's zone.
Mark read removes the mark.
Review and Studio show “Marked read” for a change. The saved receipt keeps the question ID.
Mark read also works when the Question owner is unavailable.
An active Later value continues to apply after Mark read.
A decision that still requires an action stays in Open after Mark read if Later does not hide it.
The List and Review keep their existing Later storage formats.
Review keeps native Waiting and Validating states for records that still use the native reply path.
The count readers and `/next` use this shared reader.
The count readers include open items.
An open investigation and a deferred efficiency item do not count.
Questions receive a stable, shared `Q<n>` ID in their registration records.
The native writer assigns the ID under the question owner's lock.
All Review reads use the file name for a legacy Question until a native write assigns its ID.
This includes the Open read and the Review snapshot.
When the allocator cannot read a named local document needed to find record folders, it refuses the allocation.
Proposal filing reports the reason before it saves a record or reserves its ID.
Review checks that the selected Question still matches the saved record before it replaces a pending follow-up.
The `answer-question` command rereads the selected Question file before draft review and under the owner lock.
The command checks the record owner and the saved ID and refuses an unreadable target.
A reply to an earlier Ask question keeps the latest question open.
The native Question identifies the pending Ask if a stop advances the delivery slot before the Question save.
The Review card shows on-time replies above their Asks in newest-first order.
The card places a late reply below its Ask.
Review uses the Ask ID to place a reply, including when two Asks have the same words.
The List writer uses the Ask ID for a reply. A read mark does not change that ID.
For older replies, Review uses the saved exchange and any saved reply position.
Review can match words to one unused Ask without an ID.
An older reply with an ID and no position goes after the other replies to its Ask.
Review preserves the Ask words, including a first line that starts with `For:`.
The pending Review or Studio message stores its Ask ID and log position.
The question queue saves the pending Ask and its log entry together. The delivery uses that log position.
The saved reference survives a unit rename during the save.
If the delivery slot write fails, Review uses the save receipt to restore the Ask reference and words before delivery.
The sender log uses the saved Ask ID.
A delayed message for a superseded Ask includes its original command and the supersession notice while the Question is open.
A delayed message for a closed Question gives the closure notice and omits the reply command.
A pending Studio delivery alert checks whether the Question is closed before it sends.
If the alert duty has no holder, the console owner remains eligible even if the user's message to that owner failed.
For a closed Question, the alert gives the closure notice and omits the reply command.
If the check cannot read the Question, Studio logs the error and continues with the next alert.
If Studio cannot read the Question, it reports the error once. It does not schedule another Ask.
Review uses sent, queued and kept entries to recover an earlier Ask.
Review reads these entries from the Ask log `message/review-asks.jsonl`, not from the whole message log.
`send.py` adds each Review Ask message to the Ask log when it writes `log.jsonl`.
The first read on a machine makes the Ask log with one scan of `log.jsonl` under the message state lock.
A recorded Ask ID identifies the Ask even if other Asks have the same words.
For a legacy entry without a recorded ID, Review renders each saved Ask with the current route and the send formatter.
The comparison includes the Ask words, the command, and any delayed delivery notice. It normalizes whitespace.
If no Ask matches, Review compares the original Ask text with the full message and then without the first routing line.
If more than one Ask matches at one step, Review uses the current Ask when its ID and exact text match the delivery slot.
Review can pair earlier slots with superseded Asks in save order when their words and counts match.
An accepted message and the current slot's saved reference can identify one earlier Ask when the slot counts differ.
The reply log saves the ID of the Ask that the reply answers.
A legacy reply needs a saved Ask or a matching delivery slot.
Review skips the write if that Ask already has the same answer, including a legacy answer without an ID.
Ordinary reminders serve the owner's session; Review excludes them from items and counts.
Questions without an owner remain visible under Owner unavailable.
An owner id with no staff row also shows as Owner unavailable in the Owner menu and on each card.
Other staff ids with no row, on the Review, Studio and Mockups pages, show as Name unavailable.
A page never shows a staff id code.
These questions have the state Open and retain their previous count totals.
They have no answer control until an owner becomes available.

The Type row shows All.
A link that selects Questions, Answers or Bugs also shows that chip.
Answers also appears when an answer waits.
Review omits Changes from the table and its counts.
Change links by key open standalone cards. The saved records and links remain available to Studio and List items.
The Studio shows filed questions and answers. Review retains unresolved legacy replies under All.
An old Question or Response filter link still selects that filter for legacy records.
Legacy Bug records remain visible under All and in searches by ID.
Review opens old Bug filter links with All types selected.
Only a Question filed through the dialog appears as a Response after an answer.
The Response uses the Question's existing key, owner, exchanges and log.
The Question stays in its native store during the complete exchange.
Proposal and efficiency queues show titles. Reply commands keep the record IDs.
Proposal filing stores the proposer's staff ID.
Review resolves a legacy proposer name to a staff ID when exactly one live staff row has that name.
Review keeps the stored reference when there is no match or more than one match.
The recorded production still controls routing.
The table columns are Id, Type, Owner, Item, State and Age.
One row can open its card in place.
`record_table.py` supplies the table styles, filters, sorting and open-row controls for Review and The List.
It also supplies the empty filter row for Review, The List, Disks and AWS.
When a filter has no matches, the row names the selected filters and search text.
**Clear search** clears the text, keeps the other filters and focuses the search box.
**Show all items** resets the filters and focuses the first filter control.
The row shows only when a reset would show a result.
Review and The List keep their usual empty text when a reset would show no results.
Disks keeps the rows that group smaller folders or sessions.
When a Review action removes a card, the shared table keeps a copy of the row and its open details in place.
The copy fades and collapses while the rows below slide up.
`card_fade_out_ms` in `config/review_links.conf` sets the duration. Its initial value is 450 ms.
The Review page can restore a pending card after the user scrolls one viewport.
The page restores this card after all row animations end.
When Later hides the last card for an owner, Review keeps the Owner filter selected and shows a zero count.
A save can change the card's sort values. The copy keeps its previous values until the fade ends.
If the request fails, the row slides back into view and the current card stays selected.
`card_fade_in_ms` sets the duration of the return. Its initial value is 600 ms.
Review and The List read both settings when they render.
If the fade is still in progress, the return starts at the copy's current height and opacity.
The animation updates when the user opens or closes a card during the transition.
On Review, the status region above the table shows a failure only for the most recent submission.
It shows that failure when the row or its details are hidden.
The next save attempt or reload clears this notice.
On the List, the region shows the reason of each failed item action while that item is not open. A new action on that item or a reload ends the reason.
Filter and sort changes apply at once.
The Age column sorts by age: the down arrow puts the largest age first, and the up arrow the smallest age first.
The page opens in the server order until the user selects a column.
The reduced motion preference disables row animations.
The shared `record-id` class keeps each ID and its expand arrow on one line.
Each row becomes a card at phone width.
The Type, Show and Owner rows use native buttons with a count and a pressed state.
The Owner row shows the selected owner and owners with the selected type and words in any Show state.
It hides the other Owner chips.
Each selected chip counts the rows in the current view.
Each other chip counts the rows that a click on it would show.
Click another Owner to clear the source filter.
An explicit filter change can return the Owner filter to All when no items match the type and words.
An owner with matching rows in another Show stays selected with a zero count.
All stays first and counts every matching row.
An unknown owner returns to All and clears both owner and source-owner constraints.
Owner names resolve against all known owners before the type and Show filters apply.
The address uses the resulting selection.
Type and Show changes restore owners when their rows match again.
The Show row offers All, Open, and Done below the Type row.
Old Waiting and Validating links select Open.
Review expands legacy filter names in the query and fragment before it combines them.
The query wins for names in LIST_QUERY_FIELDS that both sources supply.
The fragment wins for other names, including sort and dir.
The Owner row follows the Show row.
Exactly one Show chip stays selected. Pressing that chip changes nothing.
Type and Show counts include an Owner reset if the click would return Owner to All.
The table and the three chip rows use the same row data and filter rules.
The browser counts all matching rows, including rows outside the current scroll window.
One typed `ReviewIndexEntry` record defines the row data for counts, filters and column sorting.
The shell carries the active index, including states outside the selected view.
Each changed version supplies a complete replacement index.
The index contains the key, ID, type, owner, source owner, owner name, title, state, filed time and update time.
It also supplies the source name, urgency label and Later time for each summary.
A Validating Change supplies the time of its request.
The wire format shares identity names and omits an ID when it equals the key.
A Response uses the Question type in the index and adds a Response flag.
Tabs that use the earlier script ignore the flag and display the row as a Question.
The index contains summary values and shared staff labels.
The server sends card bodies on demand.
The server sends gzip when the browser accepts it with a positive quality.
Each body response carries its snapshot version.
The browser displays an available body as soon as it arrives, even if its version differs from the index.
The body supplies the row state before the browser enables its actions.
A version difference starts the guarded page refresh.
If the index changes during the request, the browser accepts only a body with the current index version.
The refresh keeps the open form when its body has the same version as the new index.
If the body request or index reports a missing item, the browser closes the card and shows the missing item notice.
The Show chips replace the right count text.
All includes active Review records.
The Review build also retains the records that open List items need for their details.
The build reads each Question and Investigation queue once for Review cards and List detail.
Publication and the deferred cache send all ordered candidates to the resolver.
The resolver selects the last copy of each key.
The build records the same read notices, including errors in Investigations with old filenames.
One resolver selects Review copies for Studio, the full List item page, List detail, save responses, and deferred updates.
A partial Review update keeps the selection until a complete read replaces it.
When the lookup has the linked records, opening the item makes no full Review read.
A full disk read selects from the current files.
New links to Questions and Investigations use the full queue order before publication.
The deferred cache checks only the links that the snapshot does not cover.
For a Question without an open copy, this check includes all Git history. A Proposal needs no history search.
A detail that reads from disk uses the same order: the checkout first, then the history for such a Question only.
Its List links come from the saved index of each item. It reads another item only when a link shows that item.
The List dialog opens the source shown in the detail.
The dialog preserves a source selector from a generated or pasted link.
For a pasted Review key, the dialog uses the same publication as List detail.
Before the move, report answers and attachments use the Investigation that the resolver selects.
After the move, Studio reads the reports, original questions, answers and attachment references from the item.
The item log includes the original owner, replies and verdicts for each investigation or bug.
The item supplies the study or code actions, status and attention mark.
Linked Change cards pass all matching rows to the resolver.
The dialog and attachments use the resolver to read that source, including edits before publication.
An edit to that source keeps actions and refresh on the current card.
The dialog shows a historical copy without Review actions.
A linked copy change updates the Studio version and ETag.
Changes to these records alone keep the Review index version.
A List handoff refresh reuses the Question and Investigation candidates and reads the current List links.
The Review build watches the source files and updates the records when a source changes.
Old completed Change and Investigation links open the saved result or history.
The filters-hide notice clears when the current filters include the item.
Older Changes and Questions pages clear save notices when the item leaves the pending set.
The reply command reads the selected Review record directly.
An answer to a valid Change row skips a malformed row in the same list and keeps that row.
Review skips unreadable records and offers **Retry**.
Review logs each source failure and shows a notice for its file and row.
A known source failure uses alert 79 and the title “Review could not load a file.”
The alert names the source, the read stage and the error class.
It omits raw errors and Git output.
Review tracks each failed read by source and stage. A summary read cannot clear a card body failure.
A successful read clears the failure for that stage.
A full snapshot clears a failure it once reported when it no longer reads that source, even if another reader also reported it.
An unreadable folder keeps the failures of its files open.
If Review still reads a missing file, the failure stays open and the alert repeats at the usual interval.
The recovery thread clears missing files only for failures outside the full snapshot.
Review keeps active card details until the card leaves the snapshot or the details load.
Completed cards and Studio have separate details stages. A full snapshot cannot clear those failures.
A source stays on the record regardless of its age.
When no failed sources remain, Review uses the same recovery rule as a successful save.
A List scan can clear an empty folder after it reads the folder.
The history read skips a ref to a missing object and reads the other refs.
Mockups and Branches show readable records and name the unavailable source beside **Retry**.
The Units report keeps readable units and names unavailable plan or run sources.
**Ask showrunner to check** files a Validation on the List.
**Send feedback** and **Does not work** file a Change on the List.
Standalone change review links use the same filing path.
List filing completes before the verdict saves.
If List filing fails, the verdict stays available for retry.
**Ask question** sends the question through the native reply path.
The change leaves Open and its counts when the request starts.
A failed save restores the row and its counts.
An unmoved Validating change opens from its row in All.
The row and card show **With <validator> · Validating for <duration>**.
The validation record stores the validator’s staff ID.
The page resolves the name from that ID.
At deploy, the conversion adds the validator’s staff ID to each open validation that needs it.
The conversion uses the saved message destination or the current showrunner when the log has no destination.
The browser updates the duration from the saved handoff time.
When the record has no handoff time, the page shows **With <validator>**.
The card shows the item, steps to check it, proof and the log.
**Ask a question** sends **Your words** to the validator named above the button.
The card shows **Question for <validator>** and **Answer from <validator>** when the answer arrives.
The active validation log shows **Asked <validator> to validate**, **Asked a question about validation**, and **Answered the question**.
The question and answer sections show the full text.
The question and answer preserve the active validation and its handoff time.
All counts the change while it still belongs to Review.
A chip with a zero count is dim.
The next changed snapshot replaces the index.
An unchanged version retains the index and checks expired Later times.
The fresh index supplies the state and revision of each active item.
The browser removes a saved marker when the index moves beyond its submitted revision and saved state.
A fault returns an unmoved change to Open.
A reply returns an unmoved change to Open.
For a moved change, the List links to the native record with the result.
A works result moves the change to Done without a notice.
Review removes the completed change.
Stable chip IDs retain keyboard focus after a Show load or refresh.
The row window moves other rows around the focused row when the user scrolls.
Each focus change mounts the adjacent rows before the next Tab or Shift+Tab.
A refresh restores focus to the same control by row key.
The browser keeps each pending save by key while the form leaves the window.
The shared table tracks the selected Show chip on both pages.
The address and refresh retain the selected Show view.
Review submissions retain the Type, Show and Owner chips and the search words.
Standard Send, List Send and Review Send to the List owner use the same owner check.
Send uses an active parent when the owner has wrapped.
A recipient chosen in the dialog gets no parent: Send refuses an unavailable chosen recipient.
If a named local document cannot be read, Send reports the reason and leaves the request free for an edit.
Send checks native ID allocation and reads the folder registry before it saves a request binding or an image.
The page owner dialog lists the evidence under **Sent with your words**.
The server starts a screenshot when the dialog opens with **Include a screenshot** selected.
The browser copies the live document before it opens New item.
The copy keeps open rows, open windows, loaded text, form values, canvas pixels, scroll positions, and the focus ring.
The copy omits page scripts and the New item window.
The server renders the copy in Firefox at the same viewport size and theme.
The console address supplies the base for relative asset paths.
The server restores scroll positions and focus after layout.
The browser compresses the copy with gzip.
The screenshot uses a maximum of 5 MiB of compressed data and 32 MiB of decompressed HTML.
If the copy exceeds a limit or fails, Send keeps the page data and visible text.
In this case, Send includes the draft capture key and `defer_capture: null` if you selected a screenshot and it has space.
The draft keeps one copy of the snapshot while editing or sending.
Closing the draft or confirming a filing releases the browser snapshot and its page context.
If a filing leaves edits in the dialog, the next draft captures fresh page data and a fresh snapshot.
Closing the draft aborts the preview upload and polling. The browser asks the server to discard the unfiled capture by key.
Expiry removes an unfiled capture if the discard request reaches the server before it reserves the key.
A retry after closing uses the saved capture key and viewport.
The dialog keeps **Send** available while it takes the screenshot.
If you select a screenshot and it fits, the preview determines what Send includes.
For a ready preview, Send uses only the capture key for the screenshot.
For a pending or failed preview, Send keeps the page data and includes the prepared copy and its capture key.
After a failed preview, the server tries again for the saved item.
The item shows the picture or the reason that this attempt failed.
If you press Send while the browser still compresses the copy of the page, the words go first.
The words give the capture key in `X-Save-Page-Copy`. The last picture in the batch is the screenshot.
The outbox keeps the compressed copy in IndexedDB.
It sends the copy to the server and reads the image. It repeats both steps after a lost connection, a 5xx reply or a change of page.
A failed image gets one more try.
If the page closes before the copy is complete, or the server refuses the copy, the outbox sends an empty picture.
The browser marks the empty picture with `X-No-Page-Copy` only if it has no copy.
The server records the arrival of the page copy in the picture batch before Firefox starts.
It keeps the key so each attempt can find the items that still need the picture.
If Firefox fails, each item shows the reason under **Attachments**, even if the page closes.
An empty picture without `X-No-Page-Copy` keeps that reason.
The item keeps its reason during a retry. A new failure replaces the reason. A stored picture removes it.
Only the outbox sends the picture to the item.
If a picture arrives during an attempt, a later failure of that attempt does not affect that item.
The worker can report a queue timeout even after the preview expires.
After a restart, the server resumes unfinished copies that have not expired.
The receipt survives a restart and the expiry of the preview.
At the picture alert time, the server checks the batch for a missing last picture and a missing page copy.
The alert stays the same.
If the browser sent no copy, the item shows this text under **Attachments**.

> There is no screenshot of the page that you sent this from. Your browser did not send a copy of the page.

Each item that needs the same missing page copy shows the message.
A late page copy removes the message from all those items.
A late picture removes the message only from its item.
The server keeps the result after a restart.
A Question from New item shows the screenshot and pasted pictures under **Attachments**.
If the screenshot fails, the Question shows the same message there.
A late screenshot replaces the message, even when the agent receives the screenshot in a separate message.
Without pictures or a failure reason, the Question has no **Attachments** section.
If the server cannot read the saved submission, it logs the item number and shows the Question without **Attachments**.
If the Review copy lacks a picture, the server reads the current Question for that picture.
When Send includes `defer_capture`, the server saves the capture intent with the native item.
It links the List draft to that item.
The capture key belongs to the browser draft, even when The List saves a different request ID.
The private capture store retains the snapshot until Firefox finishes or the capture expires.
After a restart, it resumes a pending snapshot from that store.
Firefox makes the picture with a new profile folder in the normal temporary folder (`capture_profile.py`).
Firefox waits for its profile writes. A busy disk can delay the picture past the 15-second limit.
If the server links the capture to an item, the item shows the saved failure reason under **Attachments**.
The server removes the folder after each picture. The server and Firefox hold a lock on it.
The next picture removes a folder that a stopped server left in the temporary folder, but only when no program holds its lock.
When a picture fails, the server log names the reason and the time used. The line holds no page address and no page text.
If the screenshot is already attached, the server can restore a missing lookup from the native item.
The item retains its page data if the screenshot is unavailable.
An invalid snapshot, source address, or viewport makes the screenshot unavailable.
An address for a different page also makes the screenshot unavailable.
Send rejects an invalid capture key or a key that belongs to another draft or item.
The server attaches the screenshot when the capture finishes, even if you leave the page.
A saved capture remains available after the preview expires.
The server retries a failed attachment and keeps one screenshot on the item.
After a lost response for a pending capture, Send retries the original payload, draft ID and capture key.
The dialog keeps any edits for a new Send.
Review refreshes the saved row.
The List refreshes its records after the save.
Both pages keep the address and focus while an open item holds edits.
The open row keeps its place on the screen.
Select the preview to open the image at full size.
Send saves the item with the evidence shown in the dialog.
If the native write fails, the server discards the staged evidence.
The server holds the preview for the retry.
If Cancel discards the preview during filing, the server releases it when filing ends.
The draft stays available for edits after a failed Send.
Send publishes the saved item before it confirms success.
Send confirms message delivery before it reports success.
Screenshot capture can continue after the response.
A retry with the same request ID resumes publication and delivery of the saved item.
If the content matches, the retry returns the saved item.
If the content changed or the screenshot cannot be verified, the dialog shows the List number or title and keeps the edits.
The next Send uses a new request ID.
When Back restores an open dialog, the dialog takes a new screenshot if the box is checked.
Changing the type keeps the same capture.
The server keeps the capture key and preview in its private store until they expire or the dialog discards them.
After a restart, the dialog can request an unfinished preview with the same key and a fresh token.
If the preview expires, the dialog keeps the draft and shows the placeholder while it takes a new screenshot.
If the first Send fails because the preview expires, the checkbox stays available.
Select **Send** again to use the new screenshot or page data.
Send requests a reload if a legacy request for a checked Bug lacks both a capture key and a filed match.
A retry can recover the filed item after a restart.
For a synchronous screenshot, the server uses the capture digest to verify a retry.
It replaces the old screenshot when the checkbox is selected.
Clear **Include a screenshot** to omit the image.
A Bug includes structured page sections and visible text from when the dialog opens.
`new_item.max_page_rows` sets the visible row limit. It ships at 48.
Other types include the same page data when Send requests a pending screenshot or the screenshot is unavailable.
The Review card shows this evidence under **Page data**.
A Bug also includes the page title, address, filters, and render time.
The **Address** row shows one line with an ellipsis when the address is too long.
The cell tooltip and the Send request contain the full address.
The dialog shows Error lines and Script errors when the page has errors.

The `new_item.*` keys and `page_capture.max_active` in `config/review_links.conf` set the New item limits.
`new_item.max_capture_bytes` limits each gzip snapshot to 5 MiB by default.
`new_item.max_capture_document_bytes` limits each decoded snapshot to 32 MiB by default.
A new Send uses the live values.
Request reads, saved items, restart recovery and attachment use the upper bound of the selected key's limit line.
A machine key uses its value for these checks if it has an open whole-number limit or no whole-number limit line.
If a limit is unusable, Send gets a 503 response and the dialog keeps the draft.
The console unavailable view omits the owner controls and the dialog.

Review and Accounts reuse gzip bytes for an unchanged page with its current owner control.
A New item dialog is 700 px wide when space permits and keeps a 16 px margin on narrow screens.
**Type** shows seven icons in alphabetical order at the left with 8 px gaps.
Each type name appears in a tooltip on hover and keyboard focus.
The type name is also the accessible name for its radio button.
A Bug with a screenshot also includes the viewport.
A new draft selects the page's default assignee when one is available.
**Where it goes** shows one arrow from **You** to the assignment.
**Change** opens the assignee menu at the end of the route.
**None** is first, followed by the page role when there is one.
Press **Enter** to apply the focused choice and close the assignee menu.
**Other studio personnel** opens a chip list of the available studio personnel in alphabetical order.
The page role chip starts selected when there is a page role.
The chip list scrolls the selected chip into view when it opens.
When the list changes size, it scrolls the focused chip into view.
If no chip has focus, the list scrolls the selected chip into view.
Select a chip to set the assignee and return to the route.
The menu and the chip list close when focus leaves them.
Press **Escape** or select **Change** again to close the open choices and return focus to **Change**.
The open choices follow **Change** when the dialog moves.
The choices check the available space again when the assignment row changes size.
The choices open above **Change** if there is more room above and they cannot fit below.
Scroll the menu or chip list to reach any choices that do not fit.
Select **None** to send the item to the producer without an assignee.
The route ends with **bob assigns it** when bob is the producer.
The route has no sentence below it.
A Bug or Enhancement shows **Mockup** below the route, with **Mockup first** selected and **No mockup**.
With **Mockup first**, the hint says **You get a picture on the Mockups page before any build.**
The window files for nate and adds the mockup choice to the filed words and notices.
`/new_item` adds **Mockup first** to nate's Bug or Enhancement unless his words say "no mockup".
The command records a staff requester's name on the List. It adds no **Mockup first** line for that requester.
An agent session with no staff row must use an explicit nate relay to file for nate.
The command checks the previous draft scope and the native session before it creates a draft under the fixed staff ID.
The text box has room for at least three lines.
When the window shows **Mockup**, the text box stays below it.
In a short window, the body scrolls as one area.
**Cancel** and **Send** stay at the bottom of the window.
The screenshot thumbnail is 104 pixels high, so the whole window fits a 1440 by 900 browser window without a scroll.
Before you choose a producer, the route ends with **The producer assigns it**.
The producer notice says **You assign it.**
The producer and assignee notices show the List number or the title.
The reply command keeps the native key so the answer reaches the correct record.
One New item message asks for a short summary title, with the exact `the_list.py update --title` command.
If nate chose a showrunner or a unit as the assignee, that assignee gets this request. If not, the producer gets it.
When an agent filed its own words, the producer gets it.
The command has `--source` when the List producer gets the request.
This holds for the New item window and `/new_item`.
A Bug or Enhancement title starts with "Fix:" and a verb, and states the result wanted. Other types use plain words.
A Scheduled item gets no request: its instruction is its title.
Changing the producer keeps **None** selected.
The browser keeps the assignee choice in the submitted draft for each repeated Send.
**Undo** restores the assignee choice.
**Send** closes the New item dialog at once.
The user can work on the page while the **Undo** toast shows.
The toast fades during the Undo time for every send.
If the reply includes a List number, the same toast shows the number and any owner and producer names.
The receipt starts a new fade at full opacity. Each line adds three seconds to the fade.
The server sends the notice even if it cannot read the receipt.
The server already has the Send during the Undo time.
**Undo** in this time files nothing. It reopens the dialog with the same type, recipient, words, images and page capture.
After this time, the page says "Too late to undo", and the server files the item.
A Send that the server does not confirm goes again by itself with the same draft ID. The server saves one item for each draft ID.
The first wait is 1 s. Each next wait is twice as long, up to `new_item.max_resend_wait_seconds` in `config/review_links.conf`.
The page also sends again at once when the network returns or when the user returns to the page.
If the server cannot write the item, it keeps the Send and tries again. The window stays closed.
If the page loses the server or its result, the window opens again with the words. It shows **Sending…** and no error.
**Cancel** is off from **Send** until the Send has its answer. During the repeated Sends, **Close** and Escape only hide the window.
The page continues to send, and the server files one item.
After a reload, the page sends each stored draft again without the window.
Only the first Send of a draft offers **Undo**, unless the reply to that Send was lost.
A refusal of the fields opens the window with its reason, and the user can edit the draft.
A screenshot that expired opens the window with the choice to take a new one or to send without it.
When New item opens with a submitted draft, it checks the filing receipt for that request ID.
The check only reads the receipt.
If a receipt exists, the dialog clears the submitted draft and opens with empty words.
If the check cannot confirm filing, the dialog keeps the submitted fields and sends the original request again by itself.
Review refreshes when Send succeeds and opens the new item if it matches the current filters.
Review tells you when the current filters hide the new item.
A save conflict shows its reason and preserves the current filters.
The Type, Show and Owner chip rows wrap at phone width.
If a refresh hides the focused Owner chip, focus moves to the selected Owner chip.
All types that wait on the user have the state Open.
The Open view shows only Open records.
Legacy For you Show values select Open.
The records keep their actions and their totals in /next and footer counts.
`ReviewItem.for_you` keeps its name for automation callers and selects Open records outside Later times.
The text filter matches the ID and title with the fuzzy rule of the Studio filter.
The address retains the filters, sort and open item.
An address with only `item` selects All and clears the filters.
The default order uses the existing urgency levels and age.
Questions use a violet circle-help icon.
Responses use a gold inbox icon and a gold card border.
Standalone change cards use a blue diff icon.
Investigations use a teal microscope icon.
Proposals use a pink lamp icon.
Efficiencies use a lime zap icon.
The HTTP server retains one `ReviewSnapshot` with the records, index and shell.
The worker records file timestamps and timestamps for directories it scans before each read.
Files such as the console's news record do not trigger a build when they share a source's parent directory.
On Linux, one inotify reader watches directories for the Review worker. The Studio worker watches no files.
Each worker tracks its own readers for `page_reader_minutes` (5 minutes) after the last read.
Review pages, cards, indexes, versions and links count as Review reads.
Attachment and image requests use the retained snapshot without recording a reader or waiting for a source check.
This includes image requests from page captures.
Studio loads, refreshes, reads and cards count for both workers because Studio shows Review records.
This includes a Studio Question card on the Review route.
A browser save marks a Review reader when it ends, even if it fails. It marks no Studio reader.
A POST with `X-Console-Agent: 1` comes from a tool of an agent, such as `new_item.py`. It is not a save and marks no reader.
A POST without this header is a save.
News requests count for Review only.
Startup, menu counts, scheduled log reads, automatic replays and server work count for neither worker.

With no reader, the Review worker waits until `page_idle_build_minutes` (15 minutes) after its last build started.
It keeps source events without checking source stamps or scanning sources during the wait.
At the deadline it checks for changes and retries failed builds.
A change can cause one build, including a List handoff update.
The worker still files a Bug for an unreadable record.
Without a change or failure, the worker keeps the current result.
Startup builds, explicit invalidations and builds that a read needs start at once.
Both workers check the configuration stamp before they reuse the settings.

Three background repairs keep the List index, the refusal answer index and the Mockups answer files correct.
The server checks for work every five seconds. A repair runs at once in these cases:

- A folder that the repair reads changed after its last run started.
- The last run left work, such as an unreadable record or an answer that waits for its next delivery attempt.
- `page_idle_build_minutes` passed after the last complete run.

A new, replaced or removed file changes its folder. A file changed in place does not, so the full check after `page_idle_build_minutes` finds it.

With a reader, a source event wakes the Review worker to check stamps. A queue overflow also wakes it.
The reader watches each symbolic link on a source path, including paths to missing targets.
The worker uses `source_link_scan_entries` in `review_links.conf` to limit a shared scan for symbolic links.
If a directory exceeds the limit, the worker checks each source individually.
An active worker checks stamps every 30 seconds when all its directory watches work.
With a reader and no watch, Review checks stamps every half second.
With a reader, the Review worker retries a failed build on the half-second timer.
An explicit request for a full build stays pending until the worker publishes the full snapshot.
One missing ancestor confirms that its missing descendants still have no stamp.
If the ancestor appears or its check fails, the worker checks those descendants in the same pass.
The inputs include each change image folder, the reply proof folder, the configuration files and each document's `.git` entry.
A moved timestamp starts a build only when a read can change (List 1104).
A moved folder with the same entry names and inodes reads the same, so the worker keeps the snapshot with the new timestamp.
A moved Git ref reads the same when the commits that it adds or drops do not change the document.
Another moved Git input runs the history read again, and a changed result starts a build.
When only List handoff inputs change, the worker reads the handoff index and its List records.
The worker compares those links with the last read and applies the shared handoff rules to affected Review cards.
It keeps the other Review records and their assets. It prepares the same index and version as a full build.
The timing line includes `list handoffs` for this update.
A change to another source requires a full build.
If a List handoff read fails with a reader, the worker starts a full build immediately.
Without a reader, it runs the full build at the next idle deadline.
A complete update replaces the current snapshot.
Requests retain the current snapshot during an update.
The server starts recovery before the snapshot worker.
The live service requests the initial Review build at startup.
Creating a console manifest after server construction does not start a Review build.
The same guard tracks and skips each source or record that fails during a build.
A notice names each skipped source or record.
An invalid efficiency mark or Later time leaves the other entries available.
The snapshot converts offset-free times to the user's time zone before it sorts records.
A card with invalid display data opens with an error.
The worker checks a changed path on its next pass.
If a shared read fails, the worker keeps the current snapshot.
The worker logs the failure once until a build succeeds.
After a quiet period, each news request waits up to 10 seconds for the same Review check.
Before the first snapshot, only one news request at a time waits. The other requests continue at once.
The wait ends when the check succeeds or fails.
The server waits before it takes the List, staff or news locks.
After that check, news requests use the kept snapshot immediately, even after a save.
Each card form carries the record revision.
The revision includes the complete retained record and the card assets.
A Question prerequisite resolves to a Review key during sorting.
A Change with an unreadable delivery record produces a notice and stays out of the snapshot.
A Review save reads the selected record and its sources.
An Efficiency save checks the ledger in the production document retained for its row.
An unreadable Proposal prerequisite leaves its relationship empty in both the snapshot and the save.
The save checks the revision under the store's write lock.
An exact Question save requires a revision check.
The server returns HTTP 409 if the record is missing or its revision differs from the form revision.
The browser refreshes the index and shows a conflict reason above the table.
The refresh keeps the selected filters.
The reason stays visible if the refresh removes the card.
After a save, the server reads and publishes the saved record if it can.
The server updates the matching numbered Question when it publishes an answer.
The saved link can then open the closed Question without a full build.
For a Question answer, the source check accounts for the files that the server read during publication.
This includes the Question, List handoff index and exchange receipt.
A change to another entry in the same folder still triggers a check.
If publication fails, the server retains the current snapshot and requests a full rebuild.
The store write determines success, so the server returns HTTP 200 and runs delivery after either publication result.
A close command or an answer from nate that closes a question gives Works to each active linked change without a verdict.
A withdrawal leaves the verdicts unchanged.
Feedback that closes a Question records no verdict. Its linked changes stay open for nate to check.
The change log shows `nate` for a page answer and `nate, recorded by <agent name>` for an answer that an agent records.
If a verdict or cleanup fails, the writer reports the cause and continues with the next change.
A Change verdict uses the current staff assignment to select the production and the recipients.
The server writes the cleanup intent and prepares the verdict file before feature-log closeout.
The server cleans the Change scratch folders after the Review response and before delivery.
On restart, the server reads each cleanup intent and checks its saved verdict.
The server releases the list and delivery locks before it cleans the scratch folders.
An unreadable Change list produces one recovery notice. Recovery continues with the other lists and intents.
The delivery message includes the cleanup result and warnings.
A message uses retained fields if a staff read fails after a verdict.
The server retries a delivery claim that fails before sending.
A rebuild that started before the save must retry.
The live console writes one journal line for each worker rebuild (List 1104).
The line gives the rebuild count, the seconds, the CPU seconds of the rebuild thread and the cause.
The line of the first rebuild also gives the seconds of each large step, in order (`start_steps.py`).
The cause gives `asked` or the count of moved sources and the first moved path.
An idle build adds `no reader` and the configured period to the same line.

The browser filters, sorts and counts the index without a request.
It mounts at most ninety viewport and margin summaries, plus one distant row with focus.
It removes distant rows and retains the open key and form draft.
The draft records edits during a pending save and retains them if the save fails.
A card requests its body by key only when it opens (`review.html?body=<key>`).
The snapshot supplies the body, form, log and image reference.
The body uses the time zone from the snapshot.
A change to the time zone changes the snapshot version.
A proposal body includes its issue text without front matter.
An item fragment selects its summary before any body request.
An efficiency card shows its ledger line.

Legacy Questions in Review offer Answer and Send feedback in the closing group.
A Response shows the original Question, the owner's latest answer, its time and the log.
**Got it** sends Your words to the owner as feedback and closes the native Question.
With an empty field, **Got it** marks the Question read and closes it.
**Ask a follow-up** sends Your words to the same owner with a new wait for the same key.
The Your words placeholder explains what each button does.
When Undo is enabled, the Response stays visible until the follow-up Undo toast appears.
The Question waits for that reply, then returns as a Response with the same key.
Both actions retain the current filters.

#### Reply waits for New item

A native Question, Proposal, Investigation or Bug has no answer password.
`review_submission` stores the request ID and the revision of the current wait. A follow-up starts a new revision.
Review makes an exchange ID from the request ID and the revision (`reply_proofs.wait_exchange_id`).
The exchange ID names one wait, so a late delivery record cannot change a newer wait.
New delivery records store the submission key and the exchange ID.

An old wait has the SHA-256 hash of its reply code in `review-reply-proofs/` in the showrunner state folder.
Its exchange ID comes from this hash, so an old delivery record and an old command still find the wait.
An answer command with a reply code uses the hash only to find the wait that it names.
An old `reply-token.key` file has no use. The server does not serve a file with that name.

Send uses the transport result even if the server cannot save the delivery failure.
The dialog shows the error and keeps the draft for another Send.
A retry after the wait ends returns the existing item without sending another message.

Both `/new_item` and the New item window send the reply command to the owner of the record through Review delivery. If the owner has no place on the route of the New item, the first agent of the route gets it. The assignee gets a copy, also with the command.
The CLI and browser return the filing receipt. The answer command is not private: each agent of the route can run it.
A Question, Proposal, Investigation or Bug on the List has the `the_list.py answer` command.
A New item with no List item has the `change_page.py answer-question` command with its full key.
An answer command of another record type refuses a New item. The refusal names the command that can answer it.
The two commands use one check: an agent on the route of the New item can answer, and the first answer stays.
The saved author is the agent that ran the command, not the owner of the item. No command needs a token.
The command finds its agent from the session ID in its environment (`CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID`) and the staff row of that session.
Nothing proves that this session ID is true. An agent can set the session ID of an agent on the route. The answer then has that agent as its author. The `the_list.py answer` command for a List question has the same limit.
The answer command cannot save an answer in the name of nate. nate sends a New item on the page or with `/new_item`. An agent can also file one for nate with `--for-nate`.
After a follow-up, that command also has `--question <id>-2`, with the number of the wait.
A reply code or no `--question` value in an earlier command only tells which wait the command names. The code gives no permission.
A command that names an answered wait saves nothing.
The command reaches the machine of the item over SSH with the session of its caller.
The Mac uses its staff copy first. When the caller cannot answer with that copy, the Mac reads the staff record of natedev one time.
A refusal prints the reason, the words of the answer and the command that works, with the machine of the request.
When a Bug, a Proposal or an Investigation has its answer but the write to its List item fails, the command prints that and exits 1. The same command again finishes the write and saves no second answer.
When the result of a forward is not known, the output also has the words and the command. This applies to each item.

Run `scripts/lib/py scripts/review_links/new_item.py resend-reply I45` to send a waiting item's reply command again.
Use the native item ID or the full submission key. For a List item, the command sends to the first agent of the route. For an item without a List item, it sends to the owner of the record, or to the first agent of the route if the owner has no place on it.
The command makes no change to the item or its wait.
The command refuses unknown items and items that no longer wait for a reply.

Run `scripts/lib/py -m scripts.review_links.review_submissions move-reply-proofs --dry-run` to preview the move.
The preview starts with three lines.

1. The number of notes and legacy fields to move.
2. The number of those notes with uncommitted changes or without a tracked Git path.
3. The number of those notes that are open items.

The preview then prints one path per production backup that Git does not recognize as a repository.
The preview validates the same byte changes as the move.
The preview takes the writer locks that already exist.
It reads a note without its lock when the lock file is absent.
The move takes all writer locks and checks each note again.
A wrap saves a legacy proof under the transfer locks before it publishes the destination note without proof fields.
The server finishes interrupted transfers before it moves legacy proofs.
The move holds the same transfer lock as wrap through the pending transfer check and the scan.
The server checks note headers and reads the full record for each note with a legacy proof field.
The move uses the Issue reader for Questions and Proposals.
It uses the numbered record reader for Investigations and Bugs.
The move scans the vaults in `staff.producer_folder_root` and `issue_score.vault_root`.
It also scans the native state stores, the stores in the local folder registry, and both archive layouts.
For local production documents, the move uses the same store lookup as the Question reader.
This lookup finds current stores and former stores in Git history and production backups.
The lookup skips document and backup history when the production document's folder is absent.
When Git reports no repository, the lookup skips history for that Git query.
Each process keeps in memory the folders that it found in the Git history of a document (`record_store.py`).
It also saves them in `<showrunner state>/counts/folder-history/`, so that a new process does not read the full history again (List 1128).
- One file holds the folders, the ref tips and the stamps of the other Git inputs, for example the configuration, for one document, set of refs and Git environment.
- The Git environment is the real path of the `git` program, `HOME`, `XDG_CONFIG_HOME` and all `GIT_` variables except `GIT_EDITOR`, `GIT_PAGER` and `GIT_SEQUENCE_EDITOR`. Thus sessions with another `PATH` or `GIT_EDITOR` use the same file.
- A new process uses the file only when these stamps are the same and no added or dropped commit changes the document. Otherwise it reads the Git history.
- A merge commit does not count as a change, because the log shows no diff for it.
- A new or removed worktree is a change of the refs. A change below `refs/replace` always makes it read the Git history.
- A missing, damaged or old file, or saved tips that Git does not know, also makes it read the Git history. A failed save gives no error.
- It saves the file only after a read of the Git history. A saved file with old ref tips stays as it is.
- Limit: when a new ref shows a commit that changed the document before a rename, the check looks only for the new name and does not find that commit.
- The setting `record_store.history_cache_entries` limits the histories in memory and also the files. A save removes the oldest files.
- A history without ref tips, for example of a checkout's HEAD only, is not saved. A read of a production backup is saved only when the caller tracks its sources.

A discovery read error stops the move and reports the input path.
For a restored store outside these locations, run this command with its root.

```sh
scripts/lib/py -m scripts.review_links.review_submissions move-reply-proofs --root <folder>
```

Add `--dry-run` to preview the move without writing files or creating folders. Only the saved folder histories can change.
The move skips source notes that vanish during discovery or a read.
The move requests remote staff records only to resolve an unknown legacy Question owner.
The server moves legacy proofs under the record writers' locks.
The first start of the live server on natedev does the move before it binds its socket.
A complete move saves the fact that no legacy proof is left to move in `review-reply-proofs-moved.json` in the showrunner state folder.
The fact names the version of the move, the scanned vaults and the start time of the scan.
The saved time is one second before the scan, because the kernel can set the change time of a file some milliseconds late.
A move that skips a production backup saves no fact. The command above also saves no fact.
A start with a fact for the same version and vaults reads no note before it binds its socket.
A missing, damaged or different fact, or a saved time in the future, makes the start do the move first.
After a start with a fact, the `Reply proof check` thread looks at the notes without the transfer lock (`ReviewLinksServer.check_reply_proofs`).
It opens only the notes whose change time (`st_ctime`) is not older than the saved time.
A note that a copy, `rsync` or `git checkout` brings back gets a new change time, also when it keeps its old modification time.
A complete check that finds no legacy proof saves its own start time, so the next check opens few notes.
A folder that moves into a store on the same disk keeps the change times of its notes, so the check does not open them.
The same applies to a folder with old notes that becomes a store, and to a note that changed while the system clock was wrong.
To move the proofs of such notes, run the command above.
If the check finds a legacy proof, for example in a note from a backup, it removes the fact and does the move.
In a List stop, it removes the fact and leaves the move for the next start.
The move of a moved record family keeps the old note intact, so the proof fields can stay in that note.
The next check does not open the note again, because its change time is older than the saved time.
During this move, each other user of the transfer lock waits:
- a wrap;
- a save of a Later time;
- a clear of a Later time when `review-later.json` exists, for example with a verdict;
- a join of change review lists.

If the check or its move fails, the server prints one `review-links reply proof check:` line and continues without the fact.
A production backup that Git does not recognize also fails the check.
The next start then does the move before it binds its socket.
A server close ends the check at the next note and keeps the fact with its earlier time.
The close waits for the search for the stores and for a move that started, up to the shutdown time limit.
Before rewriting a note, the move saves the entire original note under `review-reply-proof-backups` in the showrunner state folder.
Each run uses a time-stamped folder with mode `0700` outside the vault and Git.
The backup mirrors the note's absolute path inside that folder.
Keep the backup until the director approves its removal.
The move saves the proof and reads it back before it removes the legacy fields.
It retains the original note bytes except for the removed fields and their JSON separators.
It parses the planned rewrite again and checks the remaining values before it writes the note.
It verifies the saved note against that rewrite.
The move refuses duplicate proof containers, duplicate nested submissions, and duplicate proof members.
It leaves a refused note unchanged and reports its path.
The preview reports each refused path and exits with a failure status if any note is refused.
The preview checks conflicts against saved proofs and proofs from earlier notes in the same run.
Discovery checks the header for a proof container on a Question, Proposal, Investigation, or Bug.
The move refuses a malformed container if it contains a legacy proof field name.
The preview and the move check the backup location and the existing journal before scanning notes.
Both check pending legacy transfers and the numbered record metadata that a rewrite uses.
The report reads `review-reply-proof-backups/rewrites.jsonl` in the showrunner state folder.
The journal has mode `0600`.
Before each rewrite, the move appends the note path and field names and syncs the journal.
After the scan, the move appends each skipped backup path as a `skipped_backup` entry.
The journal keeps one entry per skipped backup path.
Before scanning notes, the move discards an incomplete last line from the journal.
The move syncs the journal and its folder before it uses existing entries.
A restart reuses entries for notes that still need the rewrite.
The proof store keeps a verifier for each legacy raw token.
A failed move before the socket stops the server before it can serve requests.
Run the move before serving notes that still hold proof fields.
Each server that handles old reply waits or staff question requests needs the proof store for the records it serves.

#### Other Review actions

Standalone change cards offer Works and Does not work in the closing group.
Ask showrunner to check, Ask question and Send feedback transfer the change to the showrunner.
Investigations offer Mark read and Send feedback in that group.
Proposals and efficiencies offer Approve, Decline and Send feedback in that group.
A plan backlog proposal has no issue to hold an answer, so it offers only Later; the user answers it in chat.
Cards with actions offer Ask question in the return group and **Later** in its own group.
A question card has no Later; the user answers it at once (List 2412).
The menu has three presets.

1. **1 hour** adds `later_soon_minutes` to the current time. The label follows the setting.
2. **Tomorrow** uses `later_morning` on the next day in the user zone.
3. **Next week** uses the next `later_week_day` at `later_week_time` in the user zone.

**Tomorrow** shows its time on the right.
**Next week** shows its weekday and time, such as `Mon 09:00`.
A preset click calculates the deadline and hides the item at once.
**Pick a date…** shows a calendar and a time field in the same menu.
Review Later and List Park share the date and time picker in `record_table.py`.
The shared menu and picker use the width of their contents up to the viewport limit.
Later presets and date Save send words from the box to the record owner.
Mark read on an Investigation or Bug sends words from the box to the record owner.
If delivery fails, the card keeps the words and offers **Retry**.
The retry sends the saved message. The server also retries pending messages at startup.
Mark read saves the delivery key in the native log with the state change.
If the receipt is missing, Retry and startup recovery confirm the save with that request's delivery key.
Recovery clears an unsaved Mark read delivery after it checks the native log.
A new press can then save Mark read and send the words.
If the box contains newer words, **Retry** keeps the card open and leaves those words in the box.
The calendar keeps a valid future Later draft when it opens, including a draft restored after a refresh.
Otherwise, it opens on tomorrow in the user zone, with `later_morning` as its time.
The month header has previous and next buttons.
The grid starts on Sunday, marks today with a ring, and fills the selected day with the accent color.
Past days are dimmed and disabled.
A summary shows the resolved time beside **Save**.
In this calendar, a skipped wall time advances by the daylight saving gap.
The compact schedule controls refuse a skipped time.
A repeated wall time uses the earlier instant.
The presets use the same conversion.
**Save** is disabled unless that time is in the future.
In the calendar, the arrow keys move one day or one week, including across months.
Tab moves from the selected day to **Time** and **Save**.
The **Time** field uses 24-hour `HH:MM` in every locale.
It accepts `9:00`, `0900`, and `09:00`.
It shows `09:00` when focus leaves the field.
The suggestion list in **Time** starts at the next time step in the user zone.
The default step is 15 minutes.
The list shows future times for today and all times for a future date.
Open the list with the arrow button or an Up or Down key.
Use Up and Down to move through the suggestions.
While the list is open, Escape closes it. Enter accepts the highlighted suggestion; with none highlighted, Enter closes the list.
With the list closed, Enter saves the time and Escape closes the picker.
An invalid time uses the error color and disables **Save**.
The summary beside a disabled **Save** gives the reason.
Select **Save** to submit the chosen time.
Escape closes the menu from a preset or the calendar.
The hidden `later` field keeps the wall time for the draft.
The page converts that time to UTC for the request.
The arrow keys, Home and End move between items, Enter picks one and Escape closes the menu.
A click outside the control or a move of focus outside the control closes the menu.
While the menu is open, a refresh checks only the script version.
The server stores the preset time in the user zone.
List and Review refuse a new save if the deadline has passed.
A List retry can still return the result of an earlier save.
Waiting cards for questions, investigations, proposals and efficiencies retain their Open actions.
Unowned questions retain only Later.
Waiting cards for these types keep their state and counts until the user acts.
A replacement question on a linked investigation, bug, proposal or efficiency cancels the previous request on that card.
The List keeps the earlier words. Review shows the current question as the waiting reason.
Recovery skips a cancelled request. The owner cannot answer it.
On unlinked cards, the record and the owner's production log retain the superseded wait.
Questions archive the old followup before the new action saves.
A standalone Review change keeps its editable words box while a question waits.
The card keeps Works, Does not work and Send feedback.
Feedback leaves the question open. A saved verdict ends the wait.
Review hides Ask question until the answer arrives.
The server refuses a second question and preserves the first request and its delivery state.
The selected Changes route shows the reason from the shared check when the change is Done or with the showrunner.
Unlinked investigations close or replace their open request.
Proposals replace their review mark; efficiencies also clear a deferred ledger state.
The primary button comes first.
The shared sender handles all five types, including retries, owner alerts and startup recovery.
Startup recovery and owner alerts skip a delivery file that does not hold one JSON object. They print the file name and continue with the next file.
Send feedback sends the words to the owner.
It finishes the item for questions, investigations, proposals and efficiencies.
It transfers a change to the showrunner until the showrunner records what they did.
The Review log stores feedback with its request ID.
The Review card shows feedback in its log.
It matches a log entry with a request ID by that ID.
For a legacy entry without a request ID, the card matches the feedback text on the same row.
The card uses the delivery record when no log entry matches.
An older change with only the showrunner's reply in its log shows both the feedback and the reply.
If a delivery slot write fails, a retry of the same Send keeps its ID and uses the existing log entry.
Ask question sends the words to the owner.
A question from Open moves the item to Waiting. Linked cards use the List conversation for this state.
An answer without a filed List item returns the Review item to Open.
An answer with a filed List item returns to that item.
For linked cards, owners use `the_list.py answer L<number> --keeper <keeper> --question <id> --text "<answer>"`.
For earlier requests and unlinked cards, owners use `change_page.py answer-question --item <Review key> --question <id> --text "<answer>"`.
For a change, this command and its `--production` form refuse an agent that has no part in the change. The refusal gives the words back. The saved author is the agent that ran the command. See "These agents can answer a question on a change" in `docs/as-built/the-list.md`.
The Console text check runs before the answer is saved.

For native replies, the model reads the draft outside the delivery lock.
For scoped replies, the model reads the draft outside the recipient and record locks.
The writer checks the selected record again under the locks before it saves the reply.
Questions and investigations use the check in their own writers.
A failed draft leaves the question open and returns each rule and quote to the writer.
The review log records the reason if the model is unavailable.
Each new request supplies a question ID to identify the pending exchange.
The existing question ID rule refuses a reply to a superseded exchange.
`update_registration.py reply` and `investigation.py answer` apply this rule before they save a native answer.
A native answer without the current question ID cannot replace a newer Review question.
`change_review.py verdict` refuses a verdict while a change is Waiting for an answer.
These commands retain the existing refusal text and exit 1.

Item 1021: an answer that makes a new List item names it.
1. Each staff answer command takes `--new-item L<n>`: `the_list.py answer`, `change_page.py answer-question`, `update_registration.py reply`, `images.py answer` and `investigation.py answer`.
2. The option checks that item L<n> exists and adds the line `New item: L<n>` to the answer text. The line goes with the answer into every store and every filed copy.
3. An answer whose text says "new item" or "new List item" with no such line is refused: "This answer names a new item. Add --new-item L<number>." The console names "New item window", "New item button" and similar do not count.
4. The List shows the line under the answer as "New item: #<n> <title>", a link that opens the item card.
5. The new item shows "From question: #<n> <question> · answered by <name>, <time>" under its description, a link back to the item that holds the question. `the_list.folder_links` finds that answer from the folder index, which rereads only changed rows.
6. `scripts/production/new_item_answer.py` holds the shared check.
Each showrunner check uses its delivery attempt as the validation ID.
Initial and recovered messages include `change_review.py verdict --validation <id>` with the complete answer command.
The native verdict command refuses a missing, old or completed validation ID under the same rule.
Every request message includes the complete answer command.
Later keeps the saved state.
An unread answer takes priority over an active Later time in Review, the counts and `/next`.
An answer keeps the saved Later time.
Mark read returns the item to Later if the time is still active.
Saving Later also marks the answer read.
A legacy Question reply can lack an Answer event.
Each new native reply saves its Answer event position with the exchange.
A Change row with an empty Verdict can still show in Open after it moves to Reviewed.
A validation answer stays in Open, the status counts and `/next` until Mark read.
The change also stays in Validating until the handoff ends.
The shared reader ignores any old Later time on a Validating change.
`<SHOWRUNNER_STATE_DIR>/review-later.json` stores one ISO timestamp for each stable Review key across all five types.
The shared reader applies that timestamp without copying the item or its state.
When wrap moves a Bug or Investigation, it moves the Later timestamp to the new owner key.
The queue and status counts compare and order Later deadlines by epoch time.
The status cache watches that file and expires at the first pending Later time.
The item returns after that time without a new action.
Every action keeps its time, actor and words in the existing record log.
Closed question records retain the user's words without the answer replay archive's 48-hour limit.
Ask showrunner to check transfers the next action to the showrunner.
A successful check moves the change to Done without a notice.
A fault returns the change to Open.
A saved answer or feedback action also returns the change to Open.
After a save, the page shows its result.
A change with the showrunner appears in All as soon as the page reads the saved request.
The page does not open another card automatically.
The shared status component refreshes the page every `page_refresh_seconds`, initially 15 seconds.
Refresh keeps the open item and its draft, including the Assign choice.
The open row keeps its place on the screen when new text or log entries appear above it.
Its log keeps the first visible entry at the same place.
If the assignee becomes unavailable, Assign keeps the choice and shows “not available”.
Approve refuses an unavailable assignee.
Select another option to approve.
Approved and declined proposals become Done in the shared reader.

Approve and Decline make a proposal or an efficiency Done at once.
Approve sends the words through the shared sender.
For a proposal assigned to a unit director, one save records the approval and the Review log.
The approval records the unit director, their parent showrunner, and the user as approver.
The unit director receives a confirmation.
For other proposal approvals, the message includes the `proposal_issue.py approve` command.
The showrunner chooses the unit when they run the proposal command.
For an efficiency, the command is `candidates.py outcome E<n> accepted`.
The saved answer and log show the selected name as “approved, assigned to <name>”.
A proposal Decline stores the declined answer, as `proposal_issue.py decline-answer` does.
Its message asks the owner to close the issue with `/close_issue`.
An efficiency Decline writes `candidates.py outcome E<n> declined` on the ledger line.
If the box contains text, Decline sends those words to the record owner.
A proposal keeps its page log in the `review_log` front matter list and its page mark in `review_state`.
An efficiency keeps them in `<ledger stem>.review.json` beside the ledger.
That file is keyed by the `E<n>` id and holds only the log and the mark, never a copy of the ledger line.

### Efficiencies and proposals on the List

`scripts/review_links/decision_items.py move efficiency` and `move proposal` count what moves and write nothing.
`move <kind> --write` files each ledger line or proposal that has no List item as a List item.
An efficiency item gets the tag `efficiency`; a proposal item gets no tag (item 941).
The item holds an Efficiency or Proposal report with the Review key, so the Review page shows no card for it.
An open record becomes a New item with no ETA; a closed record becomes a Closed item that names its outcome.
Each run also adds the `efficiency` tag to each efficiency item that an earlier move filed without it.
Each run also closes the open List item of each record closed without an approval.
A rerun files only the records that still have no item.
The item has the standard item buttons and no Approve or Decline.
While the record is open, a close of the item records the decline.
After an efficiency item closes, the command writes `declined` to the ledger and records the decline in the Review log.
A proposal close records `declined` with the closing words.
While the record is open, a new owner of the item records Approve with the owner's name in the Review log.
A proposal assigned to a unit director is approved for that unit, as Approve on the Review card does.
An approved record keeps its item open, and a later close keeps the approval.
The `candidates.py outcome` command also closes the efficiency item when it records a final outcome such as `accepted`.
A proposal closed in another way, such as `/close_issue`, keeps its item open until the next move run.
The ledger line or the proposal issue stays the record and its outcome.
An unlinked card has the mark `waiting` after Ask question. A linked card reads the wait from the List.
Approve or Send feedback sets the mark to `done`.

### Accounts page

Hana console, Accounts (`/console/accounts.html`) shows the accounts board.
The console lists it as **Accounts**, with the Lucide `users` icon.

The page loads **Role profiles** between **Roles** and **Models** from `?view=move-data`.
The address `?view=move-form` shows the same form.
Select a role with members to show or hide their names.
The tab keeps open roles across refreshes.
If the read fails, the card shows a warning and keeps any previous rows.
The next successful read clears the warning.
Each live worker name includes the parent name, for example `gomez/impl`.
If two members have the same display name, the page shows their full staff paths.
Document jobs keep their saved profiles.

1. Select **Move** beside a member.
2. Select a model and effort of Claude or Codex.
3. Select an account with capacity. In the current program, you can also select **Keep current account**.
4. Select **Save** to move the live member immediately.

With a Codex model, a live worker can use only the workers account.
A worker that runs on Codex can also keep its current account.
The window shows each of these choices only if that account has capacity for the selected model.
**Remove** stays available for a worker with its own profile.
With **Now**, **Save** closes the window at once, and the row shows **Moving** with no buttons.
The server answers `200` and does the move on its own thread (`profile_move_runs.py`).
The browser keeps the press and repeats it until the server answers. A repeat of the same press gives the first move, also after its end.
`?view=move-data` gives the last move of each row in `moves`, so a reload shows the same state.
A second press for a row starts no second move.
During a move the page refreshes every `accounts_move_refresh_seconds`.
At the end the row shows the new profile and its **Override** mark.
If the move fails, the row shows **Not moved:** and the reason.
For **Remove**, the words are **Removing** and **Not removed:**. Click the reason to open the window with the saved choices.
The text goes away when a different move changes the row.
A move of all test workers shows these words beside the **Next** button of the workers.
After a move with **Now**, the row shows **Pending:** and the reason while the controller has no final result.
**Pending:** has the warning color. **Not moved:** and **Not removed:** have the error color.
The row shows the short reason of the result if the result has one. If not, it shows the full reason without the prefix `accounts:` or `next:`.
The reason in the row starts with a capital and ends with a period. An account name or a command keeps its small letters.
For a session on the other machine, the reply has the short reason in a separate field.
The row shows a maximum of three lines. A longer text ends with "…".
If two or more sessions of a move have a reason, the row shows their number, for example **Pending: 2 sessions wait.**
Point to the reason to see the full text. The command line output always has the full text.
Click the reason to repeat the same move. A timed move that is pending shows only **Pending**.
For one session, the reason goes away in each of these cases:

- The saved receipt has a final result.
- The session has a newer receipt.
- The row shows a profile or an account that is not the target.
  It is also not the value at the first page read after the move became pending. For **Remove**, only the account counts.

While the browser repeats the press, the row shows **Moving**. A server that stops answers 503, and the next server gets the request.
The server sends a fault to the `save-faults` duty only for an error that is not a refusal. A good move closes the fault.
The page service does not restart for new code while a move runs. A stop of the service ends the move.
The row then shows **Pending** if the controller has the request, or the old values.
A scheduled save closes the window at once, and the row shows **Saving**.
The browser keeps the save and repeats it until the server answers. The row shows **Saving** during this time.
The browser also keeps and repeats **Cancel move**, **Clear** in **Earlier moves**, and **Save** of a group's next move.
It also keeps and repeats a **Now** move of a group, **Stop move**, **Move back** and **Move <unit> again**.
If one of these actions or **Clear** of a group's next move fails, the 409 reply has `"fault": true`. The page then sends one report to the `save-faults` duty.
A refusal has no `fault` and sends no report.
For these actions, **Clear** and a group save, the server knows a repeat by its request ID. It keeps that mark for `save.result_keep_days` (30 days).
A new Accounts page shows a save that still waits.
If a different page gets the refusal, the next Accounts page shows it one time.
If the server refuses the save, the row shows **Not moved:** and the reason. Click it to open the window with the saved choices.
Select **Remove** to restore the role default.
A later group move replaces the account pin.
A role default change keeps each member’s own profile.
**Move** on a role row changes the role default, names each session that restarts and offers the three times.
The role row shows **Moving**, then the new default, or **Not moved:** and the reason.
It shows **Pending:** and the reason while a session of the role did not confirm its restart.
On the pilot registry, a role move changes only test members.
Test members keep both model families and the timing choices.

The **GitHub access** card shows one line per machine that needs attention.
Each refresh uses the saved check time for each machine.
On the natedev page, the natedev check is late after 15 minutes.
Each other check is late after three intervals of `github_unlock_remote_read_minutes` in `config/accounts.conf`.
The timer uses the configured interval only for a current unlock.
Otherwise, it uses the shorter of five minutes and the configured interval.
A late check shows its age in muted text. The warm-up instruction appears only for a current locked check.
A current check near the end of access shows the end time and days left.
The page has no Problems part. **Steps for you**, after the Accounts table, lists only `StatusReading.hand_steps`.
These are the steps that only nate does: a login, a sign-in, a home or an account note. With none, the part is not on the page.
The fault watch in `scripts/accounts/account_faults.py` sends alert 75 to the `account-faults` duty holder.
A group move that does not start or does not finish is not in this watch. It sends alert 82 to the `move-faults` duty holder.
The first alert requires a continuous fault for `fault_bug.after_minutes` minutes.
If the usage service is busy, refuses the read, or the read fails, the watch also requires a later failed attempt.
A read in progress keeps the hold but does not confirm another failure.
The watch sends the first alert on the first pass that meets both conditions.
Other faults and usage failures without an attempt time require only the hold.
If the fault clears before the first alert, the watch sends no message.
The **Moves** card appears above Accounts during a move and after it ends.
The card shows running moves first, then finished moves in order from newest to oldest.
Each running move lists the waiting, stopping and starting sessions by name below its bar.
Each finished move shows its end time and a countdown in minutes and seconds.
The browser removes each move `accounts_moves_shown_after_end_minutes` after its end and removes the empty card.
The default is 1 minute. A value of 0 shows only running moves.
For older records, the page uses the last result time.
The heading has a **Moves** button with the Lucide `arrow-right-left` icon, after the owner name and before New item, as on the Builds page.
The button opens the **Moves** dialog with the **Earlier moves** table, or "No earlier moves." when no batch has ended.
An **Active faults** button with the Lucide `bug` icon follows Moves.
Its dialog lists the faults from the last read, oldest first.
Each row shows the fault, machine, first read, last read, count, and alert status.
The alert status shows the last send time, the end of the hold, or a pending alert.
The note shows the current duty holder's staff name. It reports when the duty has no holder.
With no fault, the dialog shows "No active faults." The dialog reads only `account_faults.active()`.
A page refresh replaces the Moves history and the faults body apart from the view.
The card and dialog use the member states from `MoveProgress` in `scripts/accounts/moves.py`.
The progress files are in `~/.local/state/accounts/move-progress/`.
The page uses the Accounts session read and later move results to resolve any known running session before it renders counts and rows.
The running count includes members that started on the target and members whose session already ran there.
It does not include a worker that the move kept stopped on the target of the row. The worker is paused or exited, or it has no work. The card and the dialog show `<worker> moved.` for each one, and the line stays until its record goes away.
The count line and bar show only states with members.
Each member counts as **starting** after its stop is confirmed, even while other members stop.
Each confirmed start on the target counts as **running**.
**Elsewhere** counts a session that kept its account or started on a different destination.
It also counts a worker that a later move kept stopped on a different account.
The time estimate uses the same size and color as the count text.
The card names the check of the session tabs while it holds a row and if the wait ends without a start.
The page reads every `accounts_move_refresh_seconds` while a move runs.
When a request fails before any member moves, the card shows **did not move** for the request. It has no member count or bar.
**Earlier moves** includes every ended batch and any interrupted batch.
Each row ends with a **Clear** button, and **Clear all** is above the table. A running move has no Clear.
A clear removes the rows at once, with no confirm question, and posts `clear_moves=<batch id|all>`.
The server removes the batch files on natedev, so the clear stays after a reload on each machine.
A failed clear shows its reason above the table, and the next refresh shows the rows again.
Each refresh updates the card and the dialog, also while the dialog is open.
The page preserves the open state of the details for units that need attention.
The writer records the batch end in its final write.
Each attention row shows the unit, its status, and the result time.
A unit that failed to stop shows **Not moved.** The row gives the known cause.
The row names the account if the session runs there or nate stopped the move before it stopped this session.
A unit that stopped but failed to start shows **Did not start.** If the cause is unknown, the row shows **The session did not become ready.**
A running unit with a recorded unconfirmed resume message stays in the running count and shows **Runs. The resume message is not confirmed.**
A pending resume message shows this warning only if the record has an end mark or the writer is dead.
Each retry uses its own writer and end mark, even when another retry ends first.
An eligible failed move offers **Move <unit> again**.
The Accounts POST accepts one failed member from one saved batch.
The server starts the standard hand move command in a detached process.
The retry record names the original batch. The page shows the latest attempt for each member in that batch.
Clear removes the linked retries. A running retry keeps its original batch open. Clear names the retry when it refuses the request.
The command handles the row lock, queue and wait limit.
The attention row gives one of these details when it applies.

- `Another move is in progress.`
- `<unit> has no saved session.`
- `Another task held its row.`
- `The move ended before it reached this row.`

A move whose process ended without a result shows each unfinished member as failed with the move-ended text.
A held member counts as running when its staff row names the target. A Codex worker also needs a start after the refusal.
A paused or exited worker does not count as running then. The card and the dialog show `<worker> moved.` for it, unless the page finds its session on the target.
The page can recover a failed Claude result after the writer marks the batch ended.
It can also recover the result when it proves the writer process is gone.
The page checks that the same process generation runs the session in the full destination folder.
For other failures it saves a plain `moved` result with the recorded duration.

The progress record keeps the diagnostic for the move.
The server logs one diagnostic line to stderr when it refuses a retry or fails to start it.
The browser accepts a retry only when the HTTP response succeeds and its state is `saved`.
A malformed retry or any other refusal shows `The retry did not start. Try again.`
If the server stopped during the retry, the page shows the reason of the 409 reply.
The browser repeats a retry with the same request ID after a lost reply. The server starts one hand move for it.
A second press starts another hand move.
A hand move to the account the member already uses reports "already on" and stops no process.
The server keeps the last good page, its completion time, its render times, and its data revision under one lock.
The first request waits for a child process to render the page.
The live server prepares one child at startup and loads one replacement after each render.
The server owns the child across cache replacements.
The private probe measured 58 MiB of resident memory (RSS) and 44 MiB of proportional memory (PSS) for one idle child.
One program load used 0.47 seconds of CPU time.
Test servers and the List fixture start a child on demand.

The child has three states.

1. **Loading.** The child imports the code for `accounts_page.py`. A request can use the child during this step.
2. **Ready.** The child signals readiness and waits for one request. It then reads the current data, writes one page and exits.
3. **Gone.** The request starts a new child on demand.

Before the ready signal, the child also imports `shutdown_record` for move retries.
This import loads the staff, unit, build log, build path, Git exclusion and lock modules.
After the request, the child runs Bash once for each distinct model command, input text and environment.
The child uses the same result for repeated calls on that page.
After a complete write, the child flushes stdout and stderr and calls `os._exit(0)` to skip Python cleanup.
A render or output error follows the normal Python exit path.

The child compares the modification times and sizes of its loaded source files before it reads the page data.
A changed or unreadable file makes the server use a fresh child within the same deadline.
The render time excludes the work that the child completed before the request.
The child exits without a page if its input pipe closes before a request.
A server restart closes the pipes and the new server reaps the previous children.
The server kills and reaps a child that exceeds the deadline.
The child reads status in a separate process so its stderr capture cannot include the server's request log.
A temporary file stores the prepared child's diagnostics.
If the child exits before it signals readiness, the server starts a fresh child within the same deadline.

The server records the data revision before it starts each render.
The revision includes metadata for the usage store, the model registry and each move progress record.
File absence is a revision.
A request returns the kept page at once if its revision matches the data and its age is at most `page_refresh_seconds`.
It starts a background render if no render is in progress.
A request for an older page can share an active render if its revision still matches the store when the render ends.
A request for a changed store uses the first render that starts after it reads the store revision.
Requests can share that render and use its result if the store changes again during the render.
The next request checks the store revision again.
The server reads `page_refresh_seconds` from `config/review_links.conf` when it checks the page age.
If the server cannot read this setting, it returns the last good page with a read error.
It returns 503 if it has no good page.
Only requests start renders.
`accounts_page_seconds` in `config/review_links.conf` limits each render.
A failed or late first render gives 503 with **The Accounts page is not available.**
A failed render keeps the last good page and writes one line to stderr.
Failed renders add no render time.
A cached Accounts response carries its render failure to the status line.

The Logins card appears before Accounts. When Moves is present, it appears after Moves.
On natedev, it lists reported login ends in date order, with one row per account.
Each row shows the account, machine, login end, and `/login` action.
A row clears when its stored end changes.
The card uses account colors and formats dates in the user's zone.
`login_card.error_days` and `login_card.warning_days` set the color limits.
The card uses the timer's selector for the next sitting or safety request.
The card shows **Login requests unavailable.** if it cannot read the reminder state.
The card is hidden when no reported date remains or when the page runs on the Mac.

The Accounts table has two swatch columns without a heading.
The account swatch column is between **account** and **left**.
Hover over an account name or give it keyboard focus to open the Console tooltip.
The tooltip shows the email from the login record.
Select **Copy** to copy the email. The button shows a check and **Copied** after a successful copy.
The tooltip stays open when it has focus and the pointer moves to a different account.
A refresh keeps the open tooltip and the Copy result when the account and login stay the same.
When the record has no usable email, the tooltip shows **No email in the login record** without a **Copy** button.
**left** shows the weekly percent left with one decimal place (List 605).
The readings are whole numbers. Between two readings, **left** estimates usage from the calculated rate and the time since the last change.
**left** uses the calculated rate even when **used / hour** shows a dash.
It subtracts at most 0.9, so it never shows the next whole reading early, and the next reading corrects it by less than one point.
With no rate or no current reading, the cell shows the whole reading, such as `60.0%`. The **left** sort uses the shown value.
**Fable left** follows **left** and shows the weekly Fable percent for Claude accounts.
It uses the same estimate as **left**, with a rate from saved Fable readings that share the current reading's reset time.
It shows one decimal place when the reset time is known and the current window gives a rate.
Otherwise, it shows the cached whole percent, such as `42%`.
The sort and move dialog use the shown percent.
It is empty for Codex accounts. It shows a dash for a Claude account when the cache has no current Fable window.
The cell is dim, at 40% opacity, when the account's weekly **left** is `accounts_fable_dim_left_percent` or less (List 1055).
The key is in `config/review_links.conf` and starts at 1. The dim cell's title names the limit.
Both quota columns use the percentage they show to select the color (List 2571).
They show red below `accounts_quota_urgent_percent` and yellow from that value through `accounts_quota_warning_percent`.
Above the warning value, the color blends from yellow to green.
Green starts at 25% or one percentage point above the warning value, whichever is greater, up to 100%.
If the warning value is 100%, the yellow band includes 100%.
The move editor uses the same bands for the shown percentages and shows the blend range in yellow.
If the thresholds are unavailable, the percentages use the default text color.
The light theme uses a darker green so the blend colors have at least 4.5:1 contrast against the card.
The role swatch column is between **role** and **next**.
At desktop widths, the Accounts card can extend to the right of the main column.
The **role** and **credits** cells can wrap to keep **enabled** visible.
On a phone, the table scrolls inside the card.
The **empty at** forecast uses the measured weekly quota to select its color.
**used / hour** and **empty at** show dashes on an idle account.
The values return when a reading is in or after the start second of the earliest session still running on the account.
If the latest role change in the lookback is a departure, **used / hour** needs two distinct checks after the departure.
The page shows a dash until those checks show use.
Standalone Codex processes count when the page can verify their process and account.
Loaded Codex daemon threads count as running. If the daemon gives no load time, the page uses the first live observation.
An unreadable daemon response preserves the recorded start. A successful response removes the start when the thread is absent.
The page counts sessions in all Codex homes for the same login.
After **next**, **weekly reset** shows the weekly reset time.
A running account uses green. This includes a Claude account with an unassigned session.
Claude accounts with weekly quota left use green. Codex accounts use green when current quota or enabled credits permit work.
The color ignores Codex quota and credit readings from the future or older than the configured age limit.
For exhausted accounts with no running session, the reset color uses a scale from green to orange.
The reading time is the start of the scale.
The scale ends at the furthest future reset among accounts with no role and 0% quota in the current weekly window.
A Codex weekly reading sets the end only if its age is zero through `usage_stale_minutes`.
The page uses one status snapshot for the scale and the row colors.
At one quarter of this time span, the color uses 50% orange.
The orange weight changes linearly on each side of that point.
A reset at or after the end of the scale uses 100% orange.
When no account sets the end, future exhausted resets use 100% orange.
An expired reset for an exhausted account uses the default text color.
The reset colors keep at least 4.5:1 contrast in both themes.
**resets** shows the reset count from the Codex account note or a dash when the count is missing.
Claude accounts show a dash in **resets**.
Select a named header or press Enter to sort.
The dot and swatch headers have no sort control.
The arrow sits before a right-aligned label and after a left-aligned label.
On desktop, **enabled** reserves space for its arrow inside the column.
The other arrows use the column gap without adding to the table width.
The column gap and arrow scale with the root font size.
The viewer's sort choice stays through refreshes.
The Models card below the accounts table uses the same sort controls.
The card shows one row per model and effort, including workers whose pair comes from launch arguments (List 2408).
Its role headings use the same colors as role labels in the Accounts table.
It stores the viewer's sort choice separately and starts in model order.
The card shows the model ID and its swatch at the start of each consecutive group of that model.
The model ID and swatch use the theme ink color when no model color is set.
The two tables have the same total.
Each total tooltip lists one name per session, including sessions with the same name.
A worker, a designer and a reviewer show the unit or showrunner that runs them before their name, for example `gomez/impl` (List 574).
The **not running** tooltip of the Roles card names them the same way.
The designer and reviewer tooltips remain available for verified counts when the Claude session registry is unreadable.
The Tokens card below Models shows the renewal steps of each token in a closed `details` element.
Each `details` element carries its token key in `data-token`.
Before a refresh replaces the view, `keepOpenSteps()` opens the fresh steps of each token that the viewer opened.
A refresh also keeps focus on the same summary or command in a token's steps.
A swatch shows for each board span with a `color_key`.
An account has one when `config/statusline.conf` has a valid `account.<label>` color.
The units, showrunners and workers roles use `role.unit-director`, `role.showrunner` and `role.worker`.
The colored words carry `data-color-text` with the same key.
One click opens the picker: a saturation and brightness area, a hue slider, a large color box, a hex field, and Try, Save, and Cancel.
The popup uses the console theme and stays inside the viewport.
Try paints every swatch and word of that key without a request.
Cancel or Escape restores the saved color.
While the popup is open or a save is pending, the status shows Paused and a refresh checks only the script version.
Save closes the popup at once and posts `key` and a lowercase `#rrggbb` value to `/console/accounts.html` as form data.
Saves of one key publish in order; saves of different keys run at the same time.
The server accepts configured `account.` keys, configured keys in `ROLE_COLOR_KEYS`, and valid `model.<id>` keys.
Save can add a missing model color to `config/statusline.conf` for a full ID in the model catalog.
A key that ends in a known host name is a host override.
Save refuses a model ID with that suffix.
The settings journal lets the Mac keep an accepted color during a pull after the model leaves the catalog.
It runs this checkout's `scripts/lib/tune.py` through `scripts/lib/py` to save the value.
The tune command records the user's Save action, makes the value live and puts its row on the waiting list for main.
Success clears the kept page and refreshes the board when no save is pending.
A refused request returns 400 with its reason.
Another tune failure returns 503 with tune's last stderr line.
A failed save restores the prior color and shows `<name>: <reason>` in the status line.

The `next` column follows the role color swatch.
A selected Claude group shows its first target in bold text with the target account color.
A reset entry adds a muted **at reset** after the target. Its hover text gives the reset time in the user's zone.
The same control serves units, showrunners, and producers.
An empty group shows gray `none`.
Its arrow button opens the move menu with a click, Enter, or Space.
The move button leaves the sort order as it was.
The button exposes its menu state through ARIA attributes.
A selected Codex workers line shows its first target, or gray `auto`, without a button.
The `auto` title explains that Codex workers move between Codex accounts by themselves.
While that line shows `auto`, each spare Codex account line also shows `auto`.
Two or more Codex lines with `auto` are the codex pair.
Each pair row has the `auto-pair` class, so its tint moves with the row in every sort.
`background.codex-pair` in `config/statusline.conf` sets the tint: a color name or `#RRGGBB`, drawn at 12% over the card.
An absent or invalid value gives no tint.
When two pair rows are next to each other, the row line between them is hidden.
In a pair row, `auto` takes focus and shows a tooltip on hover and focus.
The tooltip reads, for example, **codex1 and codex2 alternate when available. codex2 is working right now. We are in working workers mode.**
It reads **No account has availability.** only when every pair account has a known 0% left.
Otherwise it names the selected workers account. An unknown percent makes no claim.
The mode is **self-actualizing** while `quota_state.no_worker_mode()` is on, and **working workers** otherwise.
The mode and the quota are separate facts.
Other lines show a gray Lucide minus icon; the total cell stays empty.
An unavailable queue shows gray `unavailable`; selected Claude groups retain their buttons.
The page uses the first queued entry for each group from the status read.
The arrow opens the **Next move of <group>** dialog.
The **Move to** radio group lists the other Claude accounts in board order.
Each account shows its weekly percent left in an **all models** column and a **Fable** column.
The columns show positive balances below 1% with a decimal or as less than 0.1%.
An unknown Fable percent shows `—`.
The **When** radio group has three choices:
1. **now**;
2. **when <target> resets**, with the reset time in the user's zone;
3. **<source> has N % left of** all models or Fable.
The first queued entry supplies the target and its percent and measure, or its reset time.
A saved reset entry shows the reset choice checked with the saved time, until that time passes.
Otherwise the reset choice shows the target's next weekly reset from the status read.
A target with no future reset turns off the reset choice and shows **<target> has no known reset time.** below it.
A typed percent, or a click on the percent or its measure, checks the percent choice.
**No next move** turns off the When choices.
The percent choice uses `move.next_percent` from `config/accounts.conf` if the group has no next move or has a saved reset move.
The editor selects **Fable** if the group launches Fable. Other groups start with **all models**.
An unreadable queue shows **The next moves cannot be read now.**
The dialog disables **Save** and the choices in that case.
Editing a field changes only the form.
Tab stays inside the dialog. Cancel and Escape discard edits and return focus to the arrow.
The page pauses refresh while the dialog is open.
The note above the buttons names only what Save does with the selected choices, and changes with them:
1. **Save moves the <group> to <target> now.**
2. **Save moves the <group> to <target> when <target> resets.**
3. **Save moves the <group> to <target> when <source> has N% left of all models** (or **Fable**).
4. With **No next move**: **Save removes the next move.**
**Save** with the percent choice sets the first entry to the selected target, percent, and measure.
The dialog checks the percent range from 0 to 100.
An invalid percent keeps the dialog open and shows **The settings were not saved. Try again.**
**Save** with the reset choice sets the first entry to move to the target when its weekly quota resets.
A reset time that has passed gets **The reset time has passed. Reload the page.**
**Save** with **No next move** removes the first entry and keeps later entries.
**Save** with **now** starts the CLI hand move in a detached process with the selected account as its target.
The dialog disables **Save** for **now** when the target has 0% left for all models or for a model family the role uses.
The red note names the target, the role, and the quota window that has 0% left.
The check uses the director launch resolver for the showrunners and units.
The check uses the producer restart resolver for the producers.
The server checks the current stored quota and model registry before it accepts **now**.
If that check refuses the request, the hint shows the refusal and **Save** stays disabled for that target and timing.
The reset and percent choices stay available under their usual rules.
The POST returns when the launcher accepts the request.
The detached command claims the move before it changes the selected account.
On the Mac, the detached command checks the local quota before it requests approval.
After it claims the group, the authority checks quota again before it writes or reuses the selection.
The Moves card shows the console origin and reports a refusal if another move is active.
When a short task such as the quota check holds the claim, the card shows **Waits for the quota check to end.** until the move starts.
The **now** choice leaves the next-move log unchanged.
A failure shows a short message in the dialog and keeps the edits.
A lost reply is not a failure. The browser repeats the request until the server answers.
Success closes the dialog and refreshes the board.
The percent choice sends `group`, `to`, `percent`, and `measure`.
The reset choice sends `group`, `to`, and `reset`, an ISO 8601 time. Clear sends `group` and `clear`.
The **now** choice sends `group` and `move_now` and requires the console origin.
The POST logs the exact cause of a dialog action failure. The dialog uses its own messages.

The Roles table columns are role, swatch, **busy, last 24 h**, account, next, busy, idle and total.
The selected account appears first for each role and shows its own counts.
Other accounts with sessions appear directly below it, ordered by descending total and then by account label.
These rows show their own counts and `none` in the next column.
They leave the role, swatch and busy line cells empty.
The table sorts each role as a group.
The busy, idle and total columns sort by the sum across all accounts for the role.
The other columns sort by the first row.
The summary row includes counts from all accounts.
When workers have no capacity (`quota_state.no_worker_mode()`), the workers row shows 0 busy, 0 idle and 0 total (List 1057).
Its account cell shows `no capacity`, its next cell shows `—`, and it has no account rows below it.
The summary row then leaves out the workers counts, so leftover Codex processes are not counted.
An unassigned role with one observed account keeps its count tooltip.
The busy line column has no sort control.
The first row of each role draws its busy history from `role_activity.read()` as an inline SVG line in the role color.
The page reads the samples once for each render, at the reading's check time.
The x axis is the 24-hour window. The y axis scales to the largest count of that role in the window, at least 1.
The line has one point for each pixel column at most: 288 columns of 5 minutes each.
Each point sits at the end of its column and keeps the largest count in it, so peaks stay.
A sample without the role breaks the line into separate segments; a lone point shows as a dot.
Two samples more than `role_activity.SAMPLE_GAP` (10 minutes) apart also break the line.
Under the line, the hours in the user's zone show as numbers every 3 hours and as small ticks between them.
With no samples, the cell shows only the base line and the hour marks.
The summary row has an empty cell in this column.
The Roles table has no paused or exited column.
A Lucide `triangle-alert` icon in `--warning` follows an account's total when it has paused or exited sessions of the role.
The icon takes focus and shows a tooltip on hover and focus, for example **2 not running: 1 paused (tile), 1 exited (fix2)**.
The icon is an image named **not running**.
The names come from local sessions. A peer count without names shows `names unknown` for the rest.
The summary total shows one icon for all roles.
Each tooltip target (the icon and the pair `auto`) has `data-tip` and `aria-describedby`.
`aria-describedby` points to a hidden element next to the target that holds the tooltip text.
A refresh keeps the focus and the open tooltip on the same target id.
A fixed slot after each total keeps the totals aligned when no icon shows.
The Roles table has a `next` column after **account**.
It shows the same target, `none`, `auto` or `unavailable` as text, without a button.
A role with no selected account shows a dash.
A failed move shows `<group>: <reason>` in the status line.
Codex workers keep their own moves; the menu shows no Codex account.

- The table comes from `accounts.status_board()`: the board columns, rows, total row and tones.
- The problems follow the table.
- The page reads the stored usage only, as `accounts.py status --stored` does.

On the Mac, the page shows the data of the Mac:

- **left** uses the newest valid weekly reading for the same login from the Mac usage store or the shared account note.
  No Mac job reads account use. Only a command that you type can save a Mac reading.
- **used / hour** and **empty at** show a dash. The rate reads `~/.local/state/agent-notes/readings.jsonl`, and only the natedev notes job writes readings to that file.
- Each **next** cell shows `unavailable`, with the title **First targets require the role-map host.** Natedev owns the role map.
- The Roles and Models counts are local, as on natedev. With no Claude session on the Mac, they show 0.

The page reads its color tokens and base type from `console_theme.py`, and its main column and title from `page_frame.STYLE`.
It refreshes every 15 seconds through `page_refresh_seconds` while the page is visible.
It also refreshes when the console shows it again and when the tab becomes visible.
Review, Mockups and Accounts use the same refresh helper in `page_frame.py`.

The shared status line shows the last server render time.
The render value's hover text shows the median of at most 10 successful renders.

### List records in the Studio

The Studio shows the numbered List records.

Select a List row to load and expand its detail below the summary.
The Studio sends only summaries in the table HTML.
The row expands with a loading line while the browser requests the detail.
The row and the linked item overlay use the same single-item read.
If a read fails or takes too long, the loading line stays, and the page asks again until the item opens or the user closes it.
The page keeps the last 20 details that it read. It shows a kept detail at once and replaces it when the current detail arrives.
The replacement keeps the focus and the unsent text.
A 404 reply ends the read and shows “The item is unavailable.”
A linked Review card that arrives incomplete follows the same rule: its loading line stays, and the page reads it again.
The open row keeps its element and detail when a refresh has the same detail revision.
A refresh requests detail for an open item when its card revision changes.
Its focus, draft and text selection stay.
The List measures the open row before and after an update or a save result, then scrolls by the difference.
If the frozen top grows during refresh, a visible row moves below it after the picture tabs or the status line change.
At a scroll limit, it adds space to keep the row in place.

### The Studio item overlay on other pages

A page outside the Studio shows one List item in the Studio item overlay (List 2626).
`page_frame.STUDIO_CARD_HOST` adds the `studioCard` host to the page. The Builds page has it.
- `studioCard.prepare()` loads the Studio in a hidden full-page frame. Call it when a list of items opens.
- `studioCard.open(key, returnTo)` shows the item for the List key `<keeper>/L<number>`.
- `studioCard.release()` removes the frame.
In the frame, the Studio hides its page and shows only the item overlay (`data-list-card-only`).
The hidden List table takes no layout, so the overlay opens without a style pass over the whole List.
The item is editable exactly as in the Studio overlay, because it is the same code.
Esc or Close closes the item, and focus goes back to `returnTo`.
A page that has the host has no copy of the overlay markup, style or script.
The List keeps the open row in place while another row changes height during an animation.
It reserves space below the list before a row shrinks near the bottom.
User scrolling ends the correction and removes the extra space.
Scroll input at a limit can release the space above the list without changing the scroll position.
Closing the row removes the extra space.
A filter that hides the row closes it.
If the row closes with an action result, the page notice keeps the result until the row opens again or a new action starts.
The footer gets fresh counts from the other pages on each refresh.
The List discards a result if a newer snapshot has replaced its source.
The open row's log scrolls in its own area.
The log starts closed under the buttons (List 1084).
Select **Log N** to open or close the log.
Studio and Mockups share the fold in `scripts/review_links/page_frame.py`.
The open log is at most `list_log_max_height_rem` tall, which each render reads.
A refresh or a save that replaces the item keeps an open log open.
A refresh, a save result, a sort or a filter change keeps the log's first visible entry at the same place.
Opening a List item leaves its unread state unchanged.
After a lost Park or Close reply, The List reads the current row state.
A confirmed Park or Close collapses the row.
An unconfirmed action keeps the row expanded.
If the current state is unavailable, the row shows the last confirmed state.
If a refresh removes an open item, its row closes.

`/console/studio.html` reads the numbered List records when it renders.
The live console keeps rendered pages and their gzip copies for up to 8 queries (`studio_cache.py`).
This limit includes the start query, which stays in the cache.
When the cache is full, a new query removes the eligible query with the oldest read.
The query limit protects active renders and each refresh query for one request timeout after its last refresh.
The cache can exceed the query limit while these protections apply.
When a render ends, the cache drops eligible queries until it reaches the limit or only protected queries remain.
A later read of the dropped query renders a new page.
Each render has an ETag in the HTML and the response headers.
The first refresh reads a full page and retains its rows and ETag for later refreshes.
An unchanged refresh sends that ETag and receives `304 Not Modified` with an empty body.
Studio keeps the displayed rows and their data time.
The initial Studio document carries the request time, median build time and render count in its status line.
For full refreshes, deltas and 304 responses, the browser reads these values from the `X-Studio-Render` header.
These values leave the cached body, ETag and delta unchanged.
The successful read keeps the status live.
Studio refreshes the counts from other pages and retries eligible Closed rows.
The cache also keeps the preceding render of each query, including queries with filters.
For a Studio refresh with that ETag and `X-Studio-Delta: 1`, the server sends a JSON delta with the new ETag.
The delta includes changed and added rows, removed keys, and the new order if it changed.
It also includes the list markup outside the rows, including the status, filters, counts, and top band.
The comparison ignores the random title request and its signature.
Studio builds the new list from the delta and the retained rows, then applies it through the full refresh path.
The server sends the full page if the delta is unavailable or the request has no eligible ETag.
Requests for a delivery still read the full response.
Studio reads individual item details with the `detail=1` query.
The server keeps the details of the last 32 opened items in `item_details.py` and `linked_review_reads.py`.
With `copy=1`, the server sends a kept detail without a render, a Review build or a lock, and marks it with `X-Detail-Copy: 1`.
The page then reads the current detail without `copy=1`. The `X-Detail-Revision` header tells it if the text is different.
The server sends no kept detail that can miss a save of the user or a held Sequence unlink.
Each sent detail has new form values, so saves from two devices never count as one save.
A press on an old detail passes the same checks as a press on a current detail.
The cursor stays in the words field and in the field of "Question to you" when the current detail arrives.
The row and the linked card show the same words in "Question to you" while the user types.
In the Sequence section, the shown detail stays while the cursor is in the add box or the custom wait, or while the "Starts" menu is open.
The page shows the new detail as soon as the user finishes. This applies to an old detail, an open row and a linked card.
A new Sequence section keeps the open add box with its words and its cursor, and the text of a refusal.
The add box stays in its step. If the step completes, the stack opens to show it.
The frame then scrolls to keep the box at its place on the screen, as far as the frame can scroll.
If the step is gone, the add box opens in the last step.
A linked card that opens as a copy of the open row starts with a closed, empty add box.
If no kept detail is available, the read follows the `202` rule below.
A detail that takes more than one second writes one line to the server log, with its source: kept copy, kept records, disk or still reading.
The line also gives the load of the machine.
After a read that finds the item, the line gives the seconds and the CPU seconds of each step, in order (`item_details.py`).
The other lines have no steps. A step with little CPU time waited.
A high CPU time of the other threads shows that the read possibly waited for them. "Before the read" is the time until the read starts. If the read starts again, this time includes the earlier read, and the line gives only the steps of the last read.
"After the read" is the time from the end of the read to this line. For a request that continues a read, it can include the time until the browser asks again.
A short request that continues a slow read also writes this line.
A read gets the kept page while these inputs stay the same.
- Studio checks the stamps of the files and folders that the render reads.
  For the state root, Studio compares the names of owners with List folders. It ignores temporary files in the root.
- Studio checks every staff row because names and aliases can conflict.
  It ignores the worker role, session home, delivery receipts, delivery settlements and pending deliveries.
- Studio checks the user zone, the saved theme and the holds for Sequence unlinks.
- Studio checks the Review copies and inline question targets that the render used.
  A new copy for a missing link also causes a build. Changes to unrelated Review cards leave the page current.
A Python audit hook records the file stamps on the render thread.
Studio starts no source check at or after the refresh deadline.
A check that starts before the deadline can still accept the page after the deadline.
Studio can skip the source checks if the render started at or after both the read start and the last completed save.
If the page also shows the saved inputs, Studio accepts it.
In all other cases, Studio accepts the page if its inputs and sources are current.
A save that leaves them unchanged requires no new render.

The live server sets the refresh deadline at half of `page_request_timeout_seconds`. Delivery checks use the same deadline.
The other half allows time for a check already in progress.
The browser sends `X-Studio-Refresh: new` with its first request. Only a request with this header has the deadline.
When the wait ends, the server can return an empty `202` with `Cache-Control: no-store` and the delivery headers.
A client without the header, such as curl, waits for the complete page and gets no `202`.
The shared render continues. The browser returns the `X-Studio-Refresh` of the reply on each retry.
This header identifies the server cache and the original start time on its monotonic clock.
A malformed time, a nonfinite time, a future time or a different server starts a new read.
Any later render can serve the read, even after the cache replaces the query slot.
The slot keeps the last render failure for reads that began before or at that render start.
A new read can try again. A successful render clears the failure.

The browser waits for a pressed button before it applies the delivery headers.
A timer gives the browser control before each retry. Each request has its own timeout.
The browser checks visibility and request ownership again after the timer.
A hidden page, a save or a newer refresh stops retries.
The browser keeps the rows, draft, focus, scroll position and version until it can apply a new version.
A real request failure uses the usual error status.

A page load does not wait for a render that only brings news from the files.
- It gets the kept page at once. A changed Review copy does not make it wait.
- The server marks this page with `data-studio-old`. The browser then reads the new version at once and applies it when it is ready.
  The browser removes the mark when it applies the reply, or when the server confirms the page with `304`.
  A refresh that an open item holds keeps the mark until a later refresh.
  After a save, the Review copies are not available until Review checks the save. A load in this time marks a current page as old, and the refresh can confirm it.
- After a save, an answer or an Undo from a browser, a load waits until a kept page includes it.
  It takes the first page whose render started after the save, even if a file changed during that render.
  An item that the user answered does not come back in an old page.
- After a code restart, a load gets the start page of the server before the restart (List 1128).
  This page can miss changes by agents until the first refresh. It misses no save.
  The old server holds the save lock and writes the page to a memory file. The memory file has no path on the disk.
  The first render of the new server replaces the page.
  The old server passes on no page if a save runs or if a save is newer than the page.
- With this start page, the start jobs of the new server let the item reads of the user run first (`start_order.py`, List 5924).
  - The jobs are the first Review build, the first Studio render, the check of the List index, the first snapshot sweep and the reply proof check. They run in this order, one at a time.
    The reply proof check runs only after a start that used the saved fact of an earlier proof move.
  - They wait until no item read runs and 2 seconds passed without one. They run 15 seconds after the start at the latest.
  - A Review visit starts the Review build at once. A save starts the Review build and the Studio render at once.
    A Studio load that needs a new page starts the Studio render at once.
  - The refresh of an open tab waits with the first Studio render, because the tab shows the page before the restart.
  - A stop of the server ends each wait, and the job does not run.
  - Without a start page from the server before the restart, for example after a crash, a page load waits for the first render.
    The first Review build and the first Studio render then start at once. The other jobs wait for them, with the same limits.
  - The server restores held sends before it starts the recovery threads.
    The threads for deliveries, captures, Review words, refusal answers and image answers wait for the same quiet time.
    They have no turn in the job order. They can run together.
    A request for the Review build or Studio render ends their wait.
    A request for a pending send result also ends the wait during startup recovery. The same 15-second limit applies.
    A stop cancels recovery work that still waits. The next start checks interrupted sends again.
- Before the first Review publication, Studio reads a linked card or its image as an item read.
  The read does not start the Review build. Its snapshot serves one request and has no publication version.
  - Review reads the requested key. For a question, it also checks the List file in the link.
    A moved question can keep the name of its old file.
    If only a closed copy matches an old question name, Review waits for publication.
  - Review checks the handoff index against the current files. A change to another item does not require a full build.
    The card uses the same settings, actions and List copy rules as the full build.
    Review reads only the items that the text names. It reads the known tags only for a tag reference.
  - A pasted link with `list-item` gets an immediate 404 only if its file is absent or the item does not name the key.
    A broken folder link does not prove absence. Another item can name an old report key.
  - Review uses the first publication for uncertain matches, damaged copies and direct navigation that needs a saved address.
    An invalid Later time delays only the card for that key.
    List proposals and efficiencies with an L number wait for the first publication.
    A browser can retry a data request while the build runs. A document or frame waits.
  - After publication, Studio uses the published snapshot and the usual List caches. An ordinary Review save needs a published snapshot.
- The first load after a stop or a crash has no kept page, so it waits for the render. The same applies when the restart passed on no page.
- A link to one item gets the old page only if that page shows the item.
A tab reads its deferred rows from the version that it shows while the cache keeps that version.
Reads of a retained query share one render.
The page has no age limit for a read.
The worker keeps the start query without filters.
It keeps filter queries for `studio_cache_warm_minutes` after the last read of each query.
- At live console start, it renders the start query before the first read. A fixture server renders only the queries it reads.
- A pass with no query reads no settings.
- Each pass checks the stamp of `review_links.conf` and reuses the parsed settings while the stamp matches.
- When the server closes, the cache blocks new renders and waits up to 5 seconds for active renders.
- The refresh of an open tab renders each new version. The worker renders no page after a write by an agent.
- After a browser save, the worker renders the start query one time. Saves during this render cause one more render.
- With no reader, the worker compares the start query with its sources every `page_idle_build_minutes`.
  It renders the page only if a source or an input changed.
- Each full or partial Review publication signals the Studio worker.
  After a save, `ConsoleReviewSnapshotCache.linked_records()` tells Studio to read from disk until a Review check that started after the save succeeds.
  While Review checks the save for an active reader, the Studio worker does not compare the start query.
  This prevents a temporary switch to disk reads from causing an extra worker render.
  Review signals Studio when the check succeeds or fails.
  The first render, browser loads and browser refreshes do not wait for this check.
- A browser refresh renders a page again after `studio_cache_clock_seconds` of page age, so its time text stays new.
  The clock alone never makes the worker render.
  A direct read during this render gets the kept page.
  A browser refresh waits for the current render up to its request limit if the kept page predates the request.
  A retry can use a render that started after the original request, even if another render has started.
  At the limit, the server sends HTTP 202 so the browser can continue the refresh.
  The same render bounds a path that the render only tests for existence, which gets no stamp.
The worker drops a query after its warm time, so the next read of that query renders.
A failed render leaves the last successful page intact.
The worker retries a failed start render at the clock age.
The clock deadline uses the build time.
The live console writes one journal line for each render (List 1104).
The line gives the render count, query, seconds, CPU seconds and cause.
The cause gives `read`, `start`, `change`, `clock` or `no reader` with the configured period.
Each process keeps the List items it decodes with `list_records.load`, by path.
A read opens each file again and decodes it only when its text or the user zone changed.
An item with a legacy repeat takes its run allowance from the settings, so it is not kept.
One render reads the state root and finds each List folder and its link target once (`record_store.shared_record_folders`).
A staff move shows on the next render.
The List fixture server renders on each request.
The page uses the shared status line in `page_frame.py`.
The page owner button opens the shared New item dialog.
For a new draft, select a producer in **To**.
For a Review kind, **Send** files and delivers the Review item to the selected recipient.
The List assigns numbers when its own record writer creates an item.
The browser stores the recipient selection with the draft ID and restores both after a reload.
A repeated Send uses the submitted fields when the browser saved them.
The receipt check also applies when the browser stored only a draft ID and recipient from an earlier version.
If that check cannot confirm filing, enter the original fields and select **Send**, or select **Cancel** to clear the draft.
Each Review draft ID can file one Review item and one linked List row.
An exact retry returns the saved item ID.
The dialog closes after the retry unless it shows an attachment warning or the result requires acknowledgment.
The reply includes the List number if the row exists.
If a retry changes the saved draft, the window shows the List number or title and keeps the new text.
A retry can use a new screenshot if the first screenshot expires before filing.
After filing, an exact retry uses the saved screenshot identity and digest even if the preview expires.
After Send, the List refreshes with the current filters.
Select a row to open it.
If a row save is in progress, the List refreshes when that save ends.

The `/new_item` command (`scripts/review_links/new_item.py`) sends the dialog request to the same New item endpoint.
The source names the filing agent or the session ID with “no staff row”.
The command uses the strict `nate_turns` reader for the caller's Claude transcript.
It checks typed prompts and queued prompts that the model received against the prompt ledger.
Only the words Nate typed outside a paste count as his.
When it finds the description, the record names Nate as requester and the page labels the words as his.
Otherwise, the record and page attribute the words to the filer.
The server checks the producer against current staff under the List lock.
If the producer is active, the server writes the row in morty's List folder before it sends the notice.
The server reply contains the Review item ID and key.
The title uses at most 120 characters from the first line with words.
Latest status holds the words.
Evidence links to the Review item.
The server saves the row and its Review link in one write.
Owner is the recipient.
The command sends the assignee ID so the server can find the producer and unit.
For a List window Send, the server uses the recipient's producer.
Send reads the producer map from disk without Git recovery.
For legacy submissions other than questions, the server can send the notice after it saves a reason to skip the List row.
An unavailable map or a retired producer can cause that fallback.
Send and recovery use `scan_list_records` before they select a List destination for a saved source.
The scan requires readable rows and folders, including the targets of saved links.
The destination check and reservation use the List lock.
New reservations save both the keeper and the number.
Numeric reservations use the saved route or verified List evidence to identify the keeper.
Only a complete absence check permits the Review-only fallback.
A retired producer leaves a question filing pending when it still requires a List row.
The server logs the reason it skipped the List row.
If the server cannot file a List row, the dialog stays open and shows the title.
The command reports the same result.
The command saves its draft ID, recipient ID, and assignee ID before the POST.
The server replies before it prepares notices for List reports, proposals, and command filings.
If the reply fails, the command checks the saved receipt for the draft and recipient.
It reports success only when the List row confirms the filing. A reserved number alone does not confirm it.
A retry of the same command uses those saved IDs even if the assignee name changes.
While the result is uncertain, a retry checks those IDs before it checks the route for a new filing.
The saved assignee ID can recover a draft after removal of the staff row.
A legacy draft matches the same request by the typed reference, normalized reference, or resolved staff ID.
The command refuses a matching legacy draft if its filename cannot prove the assignee ID.
The command ignores other legacy drafts.
The server resolves the assignee by ID if the first request did not file.
The command clears the draft after success or a confirmed refusal before filing.
The result names the type and assignee.
It includes the List number if the server filed a row.
For a new filing to a showrunner or unit, it also names the producer.

The old model shows #, Owner, Producer, ETA, Item, State and Next step (List 2263).
The new model adds Rank after Owner. It shows the place of each Queued item in its owner's queue.
Plans and items without a place have an empty Rank cell.
Both sort directions put empty ranks last and sort equal ranks by owner name from A to Z.
The Producer cell shows the name of the record's producer.
The item title in the row omits the unit name (List 2265).
A one-time Scheduled row shows its start below the state.
A repeated row shows the rule and the next start, or **No next run**.
For a pending run, Next step shows the instruction and ETA shows the start.
The ETA cell shows a time only for a Working item or a scheduled run; other rows show —, and — sorts last.
A Blocked or Paused mark hides the state pill on desktop and phone, including when the item is open (List 2338).
This rule applies to every state that accepts the mark.
The row still shows its marks, wait line, next check, and Needs me note when present.
The state pill returns when the item has neither mark.
A work item with the Needs me mark shows **You:** and its sentence below the pills.
The sentence is the record field `needs_me_sentence`: one line that says the one thing nate does.
The open item shows the same **You:** sentence as its first section, in a box with the Needs me color (`list_page.needs_me_html`).
With the new model, each Queued item except a Plan shows one readiness line below the state.
It says **Ready** or lists the reasons for the wait. It omits reasons that the marks show.
Open dependencies share one phrase, as in **After items 371 and 372, Not before 14:00 EST**.
A start delay shows **Starts 2 days after item N is complete** (List 1126).
The readiness line omits only the dependencies that the delay names.
New items, Queued Plans and other open items with Blocked show open After links in muted text.
An After link alone leaves the Queued pill visible. A Working item without Blocked hides the line.
The row and Sequence use the counted state of each Plan. They omit the link when the Plan reaches Delivered or Closed.
With the old model, the line for an After link says **Waits for item N** under Blocked.
For other conditions, both models show **Waits for item N** in the Blocked color.
A row that the After clock scheduled shows **Starts** and its time, then **2 days after item N** (`list_page.delay_note_html`).
The title line shows the next step once. Its links open in a new tab and keep the row open or closed.
Two cases show — in the title line and put the next step below Description.
A Closed item uses **Next step**. A report that waits for nate to check it uses **How to try**.
The ETA cell shows the date on one line and the time under it (List 1088).
On desktop, each ETA line shows an ellipsis if the text is too long.
Hover or focus on the ETA to see the full text.
On a phone, the ETA wraps to show the full text in the row.
Past times and past range end times use the same warning color as Check overdue.
The ETA, next check, and parking time use the local date and time in the form Nov 20 09:00 EST.
The Park picker uses this date form for the selected time.
Active parking hides the next check.
A Closed item shows no next check.
An open Closed item says who closed it and when, for example "This item is closed. nate closed it on Dec 1 at 07:13 EST." (List 1149).
It has no action buttons, unless it keeps unsent words.
When parking ends, the row shows the current check.
The server puts parked items after other items in the default order.
Within each group, the List uses `the_list.order`.
User decisions come first, then unread updates, then the earliest next check.
The page uses the order from the latest server response.
A column button sorts all matching items by its values.
A second click reverses that order.

By default, the List starts with All selected in the Owner, Producer, Tag, Type, and Show filters.
The rows go in this order: the Filter line with Owner and Tag, then Type, then Show.
The Type row has All, then one chip for each type with its icon: Bug, Enhancement, Feature, Investigation, Proposal, Question and Task.
The last chip, No type, has no icon and counts the items with no type. It shows only while an item has no type (item 753); a saved No type place then reads as All.
A type and a Show chip together show only the items that match both.
Each Type chip counts the items that match the other filters.
The address stores the type as `type`, and the server applies it before the first paint.
Owner and Producer list staff in name order and omit each trailing `-unit` from names.
If the resulting name is empty, the choice shows the original staff ID.
The address keeps the original staff IDs, including `all` when it identifies a staff member.
The words box aligns with the right edge of the Top priority band.
When the box contains text, it uses the same accent as a selected chip.
The box also shows the Clear filter button.
Click Clear filter or press Escape in the box to remove the words.
The other filters stay selected.
The address stores the words as `q`.
The List restores these words on reload.
The List ignores form text that the browser restores without an input event.
The chip order is All, New, Working, Needs me, Answered, Blocked, Paused, Delivered, and Parked (item 941).
Old Delivered links open the Studio with the Delivered filter selected.
An open Delivered page refreshes into that filter after its drafts and pending saves clear.
If the List root is missing or a List read fails, the refresh leaves the open Delivered page in place.
The refresh response opens Studio when a browser displays it as a document.
At startup, the server removes the old version record, its lock, and the Delivered entry in the console seen record.
If the console seen lock is busy, the server starts and tries cleanup again at its next start.
If the server cannot read the seen record, it keeps that record and attempts to remove both old version files.
The List includes a Closed question item while it has an unread answer.

The item row shows tags as low pills below the title.
Select × on a row pill to remove the tag.
Open the item to add tags.

The menu shows the most used tag first when the query is empty.
The server applies the \`tag\` query before the first paint.
The server and browser ignore query tags that contain control characters or lone surrogates.
Select tags in the Tag menu to filter the items.
Each item must have every selected tag.
Select × on a filter pill to remove that tag from the filter.

On an open item, the tag editor shows below the title.
The pencil stays beside the last word.
Focus the editor to see existing tags.
Type to filter the suggestions and mark the matching letters.
Use the arrow keys to move the highlight.
Press Enter or select a suggestion to add the tag.
Selecting a tag clears the query.
The suggestions offer Create for a new tag and scroll when they exceed the available space.
Select × on a pill or press Backspace in the empty field to remove a tag.
The editor keeps focus after each edit.
A refresh keeps the editor's query, menu state, and highlighted choice.
The suggestions move under the cursor when a pill leaves.

The editor reuses signed List action data when the item has it.
Otherwise, the editor requests signed data for the keeper and item when the user edits a tag.
The field shows the tag validation error for invalid text.
Tags cannot contain Unicode control characters (`Cc`) or lone surrogates (`Cs`).
The editor offers Undo only for a removal that the server confirms.
If another session already removed the tag, the editor shows the current tags.
Select Undo before the notice fades to add the tag again.
The same signed List action path uses `the_list.add_tag` and `the_list.remove_tag` to save the record header.
The List sends tag edits for one item in order and shows the pending count.
Backspace uses the tag order after the pending edits.
If a receipt confirms the save but omits the tags, the List reads the current tags without a save error.
If a save fails, the List reads the item's current tags.
If the add fails, the open item editor restores the query and its suggestions if the user has made no newer edit.
The editor shows a save error only for the latest edit.

For an item with a saved conversation, the saved turn and origin determine the Show filter.
An open approval can show Needs me in the State column without adding another filter.
New, Working, Delivered and Closed follow the saved state. Blocked and Paused follow the marks.
A Paused mark on a Working item keeps it out of the Working count, including when a producer owes a follow-up.
The List shows New answer on each row in Answered.
New also holds Scheduled items, because no one works on them before their start time.
The scheduler sets Working at the start time.
A question item has the type Question or comes from a saved question exchange (item 1037).
The question and reply chips use the saved exchanges, asks, and answers (List 2235).

1. Question holds items with an open question from an agent to nate, unless he waits for the answer to a later question.
2. Answering holds items that wait for the producer's answer. A saved Tell puts a work item there before delivery.
3. Answered holds items with unread replies that Mark read clears. It includes replies from linked Changes.

A read answer does not keep an item in Answered. The item then shows under its state (List 6338).
A Closed item has each answer from before its close as read, also when the log gets the answer line later.
At equal times the log order decides. A later answer is unread.
Mark read, a read of a linked Change and a picture answer do not read an answer line that the log gets later.
The Answered count and the New answer mark use the same unread reply check.
New answer leaves the State label and its sort value unchanged.
A search for New answer finds each row that shows it, also beside a reply pill.
The row and both searches read the shown marks from `row_marks` in Python and `rowMarks` in the script.
The Answering label stays while another question waits for a reply.
When Mark read or Tell closes a Question, the pill and the Show filter both say Closed.
An Answered Question with no unread reply or open request keeps its label and counts under Delivered.
For items without a saved conversation, an open approval puts the item under Needs me until an unread reply takes priority.
Only these items can appear under both Needs me and Question.
A question of nate takes the item out of Needs me until the answer arrives (List 410).
`the_list.nate_waits_for_team` is the one rule for the item rows, the Go rows, the question chip and all counts.
It applies when the last ask of his open questions is newer than each open ask, the Needs me mark and each open question to him.
A repeated ask of equal words selects the open question. The item log keeps the time of each ask.
A request that opens after his question shows at once. A request with no recorded time also shows.
The ask stays open and keeps its state. The open item still shows the ask and its buttons.
A published row carries the result of the rule, because it has no log.
On the Review page, a row that waits for a reply shows Answering. The State sort and search use that label.
A closed item with an unread linked reply stays in Answered even if an agent question is open.
A closed item returns to Closed after Mark read clears its replies.
The closed detail shows each unread List reply and each unread reply from a linked Change.
Mark read clears its unread List and linked Change replies.
A parked question item shows under Parked, unless it has an unread answer.
The row shows one pill for the question item or open ask when neither Blocked nor Paused applies.
State sort and search use the reply pill when it appears. They use the visible mark when it hides the reply pill.
The Needs me mark does not select a question chip. The open question or ask replaces the Needs me box.
Needs me also holds the remaining marked work items.
Mark read clears New answer and applies the chip for the saved state and remaining marks.
Parked holds items with an active park, no unread answer, and no open Go request.
A parked item with New answer shows under Answered until Mark read returns it to Parked.
Parking a work item clears New answer when the park acknowledges the reply.
A question that Nate asks after the latest park is different: the item acts as unparked until Mark read.
It shows under the chip for its state, then under Answered. Mark read returns it to Parked.
The log order decides which came first.
A question that Nate asks does not change the chip of the saved state.
Saved links with the retired Show values still open: `questions` selects Needs me, and `answers` selects Answered.
`producer-answering` and `waiting-answer` select Working.
The retired value `morty-answering` is removed: a saved link with it opens the default view (List 3016).
`scheduled` selects New.
`done` selects Closed.
All includes every item, including parked and Closed items, when the Settings switch shows closed items.
With the switch off, a closed item shows only while a link or the reader opens it. A Closed address selects All.
The page reads the Closed rows (`?closed-rows=1`) only when one can show (item 713).
That is the Closed chip, a search, a link to a closed item, or no open row for the filters.
Under All, the rows load when the reader comes near the end of the open rows.
So a load under another chip or at the top of All draws only the open rows.
Until they load, the chip counts and the total count them from their filter values in `data-closed-rows`.
A refresh keeps the Closed rows it read while `data-closed-version` stays the same; else it reads them again.
A Closed row with linked reviews shows “Checking linked reviews…” until the page reads their status (`?closed-reviews=1`, List 6137).
That read starts after the rows load and is separate from the counts, so the open rows never wait for it.
The server makes the status from the row projections and keeps the Review records that it read for the next request.
While a Closed row shows, each page refresh and each review saved on the page reads the status one time.
A closed item in the dialog gets its status from the same read. The page reads no status while no Closed row shows.
A closed item with an unread reply is among the open rows, and it also gets its status from this read.
A change list that the server cannot read makes only its own rows unavailable.
A new copy of a Closed row, or its new status, keeps the focus of the part that it replaces.
A new copy of a row keeps the earlier status until the next answer. So does a row after a failed read.
The State cell shows the parking end time or delivery condition under the saved state.
The row shows **New answer** under the state when it is in Answered (List 1088).
The total does not count unread items.
Each chip count reflects the words box and the filters in the other rows.
The server applies the address query filters before the first paint. Python and the script share one filter rule and one list of address names.
Each source first expands its legacy names (`showrunner` to `owner`, `show=unread` to All). Then, for each name the server reads (`LIST_QUERY_FIELDS`), the query wins when the query and the fragment both name it. A value that only the fragment names applies after load.
For other names, such as sort and dir, the fragment value wins after load.
Search folds case with a pinned Unicode 15.1 table in `search_fold.py`, the same in Python and the script.
The filter uses fuzzy search (List 817), with one rule in `fuzzy_search.py` for Python and both page scripts.
The words match when one text contains them exactly. Otherwise each typed word must be near one word of the row.
Words break only at ASCII spaces and marks, so Python and the browser split the same words.
A typed word of 4 to 7 letters can have one error, and a word of 8 or more letters can have two errors.
An error adds, removes, changes, or swaps two adjacent letters. Shorter words and numbers stay exact.
Studio marks the matching letters in gold in List rows, Org chart items and the title and description of an open item (List 1217).
For example, `stdio` marks `St` and `dio` in `Studio`.
The List marks the rows in view and a few nearby rows. It updates the marks as you scroll.
A refresh keeps the marks. Clearing the search removes them.
In All, each Owner and Producer chip counts matching parked items.
The “need you” total adds the Needs me, Question, and Answered chip counts.
A zero-count chip stays visible and dimmed, except the Question and Answering chips.
They show only when they hold an item, so the Show row of a List without question items does not change.
With Type Question, the Show row has All, Question, Answering, Answered, Closed, and Parked.
Needs me and Delivered also show when they count items.
Closed shows only when the Settings switch shows closed items.
The selected Show chip always shows, also after a refresh brings its count to zero.
A selected Show chip that the question rule does not hide falls back to All when it hides, as on the other pages.
When filters hide every row, the empty row names the filters and offers a reset.
The chip rows wrap when the available width decreases.

The expanded row keeps the title line visible. The panel shows the status and the done condition.
It also shows the questions, answers, actions, and log.
Open Details in a log row to see its evidence.
The address identifies the open item or the target of its link.
Back and Forward can open an item that the table filters hide.
Select the row again to collapse it.
Expanding or collapsing a row preserves the table filters and sort order.
A linked Review card opens a window over its expanded item.
An answer that supports **Undo** closes the card at once.
**Undo** or a failed answer reopens the card with its draft and the result message.
**Undo** focuses the feedback field.
A successful answer refreshes the List.
The List shows the item count above the table.

A link under Links opens the target item in the console.
The table can change Show to All to reveal the target.
A direct link with no filters opens a parked item in All.
The table clears each filter that excludes the target and keeps each filter that matches it.
The table scrolls to the target and highlights it briefly.
The table leaves a gap below the frozen top.
A missing target shows “Item #N is not on the List”.
A closed target opens when the Closed rows load. If they cannot load, it shows “Item #N is closed”.
The source row keeps its form and draft while it shows the target notice.
Changing a filter or the sort order clears this notice.
Back restores the previous filters, open item, and table scroll position.

Each List record stores unique `ReviewItem.key` values in link order, without duplicates.
`the_list.py link L<n> --review <id> [--review <id> ...] --source <who>` adds links.
`the_list.py unlink L<n> --review <id> [--review <id> ...] --source <who>` removes links.
Both commands accept `--review <shown id>` and `--review-key <key>`.
Both options can repeat and mix in one command.
The record retains the order of the options.
The `--review` option resolves only shown IDs.
The `--review-key` option selects only an exact key.
The commands resolve shown IDs through `review_items.read` before changing the record.
An ambiguous shown ID refuses the command and lists the matching keys and their types.
The link command refuses unknown IDs and keys.
The unlink command refuses unknown shown IDs and shown IDs that the item does not hold.
Use `--review-key` to remove a saved key when Review cannot resolve its shown ID.
After the move of the changes to the List, `link` moves a change with its full record. Then only the new item holds the change.
If a stop interrupts the move, repeat the same `link` command.
A Closed item accepts `link` only if no other item holds the key. It stays Closed.
On a Closed item, `unlink --review-key` removes the review link and keeps the item Closed.
On a Closed item, `unlink --review` refuses the request and names `--review-key`.
Repeated links and unlink requests for absent exact keys cause no write or log entry.
Each changed record gets one log entry with the resolved keys. A command that only moves changes adds no link entry. The log entries of a change move with it.
Old records without the reviews field load with no links.

Use `change_review.py clear-item --list PATH --row C3 --item L42` to clear a wrong Item cell.
The command clears the cell only when it contains the given List number.
An empty cell causes no write.
The command refuses tables with more than one `Item` column.
The command changes only the Review table.

Each List record stores a `producer`: the fixed staff ID of a staff row with the producer role.
`the_list.py add` and `update` take `--producer <name or staff id>`.
The option refuses a name or ID that does not resolve to exactly one current producer row.
New assignments, batch creation, and reopen require a current producer staff row.
Morty's adds without `--producer` assign the item to morty.
Another producer's adds without `--producer` assign the item to the caller.
On `add`, that producer can name only itself in `--producer`.
On `update`, a producer can assign its own item to a different producer.
Old records without the field use their record keeper.
The terminal list shows a Producer column after Owner.
The CLI shows producers only their assigned items. Morty can see every item.
Producers can park and close their assigned items. See `showrunner-automation.md` for CLI permissions and assignment notices.

See the [List store](showrunner-automation.md#the-list-the_listpy) for the dispatcher, confirmation, and CLI rules.
The `schedule` field uses `start` and `do` for the first start and instruction.
The `repeat` and `run_allowance` fields hold the series rule and allowance.
The `runs_before` field gives the run number offset.
The `runs_used` field counts runs that have used the allowance.
The `finished_runs` field names the runs that finished.
The optional `following_runs` field names the run numbers kept by a scoped rule edit.
The `exceptions` field stores changes and skips by run number.
Active deliveries and confirmations use the `run_deliveries` field.
The page and the dispatcher use `ScheduledSeries.next_run()` to select the pending run from saved progress.
Herdr upkeep starts the `the-list-scheduled` user unit, which calls `the_list.fire_scheduled`.
The dispatcher reads `scheduled_check` to decide when to load the full record.

For a browser filing, `new_item_draft_id` holds the Scheduled draft ID and its filing claim.
The claim includes the request fingerprint, keeper, filing readback, and assignment notices.
`list_draft.py` defines the claim and parses the saved field.
It also constructs the List store used by the writer and recovery.
The draft index records the reserved List number before the writer saves the item.
If a claim has no receipt, recovery validates the complete List record and checks the claim before it recreates the receipt.

When List records have review links, the page reads review items once per render and indexes them by key.
It stores no review states on the List record.
The State cell shows “N changes for you” when every review that needs nate is a change.
It shows “N reviews for you” for other review types or mixed types.
Without a review for nate, unfinished reviews show “N reviews waiting on others”.
A count of 1 takes the singular, for example “1 change for you”.
When every linked review is Done, it shows “Reviews done — decide: close, keep or park”. A closed item shows only “Reviews done”.
A Proposal whose file was removed counts as Done. Any other missing review shows “Linked review status unavailable”.
A linked Proposal keeps its status after its author leaves the staff and after it closes (List 6137).
The read opens a linked Proposal at the path in its key and searches no folder and no Git history.
The file must be a Markdown file with the tag `proposal` or `issue`. Any other file shows “Linked review status unavailable”.
Without a `production_id`, the production of the author owns the Proposal, also when its folder does not hold the file.
An item without links shows no review line.
The expanded List row repeats the line above its actions and shows each review's shown ID.
Only types in `review_page.TYPES` link to Review cards.
Other types and missing reviews show plain text.
A review ID opens one card in the item window.
A console URL in the item opens the same window when its Review key matches a linked review.
A summary links to the card when exactly one review is available.
A summary for zero or multiple available reviews is plain text.
The List loads the card document only when the dialog opens.
The existing Review body route supplies the title, metadata, body, and controls.
The window uses the Studio card route to show a review whose answer has moved to the List.
For a report with a submission scope, the List selects that submission for the report's evidence key.
Other List items can link to a different copy with the same Review key.
Studio includes report evidence in the row version so a refresh reloads changed answers and attachments.
The standalone card link still redirects to the item with the filed answer.
The Review table and the dialog use the same body renderer and action code.
The window heading shows the item number and title as `Item 499 · The review link of an item opens a window`.
Close appears beside the heading.
The review card shows its own title above its metadata.
Opening a review from the State cell expands that item.
Close and Escape restore the open item's position in the viewport after a refresh.
They return focus to the source link and scroll it into view if necessary.
Review links outside a List item follow the route of the record family.
The metadata shows the Waiting reason and urgency when available.
The header reserves a 52 px row for the save status and Show updates.
A revision conflict keeps the current body and draft until the user selects Show updates.
The body scrolls between the header and the feedback controls.
With feedback controls, the body reserves at least 96 px.
The whole box scrolls if the header, footer, and body minimum exceed the frame height.
The Later menu and calendar open over the body above the footer.
The box reserves room for the menu and calendar so they do not cover the footer.
The body hides empty sections and sections that match the title without inline code marks.
The body shows the item text and log in one column below 800 px.
When the item has no text, the log uses the full body width.
The dialog reads a Done card on demand and shows it without actions.
A Validating card lets the user ask the validator a question.
If the record disappears, the dialog shows a message.
Escape, Close, and a click outside the card close the dialog.
Focus returns to the List link.
The dialog reaches the right edge of the List column, so it meets the action area and starts below it (`--page-window-top`).
At the console's phone breakpoint, the dialog fills the screen below the action area, including in the Studio.
On a desktop, the Studio centers the dialog horizontally, 16 px below the frozen top.
On a page without an action area, the phone dialog fills the screen and the desktop dialog is 16 px from the top.
The dialog dims the List with a 47 percent black backdrop.
Switching browser tabs keeps the dialog and its draft.
Changing console pages closes an idle dialog when it has no draft.
The dialog preserves the List and Review addresses and filters.
The dialog uses the Review save path for its actions.
During a save, the dialog stays open and disables its buttons.
A failed save keeps the draft and shows the reason.
Review and the dialog use the same recovery code to load the current revision and keep the draft.
The draft store uses the record key and tracks edits across form replacements.
Recovery preserves edits made after the conflict, including cleared words.
The recovery lock applies to the stale revision.
After a save, Close, Escape, and a click outside work while the List refreshes.
A completed refresh fades the card out and closes the dialog.
A revision replacement fades the old card out and slides the new card in.
Both transitions use the configured card durations and respect reduced motion.
If the List request fails or times out, the next periodic refresh can update the row.
List and Review refresh, save, counts, and linked record requests use `page_request_timeout_seconds`.
During a pending List action, periodic and console visibility refreshes check only the script version.
A refused List action restores the confirmed row and shows the reason.
A refresh for a saved Review change or a new item waits until pending List actions end.
An explicit item target joins the linked selection and opens its card.
The shared table names each linked key that the page cannot find.
It keeps the found cards when another linked key is missing.
Linked counts use only the selected cards, including selected parked cards.
The List number column and the Review ID column use the shared no-wrap rule.

On desktop, the List sizes the Owner column to the widest owner name within the available space.
The #, Producer and ETA columns have fixed narrow widths.
Above 960 px, Owner takes at most a quarter of the room that these columns leave.
State takes 24% and Next step 36% of the rest, and Item takes the remainder, so Item is the widest column at each width.
On desktop and phone, owner names wrap at hyphens first.
A segment wraps within a word only if the segment exceeds the available width.

The Owner menu includes record owners without a current staff row.
The Producer menu beside it lists each producer that a record names.
An address with a producer that no record names shows all producers.
The State column shows the saved state except for an approved, open Plan in the new model.
For that Plan, the member states determine the state and the Needs me mark.
The count of closed items appears below the pills. A Paused mark replaces the Working pill.
With the new model, only the List row shows the current step beside the Working pill.
The State cell omits the step when its word matches Working.
When another pill replaces Working, the browser removes the step label and keeps the word on the row.
When Working returns, the browser draws the label from the current word.
A refresh can update the step in a linked item without replacing its open details.
State sorting and search use the displayed state for paused work.

With the new model, an open Plan shows **Work on now** and **Add to queue** for a readable document that needs approval.
The page compares the document revision with the last `PlanApproved` event and saves the exact text for the action.
The labels come from `workflow.conf`. A label change keeps the action value.
During approval, the page disables both Plan buttons. **Close item** and the text box stay available.
The status shows the button label followed by “runs.” The Plan stays open and the text box keeps the draft.
This status has its own element, so a message for Tell, Close or Park stays visible beside it.
After a press without an answer, the page sends the same request again. No second press is necessary.
An open press returns HTTP 202 with `{"outcome": "pending"}` to the hold service.
A pass that gives this reply sends no notice. The pass that completes the press sends them. The hold service retries until the press and the producer notice save both complete.
The preview reports `plan_pending` after the approval returns a pending reply.
The browser then releases the save count once so that the List can refresh.
The status, disabled Plan buttons and draft survive a refresh. Tell and Undo preserve the status and disabled Plan buttons.
The final refresh shows the results and clears the status.
Automatic refreshes keep the Plan open in the current filter until nate closes it or changes the filter.
The Plan row version includes the file stamps of the document and the latest press, and the revision and Parked state of each item that the panel lists.
The server reads the press on each detail load, including a reload after a restart.

The Items table follows Description. It lists the members of the Plan.
If the latest press is complete, the table also includes its items.
The server reads the Plan document once for each detail view.
The table and the active approval buttons use the same revision.
The table shows these items in Plan document order. Items that the document omits follow in number order.
If the document is absent or the page cannot read it as UTF-8, the table shows all items in number order.
When the press completes, the Result column names the button and the local completion time with its zone.
Each item shows its saved result, including its queue rank and unfinished predecessors at completion when applicable.
If the queue rank is unknown, the page shows the configured word for the present state of the item.
An item that cannot start shows the reason. An item that already has the requested state shows **No change**.
Each existing item has a link and a state pill, even when it belongs to another Plan.
A missing item shows its saved title without a link or a state pill.
The action reply keeps `plan_count`. The server draws the results in the detail.

Closing an item clears its unread mark.
An older address with `show=done` or `state=Closed` opens Closed.
An older address with `show=unread` or `unread=1` opens All and ignores the retired Unread only filter.
The search field matches the item number, owner name, title, state words, or original request text.
After the move, `/next investigation` keeps the unread answers from visible Review cards until nate reads them on the List.
It uses the original owner and number, even for a Closed item.
The Review page does not show these cards again.
For a moved investigation or bug, search also matches the source owner and the old number.
Use `morty/I82` or `morty I82` to select one owner when several owners have an I82.
The type and owner filters and their counts use only the current item type and owner.
The search skips a file path pasted into the request text (List 754): a path in quotes, a path with `\ ` spaces, or a bare path of two or more parts. A bare path with plain spaces, such as a macOS `Application Support` screenshot path, ends at its file name (List 908).
A single part such as `/new_item` stays searchable.
Numbers can include `L` or `#`.
One match function ignores case for every field.
Parked items also match the word `Parked`.
The address retains the owner, producer, status chip, search, column, and direction.

The open panel has one column (List 1084, 1087 and 1088).
1. The latest status card or the newest question card.
2. Description, the next step when the title line shows —, and Done when.
3. Sequence, Links and the other sections.
4. The words box and the buttons.
5. The folded log.
The Log row spans the open item and uses the same chevron as the rows.
With the new model, the Log and Links sections label each saved Unit value as Owner.
The Log uses the staff name and color when it can identify the owner. Otherwise it shows the saved text.
Each entry shows the same owner once and keeps different owners in their original positions.
The Log omits empty Unit values and updates that show only an empty Unit.
It keeps the original entry numbers and counts only visible rows.
The latest status card is the only accent card. The description has no box border.
The open item shows its creation time beside **Latest status** (List 2238).
If the status card is absent, the creation time appears at the top of the detail.
Hover over the item number or give it keyboard focus to see the same time in a tooltip.
Both use the saved opening time in the user's time zone.
The open row and its body are one block, with one accent bar on the left side.
The detail shows the newest question card, each question that waits for nate, and each unread reply.
The other cards stay in the folded Log (List 1087).
On an open item, the latest answer to a Studio question stays above **Latest status** after **Mark read** (List 2554).
A question that is newer than the latest status comes first, and the status card does not show.
On a question item the status card shows after the question card.
The words box and the item buttons are one box (List 1088).
**Tell <producer>** is the filled button and **Ask question** is second; the other buttons are quiet.
The parking note stands next to **Unpark** and **Park**.
In Studio, put one command in backticks after `Run this command:` on the same line in Next step.
You can also use `run this command:` in a sentence.
Studio keeps the label above the command and shows the remaining text below it.
Studio omits a period that ends the sentence directly after the closing backtick.

Alternatively, put `Run this command:` in its own paragraph.
Leave a blank line and put the command in the final paragraph.
Use one code fence to include blank lines in the command.
The command appears once with its Copy button, in the same place as the next step.
The button copies the command text with LF line endings.
A long command scrolls inside its block.
HTTP and HTTPS links in the open row's item text and log open in a new tab.
Whitespace, angle brackets, double quotes, and the start of the next URL scheme end a link.
Only HTTP and HTTPS URLs become links.
Trailing punctuation stays outside the link. Asterisks and apostrophes within a URL stay in the link.
The Links section follows the item fields and precedes the actions.
The section includes jumps to related and blocking items on the List.
URLs in blocking conditions appear as links beside the blocking item.
The section lists each distinct URL from the fields, log, and answers in order of first appearance.
The section uses the Next step label for URLs in schedule instructions.
Each URL row shows a link label, the oldest source field, and the full URL.
The Links section uses the original question time after the question closes.
The section is absent when the item has no jumps or URLs.
The log shows its newest entry first.
A refresh restores open Evidence Details by item and log entry.
Each Details summary has a stable ID based on its item and log entry.
Each log writer saves a typed event.
A log line for an action of nate on the Studio names the source `nate via Studio`.
When an agent files a question, the filing entries use the agent's staff ID as the source.
The Studio shows the agent's name.
Old lines keep `nate via List`, and each reader accepts both names.
The table and log use the same format for staff names, local ETAs, and field values.
The table, log, and Park response show parking times in the user zone.
At local midnight, the Park notice shows only the date. The table, log, and Park response show the time `00:00`.
The log uses plain field labels, such as Next step and Latest status.
The List replays the log in record order to find the previous value of each field.
Replay starts with the creation defaults for fields that Added omits, except the requester.
If Added omits the requester, the first update that records it shows the value.
New Added entries record the effective requester.
Studio resolves a staff requester from the fixed staff ID in the List record.
Replay applies linked delivery, Close, and Reopen before it compares later updates.
An Updated entry shows its time, source, and the fields that changed.
An Updated entry compares Evidence lines with the last Evidence value that a field change recorded.
The comparison ignores line endings.
The entry shows new lines in order or shows “Not recorded” when the update clears Evidence.
It omits Evidence in other updates with no new lines.
For Next step, Latest status, Done when, and Closing words, the entry shows only the sentences that the previous value lacks.
A sentence ends at `.`, `!`, or `?` before a space, or at a line end.
The entry shows the full text when the previous value is empty or when the update only removes sentences.
Evidence cleanup entries remain in the log and do not affect this comparison.
Added keeps all its recorded fields.
The Evidence in Added and Updated starts inside a closed Details control.
The reader converts old Added, Updated, Parked, Closed, and feedback entries to the same format.
An old entry keeps its text if the reader cannot parse it.
The reader requires the fields for each event.
The reader applies the same field rules to log values and item values.
Studio feedback and request receipts require a List page source.
A message with the origin `Owner move` requires the source `Owner move`.
All entries use the same label column width.
The log shows feedback words and delivery status.
Answer and Mark read store explicit events.
The Answer event includes the question ID.
Link and Unlink events include the review keys.
Evidence cleanup events name the copy that was removed.
Request receipts stay in the record and are hidden from the log display.
The item dialog shows Close, Park, and a text box for Ask question and `Tell <producer>` when available.
The text box uses `Your words for <producer> about this item` as its placeholder and accessible name.
The page reads the producer name from the staff snapshot.
A producer without a staff row shows as its staff ID.
The List New item button uses the configured page owner or its fallback.
The owner corner shows the page owner.
Ask question and Tell sit below the box at its right edge, beside the send status.
Both buttons stay disabled until the box contains words.
Clearing the box disables both buttons.
Disabled buttons on item and review forms look grey and show the default cursor.
This includes the buttons on a question card while the page sends the answer.
Record text uses the shared review formatter for bold text, headings, lists, code spans, and links.
Code spans take priority over links and bold text.
URLs keep unmatched backticks and interior `*` characters, but a URL never ends with `*`.
A matched code span ends the URL before its opening backtick.
Bold delimiters require adjacent text and a valid whitespace or punctuation boundary.
Bold content is nonempty and cannot start or end with whitespace or `/`.
Delimiters between word characters or slashes stay literal, so `src/**/test/**/file.py` stays literal while `**read/write**` becomes bold.
Mark read appears only when the item has an unread update.
Mark read clears the unread state and adds a log entry.
If the item has an unread answer, Mark read acknowledges all shown updates.
The item keeps its state, and Mark read saves no automatic next-step notice.
Without an unread answer, Mark read clears Needs me on an unparked item with no open question or ask.
An open ask whose target has no staff row does not count here, because the page shows no box for it.
A Go uses the same rule to clear Needs me.
The same write logs the mark change and saves a notice for the producer.
The notice asks the producer to write the next step with `the_list.py update --source <producer> --next-step`.
For an item in a legacy keeper folder, the command also has `--keeper <keeper>`. For morty's folder, it has no `--keeper`.
The existing sender delivers it with its retry and alert rules.
The page applies the saved marks so the row leaves Needs me.
Mark read on any other item sends no message.
All actions use the record keeper and item ID from the signed form.
Ask question and Tell use the same path to mark the update read after the action saves.
The form signature includes the unread update identity and the feedback recipient's staff ID.
A new Ask question or Tell request can mark only that update read.
A repeated request cannot mark a newer update read.
An exact Tell retry uses the read target saved with the feedback.
The store checks the update identity under its lock.
This check preserves an update that arrives between the action save and the read write.
An update identity includes its time and log history.
Two updates with the same time keep separate identities.
Ask question and Tell add no read entry when the form shows no unread update.
The POST response includes the current unread state.
The form keeps its signed update until a page refresh shows a new snapshot.
The page clears the unread state and the Mark read button when that state is false.
It restores both controls when the response reports a new unread update.
Mark read, Park, and Close release the link to the item.
If the item stops matching the filters, it starts to fade as soon as the user submits the action.
If the read write fails, the question or feedback remains saved and the sender can deliver it.
The store keeps the unread update if the read write fails or a newer update exists.
Tell shows only the fading Undo message, which names the producer.
Tell applies the current filters.
Tell with empty words changes no record.
If the server refuses a Tell, the draft keeps the words.
If the item has no text box, the row and the item dialog show the draft at the end of the detail.
The read-only field has the label **Your unsaved words**.
Ask question saves an open question in the item record under the List lock.
List and Mockups share the code that saves and sends a question.
Ask saves the current producer as the question recipient.
If the producer is unavailable, Ask saves the record keeper as the recipient and records the unavailable producer.
On the shared List, the record keeper is morty.
At send time, the server finds the saved recipient’s current session.
The server replies to the browser before it sends the item number, title, question, and answer command.
Reassignment keeps the saved recipient. A question without a saved recipient belongs to the record keeper.
Equal words select the open question. Different words create a new question.
An exact request retry uses the same question ID after an answer.
At the press, the item closes, its row leaves Needs me and the count changes. The fading Undo message shows.
Undo brings the row back at once, and the form keeps the words. A failed save also brings the row back. The reason shows above the rows and in the item.
The reason above the rows stays after an action on a different item. The next action in the item form or a question card of the item ends it, also from the item dialog.
For a question from a question card, the reason is “The server did not confirm the save.” if the page cannot confirm the save.
An answer and a change verdict show the same reason in their card. If a later check finds the save, this reason ends and the List refreshes.
An answer to a question from an agent takes effect at the press, after the browser stores it. It has no Undo.
The item leaves Questions to me, the count changes and the focus goes to the next item. This also applies when a different item is open.
The item stays while it has a different question with no answer. A refresh during the save does not bring the item back.
If the save fails, the item returns to its place with the words, and the reason shows in the question box.
If the item is not open, the reason also shows above the rows.
If the server saves the words of the answer but refuses the answer, the reason shows and the box does not offer the words again.
That box does not keep the item in Questions to me when nate answers its last open question.
A question that is still open then returns with the next refresh.
**Ask question back** in the box of an agent question does not answer it, so the item keeps its place.
A Tell and a mockup answer also show this reason and keep their words.
If another page already read the result, the card behaves as after a normal save when the server proves the save. Without this proof, the card keeps the words and shows the same reason.
The check clears only words that are equal to the saved words. Newer words stay in the box.
A row in All or outside Needs me and Question keeps its place, also for a question from a question card.
The rows that stop work stay away until a complete read has the saved question. A new request of the item shows at once.
A row outside Needs me keeps its Show chip. It returns to Needs me with New answer when the answer arrives.
**Ask a question** on a row opens only the question box at that row, with the cursor in the field (List 410).
The box can open on a kept copy of the detail. The current detail replaces the copy, and the words and the cursor stay.
The box is the item dialog with the attribute `data-ask-box`. It shows the title of the row, the words field, **Cancel** and **Ask question** of the item form.
It opens below its link, or above the row if the space below is too small.
Escape and **Cancel** close the box and keep the words as a draft. The item has no second question form.
`item_links.ASK_LINK` marks a link that opens the box. If the item has no question form, the full item opens.
The row shows a waiting note when each unanswered question has a live sender or confirmed acceptance.
Acceptance includes a confirmed place in the transport queue.
At the press, a row that leaves the List also leaves the search results, the chip counts and the totals.
The save result supplies a new state, type or mark that the page cannot know.
The console updates its unread indicator on its own news refresh.
The shared question renderer shows one “Question not delivered.” line for each confirmed failure.
Mockups and Review use this renderer. Studio keeps delivery errors off saved rows.
The saved attempt ID names the sender lock.
List, Mockups, and Review send a question once to each recipient.
Send, answer, Close and replacement use the same question lock.
The server stores question locks in the shared showrunner state folder.
The lock name uses a hash of the full source path and question ID.
The sender releases the Review and store locks before it calls `send.py`.
The server sends a saved List or Mockups question until the recipient has it. A failed or unconfirmed send goes again each minute.
This rule includes **Ask question back**. An unconfirmed send of a question back goes again to the same person, also after the item gets a new owner.
A List or Mockups question has the same limit for each send as a List notice. A stopped send is unconfirmed, so it goes again.
A Review question follows the same two rules. The delivery alert of a question has this limit too.
A second Ask with the same words after a refused send goes to the owner at that time. The item can have a new owner, so two people can get the question.
At startup, the server sends each question that has no accepted send.
Each send uses the same message ID or key, so the recipient gets one copy.
A question that fails again sends no second alert.
A Review question ends without another send in two conditions: the relay used all its tries, or the saved words do not match the record.
A repeated Ask during or after a successful send starts no new send.
A kept or queued copy can arrive after the answer.
The server sends the refusal alert before it writes the result. It reports the refusal and any write error on one line.
If Studio sends the alert directly after a journal write fails, the failure line identifies the write error.
The question reader checks the saved question words and answer command.
An attempt saved before the `--keeper` flag also matches the same command without the flag.
A List title edit preserves the delivery state.
Recovery sends the prepared message with its original title.
If Ask removes the focused row, focus moves to a nearby row with an available toggle or to Search.
After a failed POST restores the row, the List waits for the animation before it returns focus to the submit button.
After a successful Ask keeps the row visible, the row toggle receives lost focus and keeps it through refresh.
Focus stays on the user's selection if they move it during the request, including to the parent console.
On refresh, the List restores focus to an available action button with the same item key and action.
Column sort buttons keep focus through refresh.
A waiting row shows `<recipient> will answer.` for each saved recipient with an open question.
For an open question from New item, the row note and the card note name the agent that has the order to answer now.
This is the assignee of the item first, then each next agent of the route. The row version changes with this agent.
If this agent leaves the route, the notes name the agent that gets the next order.
With an open follow-up, the notes also name its recipient. Each agent shows one time.
If Ask chose the record keeper because the producer was unavailable, the row shows `<producer> is not live, so <keeper> will answer.`
The panel shows each open question with its asked time.
The panel also shows item links and linked Review cards.
An item with a waiting question uses the same form as other open items.
An actively parked waiting row shows the parking condition and Unpark.
A waiting row with an unread update shows Mark read.
The waiting row keeps its log after Ask saves.
A link opens a filtered-out question or read item in a separate section and preserves the current filters.
The section does not change the results count.
The List address preserves a linked item outside the filters when the console reloads.
It counts in its current status chip.
Close the linked item or change a filter to dismiss the section.
An open question adds a Producer answering note below the saved state.
After Tell words reach their recipient, the row shows `<recipient> has your words since <time>` below the saved state.
When the recipient left the staff, the row names the producer who has the words.
From the save of the words, the item is in the Answering chip, also when it is Blocked or Paused.
The note and the chip end when a writer other than the Studio adds a log entry, or when the item closes.
The saved recipient, the record keeper, or morty can answer an open question.
The message supplies the command `the_list.py answer L<N> --keeper <keeper> --question <id> --text "<answer>"`.
Without `--keeper`, `answer` uses the caller's List folder if it holds the item. Otherwise, it uses morty's folder.
`update` uses morty's folder by default.
For a legacy item, use `the_list.py update --keeper <keeper> --id L<N> --next-step "<step>"`.
A producer can name any keeper in `update`, but it updates only its own fields on items it produces.
Each command refuses a `--keeper` that has no List folder.
In a keeper folder other than morty's, `update` refuses `--producer` and `--owner`.
The answer adds one record event and marks the item unread.
Closing an item moves each open question to a “Question closed with item” log entry.
The entry keeps the question ID, words, time, and saved recipient.
The question no longer accepts answers or retries.
Older Closed records stay in the store in their original format.
Question delivery checks the current List record under the same lock that Close uses.
Studio Remove and Review supersession lock the open questions before the List write.
The sender checks the saved source and recipient before it sends.
New List attempts save the keeper and the resolved item path.
The sender checks that the keeper's item still resolves to that path.
An older attempt can name the keeper only in its saved answer command.
The sender checks that this keeper's item resolves to the saved path.
For a command without `--keeper`, the sender can use the recipient, the source path, or Morty to locate the keeper.
Recovery preserves the original command.
A close preserves the delivery result of a send already in progress.
Recovery skips closed or answered questions.
Startup skips a question when another sender holds its lock.
A new Ask on a Closed item is refused.
An Ask with a saved request ID can resume its existing attempt.
A replay after a confirmed failure returns the saved result without sending again.
After a confirmed failure, Ask requires a new request ID to start a new attempt for the same question.
An item parked after its question stays in Parked while it waits for its first answer.
An item asked after its park shows under the chip for its state while it waits.
A signed Unpark request from an earlier page can clear parking while the item waits for an answer.
That request moves the item to the chip for its state and shows its confirmation next to Show.
An unread answer appears in the panel with the question, both times, and an Unread mark.
Mark read clears the signed update shown by the form.
The ETA column fits `No ETA yet` on one line.
The row, the top-priority band, and the Org chart show `No ETA yet` for Working items with no date.
A Paused item shows a dash in each of these places.

[List pages](the-list.md#list-pages) describes the **Sequence** of the open item: its layout, stack, cards and + buttons.
In the new model, the Plan card uses the same calculated state as the row for its badge, color and completed step.
In every state, a Blocked or Paused mark hides the state pill on a Sequence card (List 2341).
The card keeps its marks, wait line, and check line.
The state pill returns when both marks are absent.
The State box of the List row shows the New answer indicator for unread replies.
The Sequence card shows the saved New answer mark as a pill.
The current card has an outline and the label **this item**.
The number on another card opens its detail.
A missing record shows `#N not found`.

An add in parallel saves the Related link on the open item when that item is in the step.
Both + buttons open a search field for item numbers or words.
The field searches page rows and excludes items in the group.
The Unlink control hides a card at once.
The page sends the unlink to the server at once.
The server holds it for `undo_seconds.remove`, which is five seconds by default.
The general Undo setting does not change this time.
Each item page that shows a link affected by the unlink hides the card until the server answers.
A second tab joins the existing hold when both requests remove the same card and make the same link changes.
The server refuses the second request when its replacement links differ.
Undo in either tab cancels the hold and restores the card.
A retry with the same request ID reads the same result after Undo.
The page shows the reason if the server refuses the unlink.
The server saves the unlink after the hold ends, even if the page reloads.
If the replay connection closes during the write, the card stays hidden until the write handler finishes.
The step numbers, the “now” label and the stack count update when a card hides or returns.

The start delay control and the delay notes on other cards name only the items they still wait for.
The delay choices are At once, 1 hour later, 1 day later, 2 days later, 1 week later, and Custom.
Custom accepts a number in hours, days, or weeks.
A change saves through `start-delay`.

The Links section shows other blockers and URLs.
A full snapshot replaces the whole Sequence when its links, any card or the closed count of the Plan change.
A change in the calculated state of a Plan changes the Sequence version even when only a member outside the Sequence changes.
An open Sequence refreshes when one of its check lines becomes overdue.
A Closed item can open outside the results with its Sequence and read-only detail.
The snapshot keeps the Closed row summary of a linked item.
Its link can open before the Closed rows load.
The page requests the detail when the row opens.
Mark read sends words from the box to the item's producer.
If Mark read requests the next step, it adds the words to that request.
Opening a row leaves its unread state and status chip unchanged.
This rule also applies to direct links, refreshes, and reloads.
A newer update stays unread if it arrives before the read saves.
After the item is read, the log shows “Question — nate” and “Answer — <producer>” at their recorded times.
Each of these rows has a left bar in the Review question color and a bold Question or Answer label.
The List and Review use the same question color rule.
Mark read restores the List queue for the saved item state and its active parking condition.
The latest answer stays in the open panel. The folded Log keeps its question and answer.
The List uses its local date and time format for questions and answers.
A newer unread update leaves previously read answers in the log.
The command refuses an unknown ID, a second answer, and empty text.

Studio links existing items and tags in these texts.

- The status, next step, done text, closing words, Description, questions, answers and log rows
- The What, Why and Then of an ask, the sentence for nate, a report and its evidence
- The answer and waiting reason of a linked review and the Question and Answer of an old closed import
- Review change text

The State note, blocker condition and old proposal or change text of a closed import stay plain.
The next step shows links in the row, the open item and the top band.
A number in the top band goes to the item without a dialog.
A code fence can cross paragraphs, lists, headings and tables in one text.
Each log field, delivery line, decision sentence and choice has its own text.
A fence in one log row cannot hide links in another row.
Studio, Review and For you find the targets in the same formatted texts that they link.
Code, commands, URLs, paths, file names and anchors such as `page.html#2275` and `owner/repo#2275` stay plain.

A `#tag` word links to a tag that an item has. The word starts with a letter and can include digits, underscores and hyphens.
A tag with a space or a digit at the start gets no tag link.
For `#gpuhana-`, the exact tag wins if it exists. Otherwise, the link to `gpuhana` excludes the final hyphen.
Both tags in `#gpuhana/#hanadocs` can link. The prefix in `see:#gpuhana` stays plain.
A press on a tag link filters the List for that tag and removes the other filters.
It opens no row. An open row stays open if its item has the tag.

The matcher links each written item number in these forms.

- `item N`, `List N` and `item 2262/2263`
- `#N` and `LN` with at least two digits, including `#2275/#2281` and `see:#2275`
- Sequences with commas or `and`, such as `items 1079, 1112 and 2262` and `Lists 2268 and 2517`. A number with one or two digits in a sequence stays plain
- A single number with at least three digits after `items`
- Both ends of `items 2281 to 2292`, `items 2281-2292` and `items 2281–2292`

A range and a pair such as `item 2262/2263` link only if both numbers have at least three digits. Thus, `item 3/7` and `items 1 to 3` stay plain.

Lowercase `lists` is no label, because it is also a verb. Lowercase `list` with one or two digits stays plain.
The matcher skips `run #812`, `lines L10-L20`, `L2 caches`, `item 3 of the plan`, `queue item 7` and `item 7.9`.
An item has no link to itself.
An open item reads each named item one time.
The links use the Sequence number style and show the item title on hover.
In Studio, an item link opens the item dialog and reads a closed item on demand.
While the rows still load, the dialog says "Loading the item…" and the next batch reads that row first. It says that an item is not on the List only after all rows are loaded.
In the Console, an item link inside a Studio Review card replaces that card in the same dialog.
An open card updates its links and hover titles when the targets change, and when a named tag appears or goes away.
Filed questions use Review's item lookup for their links and card updates.
On the full Review page, a link opens the console on Studio. There, a tag link shows the List filtered for that tag.
A page outside Studio, such as Builds, shows an item with no List behind it. There, an item link shows the other item in the same place, and a tag link opens Studio with the List filtered for that tag.
Each Studio dialog shows one card. A new target replaces the current card.
When a target covers a Description editor, closing the target restores the editor with its unsaved text and focus.
This also applies when a Review card replaces the target.
While a Description editor is suspended, the covering item keeps its pencil visible and disables it.
An editor that is saving is not suspended, so an item that covers it during the save keeps its pencil enabled.
The covering item names the item with the open editor and says that Close returns to it.
A Console item link replaces a Studio Review card and retains its unsent feedback or its Later date.
A link to the suspended item restores its editor directly.
Switching tabs keeps a Studio Review card with unsent feedback.
Closing the dialog returns focus to the Studio link that opened it.

The matcher skips markup, existing links, code, and complete addresses with their queries and fragments.
It also skips `item N of M`, `item N of the M`, `Item N:` at the start of a line, and `list N times`.
It skips `#N` after `color`, `PR`, or `attempt`, also each number of a pair such as `PR #812/#813`. It skips `LN` after a filename or before `cache`.
Other numbers stay as text.

List and Mockups questions share one delivery record for each question and recipient.
The record stores the source, stable message ID, revision, attempt ID, job owner, transport receipt, and error.
The delivery lock protects every atomic update.
A job holds the question's sender lock from claim through result publication.
The sender publishes `sending` before it calls the transport.
The transport can confirm `sent`, `queued`, or `failed`.
A missing confirmation leaves the outcome `unknown`.
Recovery takes the row lock, the saved attempt lock, and the lock named by the saved job ID without waiting.
Recovery creates missing lock files.
Recovery skips a busy lock. If a lock fails to open, recovery logs one line.
Recovery verifies the saved question before it sends the question again.
A live sender holds its locks, so recovery starts no second send beside it.
A closed item or a question that has an answer requires no send.
The server clears that claim without a failure notice.
If the server cannot start the send for another reason, it clears the claim and logs the error.
The Close item button closes the item through `the_list.close` with source `the_list.PAGE_SOURCE`.
Close item sits at the left edge of the open row above the four-line text box.
Studio cancels native submission of its feedback forms before the script binds.
The script blocks clicks in hidden rows and collapsed details.
Close saves the exact text from the box as closing words and adds it after the closing line in the notice.
A blank box uses the short Studio notice and the default closing words.
Close accepts a retry if trimming its reason gives the reason in an older receipt.
After a confirmed Close, the page clears the submitted draft if it still matches.
Park and Close collapse the row after the save.
The table applies the saved state before the next refresh.
Park, Close, Tell, Ask question, a question card, a change verdict and Mark read show a message if the page cannot confirm the save.

#### Schedule controls

Open **Park**, then choose **Pick a date…** to use the calendar and time picker on an ordinary row.
Leave **At that time, do this** empty to park the item.
Enter an instruction and choose a future start to schedule the item.
The picker names the owner who receives the instruction and the producer who receives a copy.
**Edit schedule** opens the picker for a Scheduled item.
When the instruction has words, the picker uses the compact date, time, time zone, and repeat controls of **New item**.
Without an instruction, the picker shows the open calendar and the **Time** field.
The compact controls refuse a time that does not exist on the selected date.
The picker then shows the reason and disables **Save**.
When a time occurs twice on the selected date, the time zone label says that the first one is used.
In the compact controls, select the date to open the calendar and select it again to close it.
Use the arrow keys to move between days.
Press Enter to select a day or Escape to close the calendar.
**Start now** moves the pending run to the current time.
The start message adds the words from the main box after the saved instruction.
Each press replaces the box words for that run.
For a series, **Start now** applies to **This run**.
**Unpark** on a Scheduled item removes the schedule for the selected scope.
It sends any words from the box to the item's producer.
Clear the instruction to replace the schedule with a parking time or **Until delivered**.

The **Repeat** menu appears when the picker has an instruction and a start.
The menu offers **Does not repeat**, **Daily**, weekly, monthly, and annual presets, **Every weekday**, and **Custom…**.
The date-based presets follow the selected start date.
**Edit custom repeat** opens a selected custom rule again.
**Custom recurrence** sets an interval in days, weeks, months, or years.
For a weekly rule, select the weekdays.
For a monthly rule, select a calendar day or a weekday pattern.
The rule can end on a date or after a count.
**Never** uses the saved run allowance.
Select **Done** to return the rule to the picker.
Select **Save** in the picker to apply the rule.

The scope dialog offers **This run**, **This and following runs**, and **All runs** when they apply.
**This run** changes or skips the next run. A repeat rule change needs a broader scope.
**This and following runs** is available after a run finishes and a pending run remains.
An instruction-only edit with this scope preserves run dates, moved runs, and skipped runs.
Park disables **This run** and explains that parking applies to the item.
The dialog selects the first available scope.
If a repeat edit omits a start, the List uses the selected run's displayed start, including a moved start.
The writer checks the schedule and selected run under the write lock before it saves a scoped edit.
This check applies when **All runs** uses the displayed run as the new start.
If the schedule or run changed, the writer refuses the edit and keeps the saved schedule.

A new rule uses the page's display time zone.
A new CLI rule uses the selected run's time zone.
A retained rule keeps the saved series time zone when the start changes.
A retained Custom rule also keeps its saved text.
The picker shows a validation message if the new start falls outside the retained rule.

#### Ordinary parking and feedback

**Unpark** and **Park** sit at the right edge of the row.
The dialog shows a parked item's parking condition above the buttons.
**Unpark** appears in the form when the item has active parking and its state is outside Closed.
**Park** opens the menu with **Until delivered** before the shared time presets.
A click on **Until delivered** saves the choice and shows “Parked until delivered” in the row.
A click on a timed preset saves the selected time.
**Pick a date…** opens the shared calendar and 24-hour time field.
The picker aligns with the right edge of the text box.
The server publishes the earliest active parking deadline.
The List refreshes at that deadline.
If the Park menu or picker is open, the List refreshes when it closes.
While the picker is open, a refresh checks only the script version.
**Save** sends the chosen time in UTC and keeps the words in the request.
Each Park preset also sends the words in the request.
Park writes a date, a time, or `delivered` through `the_list.park` with the List page source.
List and Review use the same Later code to read and write their saved values.
The server reads a date as midnight in the user zone.
The writer checks a new parking time against the current time under the List lock.
The writer checks a Park retry against the parking condition in the receipt or the event with the same request ID.
After an unconfirmed Park save, the List retries once with the same request ID, token, and deadline.
If the reply is “The server did not confirm the save.”, the List does not retry. It reads the item for the receipt.
The List uses `frame_retry_seconds` for the retry delay and `page_request_timeout_seconds` for each request.
A new preset click uses a fresh request ID and calculates the deadline at the time of the click.
**Retry words** sends the saved words without changing the parking time.
A queue timeout keeps the words unconfirmed, even when the existing notice has a sent state.
The item log shows “Feedback delivery unconfirmed to” for those words.
When the item opens after a reload, the page reads the saved delivery and shows **Retry words**.
Reopening the picker keeps a draft that matches an unconfirmed request, even after its deadline.
The calendar gives focus to an enabled day.
Park sends the words to the producer when the box contains text.
Park and both forms of Unpark send the words to the producer recorded when the action saves.
If an existing notice goes to that producer, it includes the words.
If the notice goes to another recipient, the producer gets a separate copy.
**Unpark** clears parking through `the_list.unpark` and keeps the item state.
It records one Unparked event and saves one notice.
The record keeper receives the usual notice.
If the item has no active parking time, the writer saves a hidden request receipt.
If the box contains words, the writer then sends those words to the producer.
The receipt records whether the time expired or was absent.
A replay of that request preserves any newer parking time.
The response reports the saved request outcome and the current parking state.
The page shows “Parking time already expired” for an expired time.
It shows “No active parking time to clear” when the time is absent.
Both results preserve the parking draft.
A replay of a successful Unpark reports the original result and any newer active parking time.
With Undo on, a cleared Unpark shows only the fading Undo message.
With Undo off, an open row shows “Unparked”.
The row shows its new state as soon as the user presses **Unpark**.
The current filter keeps the row visible until the next refresh.
The filter counts change immediately.
If the row no longer matches the filter after the save, the page closes the details.
Focus moves from **Unpark** to the selected filter and brings it into view.
With Undo off, each closed detail adds its confirmation beside the filter.
Undo and a failed save restore the parking details.
The item shows the reason for a failed save.
After Unpark, the item's saved state sets its status chip.
After Park or Unpark saves, the List refreshes the server order even while the item waits for an answer.

The CLI commands `park`, `unpark`, `close`, and `reopen` use morty's folder.
The item's producer can run `the_list.py park --id L<N> --until delivered --source "<nate's words>"`.
Morty can use `--source morty` to set this condition.
The List ends this park automatically when the producer sets the item state to Delivered.
The same write clears the park, marks the item unread, and records an Unparked event.
Linked changes supply review information on the List.
The List shows historical Unparked events that name a linked change.
The unread delivery release returns to Delivered with its review links.
After Mark read, the item returns to the chip for its state.
A dated park stays active until its time, Unpark, or Close.
The shared item writer saves the action and its pending notice in one locked write.
The notice tells its recipient which action nate completed.
A Go next-step notice names the item's producer as its recipient.
The existing sender delivers the notice with its retry and alert rules.
A delivery failure does not reverse the completed item action.
Tell saves the user's words in the log and sends them to the item's producer.
Console words use the urgent send route, so a producer gets them at once and not in its next message group.
A kept message, a queued message, a batched message, a send with no result header and a busy key leave delivery unconfirmed.
The sender keeps one copy for each held key.
Only `send.py` manages a pending question after the first send. Each new Ask after a refusal has a new attempt ID and alert key.
When the relay reports that it used all tries without a receipt, the review server records a failure.
It alerts once and removes the delivery from recovery.
A restart cannot start another round for that delivery.
A Change verdict send that stays unconfirmed after the last try is a failure that alerts.
The server sends pending List notices again at startup and each minute.
A repost, a Retry and automatic recovery use the same key.
While a copy waits, the sender reports the wait.
A repeat within the key window confirms delivery only if no copy waits and the sender reports no missing copy.
A postmaster delivery receipt also confirms delivery if no copy waits and the sender reports no missing copy.
The List limits each send of the timer, startup recovery and a page action to `delivery_timeout` plus `caller_margin_seconds`.
`unrouted_alert.limited_list_sends` holds this limit for all of them. Its alerts have the same limit.
The List timer applies the same rules to feedback, start notices, Go and choice answers.
Each cell gives the page result, copy count, alert receiver and `log.jsonl` outcome, in that order.
**Name** means “Not sent to <name>.” on the row and the open card.
**Clear** means no missing name. **Same** keeps the page result.
**n** counts copies in the current group. A dash means no alert or no new log entry.
**Parent** means the recipient's parent. The duty holder receives the alert if the parent is absent or refuses it.
**Showrunner** means the item's showrunners.

| Place | Timer send | Queue drain | Receipt, including late proof | Hard failure | Stop at 55 s | Retry words | Server restart | Deadline |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| List timer, fewer than three stops | Try / 0 / – / sent, queued or kept | No row | Only an older copy can arrive / 0 / – / – | Name / 0 / Showrunner once / failed | Name / 0 / Showrunner at stop three / – | Start a new group and try | Same / 0 / – / – | Three stops come first |
| List timer, three or more stops | Try / 0 / retry an unaccepted alert / result | No row | Clear on an older receipt / 0 / – / – | Name / 0 / Showrunner once more after a stop alert / failed | Name / 0 / – / – | Start a new group and try | Same / 0 / – / – | Stop three triggers the alert |
| Missing queue row | Send or queue again with the same ID and count | No row | Clear without another copy | Keep the name | Count the stop. Name now without a reservation, otherwise at the stop limit | Keep the copy limit | Keep the first deadline | If each send stops, the List alerts at the stop limit. No row can trigger a deadline alert. |
| Queue, zero to two copies | Same / n / – / – | Same / n or n+1 / – / kept | Clear / 0 / – / sent | Name / n / Showrunner once / failed | Same / n / – / – | Keep waiting copies | Same / n / – / – | Check receipts, then Name / n / Parent once / – |
| Queue, three copies | Name / 3 / – / – | End row / 3 / Parent unless already accepted / kept | Clear / 0 / – / sent | Name / 3 / Showrunner once / failed | Same while the row stays active. After it ends, count stops as for a missing row. | Start at zero and keep old receipts valid | Same / 3 / – / – | The copy limit uses the same alert key |
| Producer group | Same / 0 / – / – | Release moves words to the queue | Clear / 0 / – / sent | No send before release | Same / 0 / – / – | Keep the words in the group | Same / 0 / – / – | Name / 0 / Parent once / – |
| Pause | Name / 0 / – / kept | Resume releases the words | Clear after resume / 0 / – / sent | No send before resume | Name / 0 / – / – | Keep the words | Name / 0 / – / – | Name / 0 / – / – |
| Arrived | No open notice | No row | Clear / – / – / – | No send | No send | No button | Clear / – / – / – | No deadline |

| Mark | Effect |
| --- | --- |
| Alert accepted | A stop alert or a sender alert permits one later failure alert. A receipt, Retry words or a new session ends the mark. |
| Parent has the copy | The name stays. The log says `kept` until the recipient confirms delivery. |
| Recipient left the staff | A receipt clears the name. The words of nate go to the producer of the item, and the name stays until the producer has them. Only a complete staff read proves that a recipient left. A start notice holds no words of nate. For a start notice, for a Go without words when only a copy reader left, or when the producer left too, the page shows the saved name and the timer alerts the showrunner once. |
| New session | The sender checks receipts first. The next group starts with zero stops and can send one new alert. |

The user or a showrunner sets a pause. The sender saves a RESUME mark when it accepts the words for delivery after the pause.
The pause file alone does not prove acceptance. An active queue row without a RESUME mark adds no name for a paused person.
The producer group alerts 15 minutes after its release time, at most about 30 minutes after the send.
The sender reports a missing recipient with `SEND_NOT_ARRIVED`.
After a copy limit, each new copy has a new limit each `session_batch_minutes`. A live reader that gives no receipt can get copies without end.
For a paused recipient, the page can say "arrived" while the words are still in the durable pause file.
Only test roles have the `StaffOwner` kind. For them, the sender saves "accepted" when a group or a pause file stores the words.
If that group is archived later, the page reads it as arrived.
An active queue row, a saved producer group or a saved pause resets the stop count.
A saved pause shows the name. A queue mark or a group mark alone does not reset the count.
Without a delivery path, the List counts each stop. It shows the name immediately if the sender reserved no copy.
A reserved copy can still arrive. The List shows a new name at `delivery_copy_limit` stops, even if the alert fails.
A receipt clears the name and the count.
After a stop, the List reads the keys and each queue file once for all stopped recipients.
If the List cannot read the keys, it shows the name and keeps the count.
The List skips unreadable rows and keeps readable rows in the same file.
If the List cannot read or decode a file, it uses no rows from that file. It reports each unreadable path once.
An unreadable row gives no proof of delivery. The List counts the stop if it finds no delivery path.
The message and group locks share a two-second limit for each delivery check.
If the message lock, a group lock or the lock of a Go is busy, the check counts as a stop.
The name shows at `delivery_copy_limit` such checks. The List then sends one alert and writes one error line.
The List reads the key file without the lock to find an accepted alert of the sender.
An unreadable key state shows the name. This difference is wanted: a busy lock is usually free again in the next minute, and an unreadable state gives no proof of delivery.
The timer waits two seconds for the delivery lock of a Go.
A press and a **Retry** wait until the other send ends, and add no stop. Thus, the page gets the result of that send.
The timer and the page actions wait two seconds for each lock of a Studio alert.
If a lock stays busy, the timer continues with the next notice and tries again the next minute. A busy lock gives no error line before the stop limit.
A busy group lock has this effect only for its recipient.
A fault in one alert file keeps the notice open. The timer continues with the other recipients.
The timer reports the fault on stderr and tries again with the same saved alert key.
For each review notice that a peer keeps or queues, the log says `kept` until a receipt arrives.
If a worker misses a Builds Kill or Go notice, the parent can accept the alert.
The worker's name stays until a receipt arrives.
At `delivery_copy_limit` consecutive stops, the List alerts the showrunner unless the sender already has an accepted alert for this notice.
An accepted sender alert shows the name immediately. A deadline mark alone does not prove acceptance.
An accepted stop alert of the List also covers the sender. The queue then sends no deadline alert for this notice.
**Retry words** or a new session starts a new List group before the send. The new group removes the mark, also if the sender gave the first alert.
Thus, each new group can give one new alert. The group file records a mark that is not removed yet.
If the message lock is busy for two seconds, each later check tries the same change again.
More than one alert for one notice in one group is still possible in these orders. This is an accepted open point:

- a stop alert or a sender alert, and then a hard failure.
- a hard failure, and then the deadline or the copy limit of the queue.
- a List alert and a sender alert at the same moment.
- an alert while the message lock is busy, and then the deadline or the copy limit of the queue.
  A stop alert cannot save its mark while the lock is busy. A later hard failure ends the attempts to save it.
  A new group cannot remove an old mark while the lock is busy. If it removes the mark after a new sender alert, a second alert can follow.

The timer saves the group, session, stop count and accepted alert in `notice-alerts` beside the Go ledger.
A digest of the notice key and staff ID names each file.
The timer retries each unaccepted alert with the same key for that person and fact.
A damaged file starts a new group with zero stops. The alert mark of the sender stays.
Thus, no second stop alert follows an accepted alert. **Retry words** removes the mark also after damage.
The timer lists the files before it reads open notices. It removes obsolete files only after a complete read.
The removal has these limits. A change outside them goes to bob first.

- The code sets the folder name `notice-alerts`. The base folder comes from `REVIEW_LINKS_ROOT`, or from `review_links_directory` in the configuration.
- Each file name is a hash of the notice key and the person. No other part of the path comes from input or configuration.
- It removes files in that folder only. It removes no folder and reads no subfolder.

Two checks at the same time use one group, so both use the same alert key. Each file has its own lock. A notice never waits for another notice.
Go records keep the old format. The List saves one additional recipient as a string and two or more as a list.
An older console cannot read a List item with a saved No (`go-no`) or two or more additional recipients.
Before you restore an older console, add support for both forms to its List reader.
The item file keeps the words. The older console ignores the alert files.
A notice without an alert file can give one more alert on its next failure.

The queue checks receipts immediately before the deadline alert. It continues delivery after the alert.
The `group-delay:` mark shows the name. The `kept-handoff:` mark records acceptance for the deadline and the copy limit.
The alert says “Not delivered yet” for zero copies and “Possibly delivered” for one or more copies.
It includes the sender and the full words.
The same showrunner can receive a failure or stop alert and later receive the full words as the parent.
The sender counts each copy before the write. A group can send at most three copies, even if the timer stops the sender.
If the sender stops between the reservation and the write, it counts a copy that did not go.
Three such stops end the group, keep the name on the page and cause one alert.
If the sender stops after the last reservation, the next send puts the notice in the queue.
The queue checks for a receipt and alerts the parent or the reader without sending another copy.
A replacement row keeps the deadline, count and receipts of the group.
The sender adds one line with `kept_event: lost` to `log.jsonl` for each missing row that it replaces.
The sender checks postmaster receipts first. It then reads each session transcript backwards once for the group.
The timer and startup recovery check for late receipts from all groups.
They start another group only if the recipient has a session that received no previous copy.
**Retry words** and **Retry Go delivery** start another group for each missing recipient who reached the copy limit.
Each group uses the same notice key and can send up to three copies.
When a queue row for a worker ends before the copy limit, the next List check queues the notice again and continues the count.
Thus, a worker session gets at most three copies of a notice. **Retry words** or a new session starts the count again.
A worker receipt does not hold the session, so the sender saves the copy count of each session in `worker_sessions`.
A copy from the queue also adds to this count. An unknown session starts no new count.
If the worker changes its session while the queue has the notice, the queue uses the count of the new session.
If the worker returns to a session that has three copies, that session gets no more copies.
If the sender cannot read the message state, it does not save the count and does not change the file. The send keeps its result.
Two kinds of recipients give no session: a Codex session that is not a worker, and a recipient on the other machine.
For them, only **Retry words** or **Retry Go delivery** starts a new group after three copies.
If a worker has no open pane or its pane is blocked, its queue keeps the words and its holder gets one alert with the full words.
The name clears only when the worker gives a receipt.
The other machine needs this version before it receives `--retry-words` because an older `send.py` refuses the option.
If a copy waits or a receipt confirms delivery, the button sends no new copy.
Before List admission, the timer checks new transcript lines for receipts.
It checks the history again if the file shrinks, another file replaces it or the receipts change.
It can wait for the queue to send the first copy, for a receipt or for a late receipt after the copy limit.
It starts the sender for a new key or session, a restart, a receipt, a due action, a status change or doubt.
The receipt shortcut ignores claims and `.retry` files. Only a queued staff mailbox with its own `.kept` marker needs the sender to start delivery.
An unreadable row disables the shortcut for its mailbox. A duplicate notice ID disables it for that notice.
The reader ignores broken project links. An unreadable project folder can require the sender for all sessions.
The reader reports each damaged path once. A stop discards the incomplete scan.
The sender checks all queue files under the key lock before it replaces a missing row.
It keeps the first deadline. For an older attempt without a deadline, it uses the acceptance time plus the normal interval.
An unreadable queue blocks replacement. After the deadline, the sender reports the name and requests the same alert.
At the copy limit, the producer archive alerts the sender or the duty holder. A parent in that role can receive both alerts.
The List timer is the only retry loop for a notice that a List item holds, Studio notices included.
A second thread repeats messages that no List item holds, such as the words of a Review row.
The same thread checks the open saves and the receipts of those messages.
The List timer starts the sender for each retry when the owner uses another host.
The server reads the key file once per round with open notices. The file on natedev measures 26 MB.
Alert cleanup skips a damaged Go record because no send uses it. A Go record that the server cannot read stops the cleanup.
The server reports each path once.
Page actions use the sender directly.
The command `send.py reopen KEY` clears the key for the next send.
A saved question follows the same rule while its send is unconfirmed.
The name stays until the recipient receives each missing notice that contains the user's words.
A newer receipt for the same item clears the name only for notices without the user's words.
A Tell record without `typed_words` counts as a notice without the user's words.
The server skips old parking notices that a newer action replaces, unless the old notice carries nate's words.
It skips start notices for closed items.
After an owner leaves the staff, the timer checks receipts for that staff ID in the current group and earlier groups.
A receipt clears the name and the alert file. Without a receipt, the timer retries the alert until a showrunner accepts it.
Retry words always checks the saved receipts. A new owner does not receive the old notice.
Closing the item removes a start notice but keeps pending user words.
A List stop lets the current item finish. The next run resumes with pending items.
A refusal before transport is a failure on every path.
Tell keeps the parking time.
Tell clears Needs me in the same write that saves the feedback. **Start now** in the owner queue also clears Needs me. Tell moves a Delivered item to Working.
Close hides the item at once and closes it when the save succeeds.
Park moves an item to the parked group at once.
The item stays visible in All if it matches the other filters.
The row returns when the server reports an unread update and the row matches the current filters.
The shared table fades and collapses the row and its open details when an action hides them.
The request starts without waiting for the animation.
The page disables all row buttons while the request runs.
A second press sends no request.
The page applies the saved state and parking status from the response.
The page uses the saved parking condition to update the labels in the row summary and its open detail.
A refusal restores the last confirmed item state, parking status, and unread state together.
The unread state includes the unread key of the row.
If Mark read, Ask question, or Tell loses its response, the page restores the unread flag from before the request.
The page opens the restored row and shows the reason there.
The restored row slides back into view.
After a Park refusal, the page can return focus to **Park**.
The document body must have focus.
The button must be visible and enabled.
Each row keeps its own inline failure notice.
Above the table, the List shows the notice of each item that is not open. A new action on an item ends the notice of that item.
If Close loses its response, the page restores the confirmed row and reports that the save is unconfirmed.
If a Park retry fails, the List checks the original receipt and reads the current row.
The List shows the shared failure line if the receipt cannot confirm Park.
If the List cannot read the receipt, it restores the confirmed row.
A new action uses a new request ID, even if the previous response did not arrive.
The page keeps unconfirmed request IDs for actions that support another manual submission.
An HTTP 5xx response to Ask question leaves the request unconfirmed.
The page discards each request ID when it receives a success or refusal for that request.
A sent or alerted notice sends no second message.
The one-off `the_list.py clean-evidence --source morty` command removes migration JSON copies and matching List row blocks from Evidence.
It preserves other text and saves each changed record once, with one log entry per copy kind.
The row block requires the record's own number, a List state line, and field bullets.
Only field bullets and their continuation lines belong to the block.
A continuation line starts with at least two spaces or a tab.
A second run changes nothing.
The page can mark an item read, close it, park it, unpark it, or append feedback and delivery states.
The page uses signed forms and rejects invalid fields or tokens with HTTP 400.
The List record saves the request ID, action, and words with each change in one locked write.
The same write saves the pending notice and its recipient for actions that send a notice.
Action messages add box text under `Nate's words:`. An empty box leaves the message text the same.
A notice names the real author of other words (List 5767). The assignee copy of an item that an agent filed with its own words uses `<agent>'s words:`. The Task notice of a converted question puts each question and answer under its author.
For Tell, the recipient is the producer named when the page renders the form.
For Close and ordinary Park or Unpark, the recipient of the existing notice is the record keeper.
Park, Unpark, Unpause, and Make top priority send words from the box to the producer.
Park requests delivery confirmation even when the box is empty.
The timer retries an unconfirmed Park notice each minute with the same key.
During a send, Make top priority saves only the priority and is available only if the send keeps the item open.
For a Mark read notice, the recipient is the item's producer when the notice saves.
Under the lock, each action checks the request ID against the saved actions.
A retry of a saved action changes no item fields and saves no second notice.
**Make top priority** writes the priority to the staff record.
Each press of **Make top priority** starts a new action.
The List prepares the request ID, recipient, words, and delivery key before it changes priority.
The staff writer saves the request proof and the priority in one write.
The List uses the proof to release the prepared words for delivery.
Recovery uses the same proof after a restart and preserves later priority changes.
If the request did not apply, the staff writer saves a refusal under the same lock.
The refusal prevents a delayed copy of the request from changing priority.
A status check with a missing receipt leaves the result unknown.
An explicit **Retry words** can prepare a missing request under the List lock and ask the staff writer to refuse it.
If the original POST saves before Retry acquires the lock, Retry uses the saved words.
A Retry that finds the List lock busy keeps the request unresolved.
The server reports the final result with the request ID.
The browser retains unresolved requests across reloads.
The browser removes each request after confirmed delivery or a final refusal.
**Retry words** uses the saved recipient, text, and delivery key.
Each retry button shows the saved words and the recipients for that delivery.
The retry leaves the current priority and any newer draft edits in place.
At startup and each minute, the server retries pending notices and words that need confirmation.
It retries an alerted notice if the record lists missing recipients or sets `typed_words` to true.
It also retries alerted Studio save notices, **Start now** messages and owner move messages.
An older alerted record without these fields requires an explicit retry.
The timer starts a new run only after the previous run ends.
Only startup recovery prepares priority words and restores saved questions.
The question timer retries unsent questions separately.
If the person who must answer a List question left the staff, the next send gives the question to the producer of the item.
If the item has no available producer, the record keeper gets the question. Only a complete staff read proves that a person left.
The writer refuses a saved ID with a different action or different words.
After an unconfirmed directory sync, the writer checks the stored record under the same lock.
If the record holds the request, the server reports that it saved the action.
The List sender uses the shared `change_page` retry and alert helpers.
The sender uses the saved recipient's current session on each attempt.
For older feedback without a saved recipient, the sender uses the record keeper.
If a recipient of nate's words left the staff, the sender sends the words to the producer of the item with the same key.
This rule includes the words of a Go, of an old form and of a scheduled assignee, and the note that lists the choices.
The message to the producer names the person who left. A producer who already has the words gets no second copy.
If the target of a Go or the person who asked for an answer left, the producer gets one message with its own key.
That message says who left. The producer gets it also with a copy of the Go, and also when nate typed no words.
If the producer left the staff too, the failure stays visible. An alert goes past a producer who gets no message.
The sender records missing recipients in each saved request.
The row and the open card show “Not sent to <names>.” for missing recipients.
During a Retry, the open card shows “Saved. Delivery is pending.” in place of this line and the button, and the row hides this line.
After a page load during the send, the page reads the saved delivery for each row that shows a failed send. The row then hides this line, also when the item stays closed.
If another message did not reach the same person, the line stays for that person until that message arrives or its own Retry runs.
When the send ends with a confirmation, “Sent the saved words.” comes. When the send fails, “Not sent to <names>.” and the button come back.
A later log entry keeps this line. A message that the sender keeps for later delivery shows an unconfirmed status.
Exhausted tries alert the item owner's showrunner.
The request becomes alerted only when at least one showrunner receives the alert.
A failed alert leaves the request pending. Each retry uses the same alert key.
The failure stays visible through later item updates. Only typed words have a **Retry words** button.
A repeated POST retries a pending request without adding another pending log entry.
The List timer also retries failed Studio notices for Mark read, Unpause and Park once each minute.
It skips confirmed recipients. A repeated failure sends no second alert after the first alert reaches its recipient.
The row names the recipient of the latest alert beside the failure line.
A process claim prevents concurrent sends of one request without holding the List lock during delivery.
Delivery is at least once; a crash after a send but before its saved result can cause another send.
The State cell shows a notice only when delivery fails.
The Log keeps the sent record.
The log and retry use the original recipient after reassignment.
The page retains draft words, dates, actions, request IDs, and tokens during a refresh.
An unchanged retry uses its saved request ID and token after a lost response.
After a lost Park or Close response, the List reads the current item before it restores the row.
It checks the receipt for the exact request, including a Close that saved without a notice.
Changed feedback uses the fresh signed request from the page.
Each new send adds a random part to the signed request ID, also the first send. A second send from the same page text thus has its own ID.
If the server refuses an ID because a different send used it, the page shows the reason and keeps the words. The next press uses a new ID.
A successful send clears the saved request ID and only the text that the user sent.
The page checks the current text even when the user edits the words and then restores them.
A complete read keeps the names of all missing recipients, including those for notices without words.
A complete read removes retries that another browser confirmed. It keeps sends that started during the read.
If the record of a Go no longer exists, the page keeps the words that it has and does not read that record again.
A missing Go folder makes the read incomplete.
The card keeps keyboard focus on **Retry words** when the retry data stays the same.
Each successful POST returns a fresh signed request ID for the next action.
A retry retains its original request ID.
The form disables its action controls while the request runs.
An unread update marks the navigation entry as new.
The navigation key includes the record ID and update time.
The page uses `page_refresh_seconds` and the shared refresh helper.
The List keeps its save and dialog guards when the typing guard releases a refresh.
A refresh retains the search text, selection, focus, open item, and filters.
An older response cannot replace a newer response.
Phone layouts show each row as a card.
The List uses the published Review snapshot for rows with all their linked records.
The List requests the counts strip separately after it renders the rows.
The same request reads every Review record from disk if the snapshot lacks a linked record.
Later requests reuse that read until a Review source, the staff rows or the user zone change, also when a linked key has no record.
List action responses also read from disk if the snapshot lacks a linked record.
The List shows unavailable status when it cannot read a linked record.
A failed Review read leaves the counts available.
A refresh keeps the current counts until the next counts request succeeds.
A failed or timed-out counts request keeps waiting rows on “Checking linked reviews…”, and the next refresh asks again.
A later answer replaces the status of a row that no longer waits.
For each of these requests, the server runs one read at a time. The read continues after its request ends.
A read can last longer than a browser request (List 6042). After half of `page_request_timeout_seconds`, the server answers `202` with `X-Studio-Refresh`.
The browser returns this header and gets the same read. It stops when the page is hidden.
A request gets only a read that began after the request and after the last save in the browser.
Requests that arrive during a read share the next read.
A refresh lets an active counts request finish.
If a refresh shows a newer List during the read, the rows with the same version show the status from that read.
These rows then wait for a second read. The counts strip and the rows with a version that the read does not have wait for it too.
The response updates linked Review status only when the row version matches the response.
A row that comes during a request takes its response only if no List save ran after the request started.
If a row still waits for linked Review status when the request ends, the List starts a follow-up.
The counts strip shows only the waiting rebuilds (List 1096, nate 2026-12-01).
The rebuilds count links to the Rebuilds page.
With no waiting rebuild, the strip is absent.
Closed items show no check text in the page or CLI.

#### Immediate List actions (List 3134)

The page changes the item on the press. The request continues in the background.
A failed or refused request restores the item, the counts, the draft and the reason.
If the item is not open, the reason shows above the rows as “Item <n>: <reason>”.
If an action fails after a later action on the item, its reason also shows. This applies to a Tell that the server saves but does not apply.
After a later action, the page does not start a second try of a failed Park or schedule change. The row keeps the state of the later action.
`holdCard` hides the row at the press. The row stays away during a filter change and the Undo time, until the save ends.
If two actions hold the same row, the later action shows it again.
The row leaves only when it has no other reason to stay in the List.
An open question keeps the row only in a filter that shows the item for that question:
All and Question for an agent question, and also Needs me for a second Studio question.
This also applies to a Tell and to an answer. The words or the answered question then leave, and the row shows Answering.
Words that the action does not send also keep the row. A row that stays keeps its counts until the save ends.

- In Answered, these actions take the row out at the press: each form action, tag change, Go, question card,
  verdict on a linked Change, title or description save, Sequence change and picture deletion (List 6338).
  An open editor without a save keeps the row. The Undo of a title keeps the answer read.
  The request of the action carries the signed read of the answers that the page showed, also those of linked Changes.
  The server compares them before it saves the action, and reads them before its reply. A closed page changes nothing.
  This also applies to a retry of saved words, to a Tell with the same words and to an action in a Review window.
  A Tell with the same words sends no action while its first send runs. That press reads the answers in its own request.
  A later answer stays unread and keeps the item in Answered. An owner update after the page load does not keep it there.
  A failed read does not refuse or repeat the action. The server writes the error to its log.
  The row comes back at once, and "The answer is still unread." shows above the rows with the item number until a read succeeds.
  A press of a later action does not remove this text. If that save fails, its text shows beside this one.
  A reply that saves nothing, such as the reply for a lost Go or for a refused Top with words, reads nothing.
  After a server stop, the repeat of the same request completes the read and does not save the action again.
  A read, also Mark read, can start an item that waited. Its start notice goes out after the read releases its locks.
  A question on a linked Change also reads the shown answers. The item moves to **Answering**.
  A Go and a No in the Go box of Needs me send the same signed read. A request for the result of their send reads nothing.
  They read only the updates that the List row shows. If the List row is not loaded, they read nothing.
  A tag removal reads the answers when its Undo time ends. Undo brings the row back unread.
  If the page closes before that Undo time ends, the answer stays unread.
  Words in the row do not keep it in Answered. The draft stays saved.
  Only a failed save or Undo brings the row back, with its words. A failed save also shows the reason.
  Each press of the list in "Saved answers that wait" brings its row back while its save fails, also after a reload.
  The item then shows the text with the reason, from "Saved answers that wait", in the box of its ask or above its message box.
  While the item is not open, the text shows above the rows, with the item number. It needs no loaded row.
  The box shows the words read-only. Tell, Ask and the button of the press are off. The words are not a draft.
  Other presses on the item, for example a Go, do not send these words.
  A newer draft stays in the box, with the text above it.
  A later action on the item does not remove the text above the rows. The row also stays while a press is not saved.
  When the save succeeds, the text goes away and the row leaves Answered. The box is empty, or it keeps the newer draft.
  A refusal gives the words back one time, with the reason, also in a new tab after the first tab closed.
  A new press with these words ends the old reason, in the item and above the rows. A new refusal shows its own reason.
  A save that only waits for a delivery shows none of these texts, and its row stays away.
  A list from before the save does not bring the row back. The first list after the save shows the result.
- Tell, Ask and a follow-up hide the submitted words and show Answering at once.
  The item stays in its place under each other filter until the save result arrives. The priority button stays available.
  Undo or a refused send restores the previous state and the words (List 5921).
- Words for an item in Needs me hide the item in Needs me and Question if no other question keeps it. In All, the item stays,
  and its Needs me mark and the total stay until the save ends.
- Not fixed shows Working at once. The item stays in its place unless the selected filter excludes Working.
- Works, schedule changes and Start now hide the item, also when it has an open question.
- Unpause, Turn into, Work on now and Add to queue hide the item. If a question or unsent words keep the item, it stays.
- The save result brings a hidden item back under its new Show chip. Thus, Turn into Task also leaves All during the save.
- If the item stays, Turn into Task shows Working at once.
- A mockup choice changes only its button. The item stays in New.
- Mark read, Close item and Park hide the item, also when it has an open question. If Undo is off, the row in the List shows its new state at once.
- An action in the item window also hides or changes the row of that item in the List.
  When the save ends, the row shows the saved state behind the open window. The window itself always shows its item when it opens.
  After Turn into, the type icon, the Owner and the Producer of the row change at the refresh after the window closes.
- A verdict or a check request on a linked change shows its result and the closed count at once. The change stays in its place.
  Its verdict buttons are inactive until the save ends. A failed save or Undo restores the previous result (List 5921).
- A question on a linked change leaves the change in its place.
- **Send feedback** on a linked change shows **Working** at once and takes the item out of **Delivered**.
  The row shows “The team answers your feedback.” as the next step at the press.
  The open panel hides the previous **Next step** or **How to try** section.
  The open item window keeps the item.
  Undo or a failed save restores the previous feedback line for that change.
  Each copy shows Working while feedback remains active.
  If no press saves, the last Undo or failure restores the original item state, next step and panel section.
  Undo shows its notice without another item read in the window.
  The window keeps the forms and failure notices of other changes.
  If the server saved **Does not work** on another change, Undo keeps “The team repairs the change.” even if delivery failed.
  The table reads the saved state after the last press ends.
  For Queued or New items with **Needs me**, **Does not work** then Undo of another change’s feedback shows Working until Studio reads the item again.
  Active feedback shows “The team answers your feedback.” until the save or Undo.
  After both actions save, the last reply sets the next step until Studio reads the item again.
  If delivery fails after a save, the item stays Working and the feedback line stays visible.
  Each copy keeps the failure notice when another change saves or fails.
  Only **Send feedback** offers **Retry**. The box keeps the words.
  **Retry** or a new action on that change clears the notice.
  A later confirmation clears only the notice of an unconfirmed save.
  A failed save shows the reason.
- An answer, a question or Later hides the Studio question. In the item window, this also changes the row in the List.
  After a saved Later in the item window, the row stays away until the refresh after the window closes.
- Approved removes the request. Retry Go delivery and Retry words remove the retry entry.
- Retry hides the failure message while Studio reads the List or the linked Review records.
- Title and description edits show the new text. A failure opens the editor with the draft.
- Sequence edits show the new number or wait. A failure restores the controls.

After a linked change or Studio question saves, the old controls stay inactive until the new content arrives.
If a title save fails after you close the row, the editor shows your draft and the error when you reopen it.

The server still controls the Undo period. A second press during the same save sends no duplicate request.

#### Named answers in Needs me

See the-list.md, Commands and callers, for the choice command and the Needs me sentence rule.
The wide row and the open card show the same buttons.
The Then line tells nate what happens next.
A refresh keeps a draft and shows the current choices and approvals.
A failed save returns focus to the button that nate pressed.
The target, owner and item producer each receive the selected answer once if they belong to staff.
A choice sends no `go-copies` message. When the answer clears Needs me, the producer also gets the next step in that message.
Approved and named answers include the words in the open card, including a dialog, even when nate presses the wide row.
A closed card keeps its draft and sends no words. A successful send clears the submitted words. A failure keeps them.
The row shows a save or delivery failure once. An open dialog shows it there.
When the row disappears, the failure appears above the list with the item number.
Each question shows its own failure. The next press clears a save error.
A delivery failure stays through other answers and page reloads until the sender confirms delivery.
Studio shows a separate notice when the sender keeps a message for later delivery.
Without an open choice, Studio sends typed words only to the usual recipients.
When a choice stays open, Tell, Mark read, Make top priority, Park, Unpause and Not fixed send a reminder with nate's words.
The usual recipient, the item owner and each open choice target receive the words once per staff member.
A Tell on a closed item goes only to the usual recipients. It keeps the name and **Retry words** until the words arrive.
Studio saves the recipients with the words.
If someone leaves staff, Studio skips that send and shows the last known name when available.
Send shows a pending message while delivery runs. A second press with the same words does not send them again.
If the sender keeps the message, Studio shows "The sender has not confirmed delivery."
If a read of the delivery status fails, Studio shows no error and reads the status again. Only a **Retry words** that the server did not take shows its error.
After confirmation, the next refresh clears the matching draft and the message. A newer draft stays.
Closed cards also offer **Retry words** for each undelivered message.
The row or open card names the missing recipients of each failed send until delivery succeeds.
A new list of retries removes entries that another browser confirmed.
Send with the same words, Retry words, startup and the timer use the saved key only for missing recipients.
If Tell has a pending request with the same words, **Send** uses **Retry words** when no send is in progress.
A showrunner who did not miss the message gets the alert.
If necessary, Studio tries the item producer, the List keeper and the next showrunner above the owner.
If all missed the message, Studio alerts the first showrunner again.
The reminder names each open question and gives its withdrawal command.
Ask question starts a separate question. Close item and Works make the choice inactive.
With typed words, both actions tell the usual recipient, owner and each choice target that nate closed the item.
Each person gets one copy with the words and no withdrawal instruction.
The same failure notice and retry rules apply.
A repeated press shows the saved answer and retries delivery only for recipients who still need it.
The server refuses a different answer to an answered choice.
You can open a different choice while the first stays open.
A repeat question returns the open ask ID and keeps the original answers.
Withdraw an open choice only when nate no longer needs to answer it.

#### Asks for nate's Go

##### Go requests in Needs me

An open Go request shows as a Go row in the Needs me rows that stop work now (List 3193). The Studio has no Go box.
Each row shows:

1. What, as the title.
2. Who: the target's staff name and role.
3. Why, and Stops when the request has a Stops line.
4. “Answer ready” and a “Read it in item <n>” link while the item has an unread answer.
5. A link to the item.
6. The wait time: “waits <n> min”, “waits <n> h” or “waits <n> days”.
7. The Go and No buttons on one line, an “Ask a question” link that opens the question box of the item, and the note “Go sends your go to <agent>.”

Page actions must update the view immediately. Save and send in the background.
A Go, No or choice press removes the request and updates the count before the server answers.
In Needs me, the row leaves with its last request. Under a different filter, the row stays and only the count changes.
The rows use `sendGoAnswer`. Go sends a signed POST to `/console/list-go`.
A failed save restores the row and shows “Not sent: <reason>” on it.
If the page cannot confirm the save, the row and the item show only “The server did not confirm the save.”
A failed delivery shows a notice. The saved request stays closed.
No sends a signed POST to `/console/list-go-no`. `the_list.close_go_no` closes the request.
The same write saves a pending notice with the request ID `<ask id>-no`.
The server tells the team to drop the step. If the request has no team, the server tells the target.
The row names the missing recipient until delivery. The timer retries the notice with the original key.
After a failed Go or No delivery, Stops now explains that the server retries until delivery.
Each refresh of the rows reads the result again and removes this text after the delivery. Another message in that place stays.
If the server refuses this read with a 400, the text stays and the reads stop.
If the timer sends the No at the same time, the page waits for that send.
If delivery fails, the server alerts the item owner’s showrunner unless that showrunner was the failed recipient.
The server answers a Go, a No and an answer to a choice after the save and before the send, so a slow send gives no failure.
The answer has a delivery key. The page then asks for the result with `delivery-mode=status` and this key.
While the send runs, the server replies `pending` before the time limit of the page ends, and the page asks again.
If the server refuses this request for a press without words, the page shows “The sender has not confirmed delivery.”
For a press with words, it shows the reason of the server.
A page that loads during the send shows the saved action and does not offer it again.
`go_ledger.GoSend` marks a Go or an answer to a choice from its save to the end of its send, also for a Retry.
While the mark exists, the row does not show “The sender has not confirmed delivery.”, and the card does not offer **Retry Go delivery** or **Retry answer delivery**.
The mark is in the memory of the server, so after a server stop the row shows that text until the next send ends.
A send that ends without a confirmation changes the stamp of the ledger record, so the kept pages draw the row again. A press that the save refuses does the same.
The first read of the result gives the error of the sender. A later read uses the saved record.
If the page closes, the send continues. A failed send shows on the row at the next load and gives its alert.
The List projection keeps What and Why of an open Go request, so the rows need no full read of the record.

##### Row asks

An ask names one change that waits for nate's go or approval (List item 232).
A producer opens it with `the_list.py ask` ([The List: `the_list.py`](showrunner-automation.md#the-list-the_listpy)).
An open approval ask with a staff row puts the item in Needs me, also during an active park.
An open Go request shows as a Go row in Needs me (List 3193).
While nate waits for the answer to a later question of his, neither the item nor its Go row is in Needs me (List 410).
An unread reply moves the item to Answered.
An open ask whose target has no staff row shows no box and does not hold the item.
`the_list.answerable_asks` supplies the asks for Mark read, Go and the boxes of the open item.
`the_list.needs_me_asks` supplies the approval asks for Needs me. `the_list.go_requests` supplies the Go rows.
Mark read on an item with an open ask that shows a box clears the unread state and keeps the state.
It sends a message to the producer when the words box contains text.
The open row shows one box for each open approval ask, above the item fields.
The box has a warning border and the heading “Needs your approval”.
It shows What, Who needs it (the target's staff name and role) and Why.
The role comes from the staff row, such as “a unit director of sdlc”, “the merge director of sdlc” or “the List producer”.
The button is Approved. A config ask has the same button.
Small muted text next to the button names the target: “Pressing Approved sends your approval to <agent>.”
The button has `aria-describedby` on that text. The keyboard and a screen reader use it like the other row buttons.
A click sends a signed POST to `/console/list-go` with the item, the ask id, the page address, and the box words.
The Go or Approved message adds those words to the existing message.
The server reports the saved Go before it sends the message.
If delivery fails, the item keeps the draft and offers **Retry Go delivery**.
The retry uses the same Go ID and sends only to recipients whose delivery is pending.
The retry keeps the ask closed and keeps any newer draft edits.
A Go from any device counts, natedev included: nate also presses Go in Chrome on natedev (List 1083).
The ledger record keeps the client address.
A refused Go writes no ledger record. The row shows the refusal in its normal status place, as for the other row actions.
An accepted click does these steps in this order:

1. The server writes one ledger record in `go-ledger/<go id>.json` under its state folder.
   The record has the go id (random), the ask, the item, the target, What, the time, the client address, the page address and `used: false`.
   It also has `sent` and `reported` for each recipient, all false at first.
   `sent` is true when the message reached the recipient. `reported` is true when nate saw that it did not.
   The file lock `go-ledger/.lock` orders each ledger change across processes and threads.
   The server holds it from this record to the end of the List save in step 2.
2. The List closes the ask with the go id and logs “**Go** — nate: <what> → <agent>” (or **Approved**).
   On an unparked item, a plain Go clears Needs me and its sentence when no answerable ask or question stays open.
   A choice answer keeps the mark for a separate open sentence.
   When Go clears the mark, the same write saves a next-step notice for the producer.
   When the Go makes the item read, it also logs “Marked read” after the state change, as Mark read does.
   A later unread walk stops there, so a later Go on the same item can make it read again.
   The notice has the request id `<go id>-next-step`, so its delivery key differs from the key of the Go message.
   An item in another state keeps its state.
   The item becomes read only when it has no other unread change, such as an unread answer, an unread delivery or a newer update.
   When the save cannot confirm folder durability, the List reads the item again.
   If the ask holds this go id, the server keeps the record and continues.
   When that read fails, the Go is on disk. The page shows that the answer is saved and waits.
   If the save fails, the server reads the item again.
   If an ask holds this go id, the server keeps the record, and the page shows that the answer is saved and waits.
   If no ask holds this go id, the server removes the ledger record, and the page shows “The Go could not be saved. Try again.”
   When that read also fails, the record stays and the page shows “The Go could not be saved. Try again.”
   At startup and each minute, the server reads the item for each pending record. It removes the record when no ask holds its go id, and keeps it when the read fails.
3. The page applies the saved marks. The row can leave Needs me.
   The item log shows the recipient of the Go.
   An Approved box goes away.
4. The server answers the page, then sends the Go to the ask target through the List Tell sender.
   If the server stops between the answer and the send, it sends the Go at the next start.
   The `go-copies` duty holder gets a copy when the holder differs from the target.
   If the duty has no holder, the console owner receives the copy.
   The message names What and includes the go id and the check command.
   The message of a Go also gives the command that returns it. An approval and a choice do not get that line.
   The message includes any text from the box under `Nate's words:`.
   When the Go set Working, the producer gets one message.
   A producer that is a Go recipient gets the Go message with the next-step line at its end. The notice becomes sent with it.
   Another producer gets the next-step notice alone, through the List Tell sender.
   The server sets `sent` to true for each recipient whose send succeeds or returns `pending`.
   A `pending` result leaves delivery unconfirmed for that recipient, even for a Go without typed words.
   Only active staff receive messages and alerts. The failure line uses the saved name when the staff record has no name.
   The first stop, missing receipt after the last copy, or hard failure adds “Go not delivered to <agent>” to the log.
   The Go ledger saves `reported` for this log entry. The alert file holds the stop count.
   A hard failure triggers one immediate alert attempt, even after a stop below the limit.
   If the recipient leaves the staff during a group of stops, the next retry reports a hard failure.
   If the target left, the producer of the item gets one message. It says that only the target could use this Go, and to open a new ask.
   If only a reader of the copy left, the producer gets the typed words.
   The log says “Go not delivered to <agent>” once. When the producer has the message, the server sends no more alerts.
   If the producer does not get the message, the alert stays.
   The alert title is “List Go needs attention” or “List answer needs attention” for a choice.
   Each recipient has one log entry. A hard failure can trigger one more alert after a stop alert or a sender alert.

The green line stays while the Go ask is given, also after a reload.
When the target runs the Go check, the ask becomes running and the line goes away.
The Log shows “Go request is running — <agent>”. It then shows “Go request is done — <agent>: <result>” or the refusal.
The line uses the colors of the Done state.

**Retry Go delivery** uses the saved message and delivery key for each unconfirmed recipient.
The server answers **Retry Go delivery** and **Retry words** before the send. The page asks for the result with the new delivery key.
During the send, the open card shows “Saved. Delivery is pending.” in place of “Not sent to <names>.” and the button.
The server keeps the delivery key of each running send in its memory, by its item and request or ask (`ReviewLinksServer.item_sends`).
After a page load during the send, the page gets this key with the saved delivery. It waits for the result, and the open card shows the pending text.
A send that the List timer starts, and the first send of **Make top priority**, have no such key.
A held List action other than Tell also has no such key when the server sends it again. A Tell with words, a Go and an answer have one.
The retry shows the ask's **What** text beside the saved words and recipients.
An open or closed card lists both answer words and List feedback that still need delivery.
The page reads the Go ledger for a closed item when you open its card, or when its row shows a failed send after a page load.
When the item opens after a reload, the page reads the saved delivery and shows the retry button.
It also sends to any recipient whose original send failed.
The retry preserves the closed ask and the next-step notice state for each accepted send.

At startup and each minute, the server retries each Go and choice answer with an unsent message or unconfirmed words.
It uses the saved delivery key for each affected recipient.
It removes each record whose item shows no ask with its go id. When the item read fails, the record stays.
It does this before the List Tell recovery, so a resend to the producer carries its next-step line in the same message.
The Go recovery handles its next-step notice when the recipient still has an unsent message or unconfirmed Go words.
Only the Go path sends that notice, with the Go, also when nate presses Go during the start recovery.
When the producer is not a Go recipient, the List Tell recovery sends the notice alone.

`go_check.py <go id>` asks the server on the console host, `for_you.host`, with the caller's staff id from `staff.py`.
Thus the command uses the same ledger on natedev and on the Mac.
The server answers `go ok` only when all of these are true:

1. The record exists.
2. The List item has a closed ask with this go id, the same target and the same What.
3. The target is the caller.
4. The record is not used.

Then it marks the record used, under the ledger file lock, so a Go has one use at most.
When that write cannot confirm folder durability, the mark is on disk, and the server answers `go ok`.
A second use, another caller and an unknown id get one refusal line and exit 1.

The target runs the check directly before the action.
When no part of the action ran, the target sends `the_list.py go-result <item> <ask> --state not-started --result "<reason>"`.
When a part ran, the team or the target sends `done` or `refused`.
Another session, the team included, gets a refusal that names the target.
Only a Go can return. For an approval or a choice, the refusal names the kind of the ask.
`go_ledger.give_back` holds the ledger lock, then the List lock, in the order of the check.
It marks the ledger record not used first. Then the List returns the running request to given, with the same go id.
After a stop between the two writes, the List still has the request as running, so a check refuses the Go.
The same command then completes the return.
An older Go has no running state. After the same stop it is valid again, but the log has no row with the reason.
The card shows the green line again. The Log shows “Go request is given — <agent>: <reason>”.
The return sends nothing to nate.

Risks:

- The `caller` value is what the session says. A session that has a forwarded go id can name the target as the caller.
  morty and the List record both hold the go id. This is in the class of a session that breaks the rules on purpose.
- An agent that breaks the rules can post a Go from any device. The signed page token and the item log are the guards.
- The item log shows nate every Go.
A Go sends immediately.

### The Studio page

`/console/studio.html` shows the List rows with one picture tab for each producer.
The menu shows Studio with the Lucide `clapperboard` icon.
The page title is The Studio.
`list_page.render` provides the rows, filters, script and status line.
The Studio menu entry uses `list_page.waiting_updates` for its New badge.
The first news request moves the saved List seen set to Studio and keeps any unread updates.
The Delivered pill shows New when its count includes an unseen delivery.
The cached Studio page does not read the seen record, so a save of the seen record keeps the cached page.
The server reads the seen record for each Studio response and sends its keys in the `X-Delivered-Seen` header.
A navigation also gets the keys in the `data-delivered-seen` attribute, so the server compresses that page again.
The first read with no saved Delivered record saves the current deliveries as seen.
Clicking Delivered saves only the unseen deliveries that match the active filters.
The press removes New immediately. A failed save restores New and the retry message.
A second press saves only deliveries that have no pending save.
Each save keeps only the keys of current deliveries.
The Studio sends the server request token with the save.
The Studio treats an invalid seen record as empty, and the first read does not replace it.
Reloading or refreshing the Studio keeps the mark off until another delivery appears.
The Studio keeps saved acknowledgments when a List record cannot load.
The browser retries the Delivered acknowledgment automatically. The next refresh clears the mark after the save.
The Filter line follows the Producer picture tabs.
The Owner and Tag filters share the same picker as the item tags.
Click or tab to a filter to open its menu.
Type letters to find choices with those letters in order.
The menu marks the matching letters and shows the item count for each choice.
Use the arrow keys to move the highlight.
Press Enter to select the highlighted choice, or click a choice to select it.
Scroll to reach more choices.
The Owner picker keeps one owner.
Select × on the owner pill to restore All.
The Tag picker keeps each selected tag and opens the menu for the next tag.
Escape, a click outside the menu, or Tab away closes the menu.
When a filter loses focus, it clears the typed text.
A refresh keeps the focused filter's text, menu state and highlighted choice.
If a refresh removes the highlighted choice, move the highlight before you press Enter.
**Show all items** clears the filter text and focuses Owner with its menu closed.
The Tag menu counts items that match all current filters.
Search sits at the right of the picture tabs when the row has room, and the count line sits under Search.
Search and the count line move below the tabs when the row has no room.
The Top priority band follows these filters and scrolls with the page.
The band has 20 px of space above it and 20 px below it.
A render failure gives a 503 page with **The Studio page is not available.** and logs `review-links studio:`.

Saved Review links open the matching List item in Studio, even when the List hides closed items.
Review asks the server for the item when a link uses `#jump=` or `#item=`.
The server also checks these links.

- `/console/review.html?body=`
- `/console/review/attachment?key=`
- `/console/studio/card?body=`
- Console links with a Studio card in `at.studio`

The server uses the List rows and native records from the Review snapshot.
Studio groups the aliases of each old key. It checks every report, including its original key and submission scope.
It also checks native questions, investigation destinations and the keys in `reviews`.

1. Prefer an open item. Only Closed counts as closed.
2. Prefer an item that names the key in `reviews`.
3. Prefer the latest opening time.
4. Prefer the highest List number.

Text alone cannot link a record to an item.
If a closed question has no matching item, Studio opens the stored question in the read-only item view.
The question keeps its original record and gets no List number.
Other records without a matching item keep their original link targets.
Inline cards and embedded images still use their original content.

The cache keeps the submission origin of each closed question. It reads the body only when necessary.
Studio checks displayed numbers against active and completed records.
If two owners share a number, the link needs the owner to select a record.

The command `python -m scripts.production.obsolete_records destinations` prints a TSV row for each key and alias.
An alias without an item uses the destination of its source. A stored closed question opens read only.
The `import-closed` command reserves numbers for closed records.
The join commands use existing items and keep the source records.
The TSV columns are `kind`, `key`, `item`, `action` and `reason`. The only action is `join`.

1. Run `python -m scripts.production.obsolete_records join-plan FILE` to check the rows without writes.
2. Run `python -m scripts.production.obsolete_records join-apply FILE` to apply the joins.
3. Keep the original list and `FILE.recovery.json` together.
4. Repeat the apply command after an interruption.

The first apply checks every row before it writes the single recovery file.
A failed check prevents all writes. The tool never changes the recovery file.
Each join takes the List lock separately and checks the live item.
An existing link needs no write or source check.
The tool reports a link that someone removed, a changed source or a change between open and closed.
It continues with the other rows and returns a nonzero exit code.
Check the changed source before you make a new list file with that row.

Use `python -m scripts.production.obsolete_records join-undo FILE` to remove the links in reverse order.
Undo removes a link only if the tool added it and nobody changed that link later.
It skips missing links and links that existed before the first apply.
Undo adds a log entry. It never restores the item text.
A repeat undo makes no further change. Apply can add a link again after undo.
Both commands keep other edits, the unread mark and the close time. They send no notices.

Studio reads and saves linked cards at `/console/studio/card`.
An inline Question read also supplies the key of its List item.
The shared card save checks the token and revision before it writes the native record.
Studio shows the saved replies in the exchange.
Studio and Review use the same Waiting reason label and style.
New item saves the reason `<producer> answers this`.
While a Bug, an Investigation or a Proposal can get orders for a first answer, its card names the present agent of the orders in this reason. After the order goes to the next agent, the reason names that agent. Each report of an item has its own agent. If the order receipt of a report is unreadable, its card shows the saved reason.
The linked card of a report shows the reason with the same agent. It has no line `<name> will answer.`, so it also shows the reason while the List card hides it. When nate asks a List question on the report, the question replaces the report. The reason then names the recipient of the newest open List question. A Proposal shows the words of that question as its reason.
A card of a Question, a Bug, an Investigation or a Proposal hides this reason while it shows the line `<name> will answer.`
Each other reason stays. The List row and the Needs me row show no Waiting reason.
Staff commands still read and write the native records.

The Studio dialog and the New item command use `/console/studio/new-item`.
The Studio also uses this route when its page is unavailable.
Scheduled receipts show the List number as plain text.
Other verified List receipts link to the item in Studio and keep the other console frames.
New filings save the Studio card URL as evidence.
The URL opens the matching item or the original card inside the console.
Details uses the same URL form for saved Review links in Notes and other fields.
A failed Studio card save names the Studio page and card in the save alert.
The shared attachment handler serves saved images at `/console/attachment` and accepts the original attachment URLs.

Each row shows the item type as one icon before the title (item 941).
The Studio defines the type icons once. Rows and Type chips reference those SVG symbols.
The page has one title editor template. Each editable row supplies its signed request when the row expands.
Rows omit inactive flags when the browser uses absence as false. Rows omit empty request words.
The item tags appear below the title.
`the_list.item_type` reads the type: the stored `item_type`, else the report kind, else a question.
Only a record from before the type field can have none of these. It shows no icon until type-move gives it a type.
A failed change is a Bug and a validation is a Task.
Each new item gets a type. `the_list.py add` requires `--item-type`, and a producer changes it with `update --item-type`.
`the_list.add` gives a call with no type and no report or question the type word of its title, else `likely_type`.
A Studio filing takes the type of its kind or of its title word, such as `Enhancement:`.
A change review item is a Task, a scheduled item is a Task, and an account fault is a Bug.
A change of type only keeps the unread mark of the item, as a tag change does.
A Closed item takes `update --item-type` and stays Closed. Each other change to a Closed item needs a reopen first.
morty runs `the_list.py type-move` to give each item with no type its most likely type (item 753).
It writes nothing without `--write`, and it lists each item under its type.
`the_list.likely_type` reads the title with rule words, and type-move and the List 753 backfill both use it:
1. A type word before a colon, such as `Bug:`, decides. `Unstable test:` is a Bug, `Goal:` an Enhancement, `Job:` a Task.
2. A question, or a title that starts with "Should", is a Question. "Why" or "Find out" starts an Investigation.
3. A plan, a design or a mockup is a Proposal.
4. A true directive is a Task: "nate checks ...", or a verb such as Remove or Measure first, with no outcome verb.
5. A repair word, such as "no longer", "fails" or "fix", gives a Bug.
6. With no sign in the title, the backfill reads the commit subject lead: `fix` is a Bug, `feat` an Enhancement.
7. All else is a new or better thing: an Enhancement. No item keeps no type.
The status words of an old item do not count: they describe the work, such as a repair round, not the item.
The backfill gives each new change item its likely type; a change row that a unit files later is still a Task.
`page_frame.ITEM_TYPE_STYLES` holds the icon and color of each type for the rows and the New item dialog.
New and Queued use gray, Working uses blue, Delivered uses green and Closed uses dim gray.
The marks use amber for Needs me, purple for New answer, red for Blocked and violet for Paused.
A state pill is soft filled and has no outline (List 1088).
A bug or enhancement report shows `Since <time>` under its state: the time the item entered that state (List 406).

An expanded item shows a Lucide pencil after its title if the item is open.
Select the pencil to edit the title. The box opens with the cursor after the title and no text selected, so a first drag selects part of the title.
While you edit, the title box reaches left over the cells after **#** that share its line, so it shows more of the title.
On a phone the cells stack, and the box keeps its cell width.
A drag that starts in a text field and ends on the row selects text; it does not close the item.
Press Enter or select **Save** to save it.
Press Escape or select **Cancel** to discard the edit.
Save updates the row and shows the shared fading **Undo** notice.
Undo restores the previous title while the saved title still matches.
Both actions use the signed List update path and record the title change with source `nate`.
The request receipt lets the browser retry if it loses the response.

The detail of an item starts with **Description**: the ask in more detail than the title.
Until nate saves a description, it shows the report words, or else the words that filed the item.
The report section then leaves out the report words, so they show once.
The words of a published change show only in the change, not in the description or the report section.
The box shows at most eight lines and scrolls for a longer description.
An open item shows a pencil after the heading. Select it to edit the description in a text box.
Select **Save** or press Ctrl+Enter to save. Press Escape or select **Cancel** to discard the edit.
The save uses the signed List update path and records the `description` field with source `nate`.
The save refuses a description that changed after the page showed it.

The tabs are the List Producer filter: `record_table.chip_row('Producer', ...)` with `data-filter-row="producer"`.
The tabs use `staff:<id>` values and the `#producer=<id>` fragment.
All is first. Then each active producer that is not retired follows in name order, also with a count of 0.
A producer that has rows but no active staff row also gets a tab.
Each tab shows a picture with the name and the item count on it. A click filters the rows to that producer.
The counts change with the Owner, Show and words filters.

`studio_avatar_root` in `config/review_links.conf` names the picture folder.
A relative path is in the document folder of the List producer (`page.list.owner`); an absolute or `~` path is used as it is.
The All tab reads the folder `all`. A producer tab reads the folder named by its staff ID.
A picture has three files: `NN-64.webp`, `NN-128.webp` and `NN-256.webp`.
Each render lists each folder and picks one picture number at random for each tab. The page does not read `index.json`.
The `<img>` uses the 128 file as `src` and all three files in `srcset`.
A missing root, a missing folder, or a folder with no complete picture shows the initial of the name in a circle.
A page refresh copies the `src` and `srcset` of each `img[data-keep-src]` into the new content.
So a picture changes only when the page loads.

`GET /console/studio/avatars/<folder>/<NN>-<size>.webp` serves one picture.
The folder is `all` or a 36-character staff ID. The size is 64, 128 or 256.
The request gets the Tailscale, host and origin checks of a Review attachment request, and a failure gets 403.
Any other name, a link below the root, a missing file, or a file over 64 KB gets 404.
A picture goes out as `image/webp` with `Cache-Control: max-age=86400`.

On the Studio, `data-list-path` on `[data-list]` sets the path for row actions and item-state reads to `/console/studio.html`.
The Studio uses the shared HTML gzip response.
An old List page request redirects to the Studio with the original query.
The browser keeps the item fragment.
The console translates `page=list` and `at.list` to `page=studio` and `at.studio` with the same query and fragment.
When `page=list`, the console opens a valid `at.list` place first.
If that place is empty or invalid, the console opens a valid `at.studio` place.
If neither place is valid, the console shows the open Studio frame or opens the Studio home.
The news endpoint treats `open=list` from an old tab as `open=studio`.
Review and message links to List items open the Studio.
The old List path accepts the same POST actions, item-state reads and count reads as the Studio path.
Both paths use the same Tailscale, origin and form-token checks.
See [Undo after Send](#undo-after-send) for the actions that use the send hold.

The counts request reads the Question stores and checks their List handoffs in one pass.
If that pass fails, the server reads each showrunner separately to keep counts from readable stores.
The linked updates use the published Review records when their sources still match and they contain every requested key.
A changed card marks the snapshot as partial until the Review worker publishes a full snapshot.
Studio uses the disk projection while the snapshot is partial.
A missing key or stale source uses the full Review projection.
The server reuses that projection while its files, folders, staff and time zone match.
The source check tracks store discovery paths, folder aliases, and the exact reply proof for each submitted record.
Studio caches history from each production checkout's HEAD.
The source check tracks Git directory links and the attributes that affect the history patches.
Only the full read can assign an owner to a legacy Question with no recorded owner.
If a Question link is missing, Studio also searches the other refs for that link.
It remembers which links were missing while the sources of the full read still match.
An incomplete projection uses the existing disk read and bypasses the cache.
If a source changes during the read, the server returns the result and checks the sources again on the next request.

Each producer can name one top priority item with the `top_item` List number in its staff row.
`top_item_revision` identifies the current assignment.
A tool call that sets the current item keeps its revision.
`list_page.top_priority_mark` reads the mark at render time.
An item is the top item when it is open, its producer is an active producer row, and that row names its number.
A Closed or missing item reads as no top item, and the page writes nothing when an item closes.
A flag before the title marks the top item in its row, also on the All tab.
The top item has the **Clear top priority** button.
Each other open item of an active producer has the **Make top priority** button.
An item of a retired or unknown producer has no priority button or flag.
`list_page.top_button` places the priority button beside Close and Mark read in the shared form.
**Make top priority** posts `top` and replaces the producer's top item.
Studio updates the band, both row flags, and the button labels as soon as the user presses the button.
The save reply confirms the change and renders one band from the saved item and its producer.
Studio restores the previous display when the save fails and shows the save error.
Clear needs a signed form from the save reply or the next snapshot.
If another send uses the card, Studio waits for that send before it refreshes.
**Clear top priority** posts `clear-top` and keeps the unsent words.
To clear item L1 from Bash, use `the_list.py top-priority --id L1 --clear --user-words "<nate's words>"`.
The Bash command saves nate's words in the item log.
In the new model, `the_list.py top-priority` shows the same calculated Plan state as the row.
The Studio form signs the producer and the priority revision it displays.
The List writer checks the signed producer while the item is locked.
The staff writer checks the item number and revision under its record lock.

The band appears on a producer tab and stays hidden on All.
It shows the Top priority label with the flag, a link with the item number and title, the next step, the state, and the ETA.
Click the link or press Enter while it has focus to open the item and save its place in the address.
The link uses the same filter rules as other item links to show an item outside the current results.
The title keeps its usual color and weight and uses the same hover and focus style as other item links.
A refresh keeps focus on the same top item link. If that link is gone, focus moves to Search.
A producer with no top item shows **No top priority item** and **Open an item and click "Make top priority".**
The Studio snapshot supplies the bands and row flags.
When Close reports Closed in the reply or readback, Studio removes the item's bands and flag before requesting a snapshot.
Studio also updates the row and blocks form submissions when the panel reopened during Close.
Studio keeps the reopened panel's draft.
A Closed readback without the scoped Close receipt keeps the draft and reports that the save is unconfirmed.
When the user presses Clear, Studio shows the empty band, removes the flag, and changes the button to **Make top priority**.
Studio retries Clear once with the original signature if the first reply fails to confirm the save.
It does not retry after “The server did not confirm the save.”
The next accepted snapshot shows later changes.
Studio requests a snapshot after Close, a priority change, or a recovery read for either action.
A save makes earlier snapshot replies stale.
A Clear request keeps its form disabled until Studio applies a snapshot.
Studio keeps the draft and requires words for Tell and Ask.
The page renders one band for each top item and one band for no top item.
The Producer filter sets `data-selected-producer` on the list root.
The snapshot includes CSS rules for each Producer tab.
The rules show the matching band when the user selects a tab.
A matching band hides the empty band that follows it.
The Later menu and keyboard focus on an ETA field set `data-park-overflow` on the table wrapper and row group.
This attribute lets the picker and full ETA extend beyond those containers.
Dialog state on the document root controls scroll lock, the scrollbar gutter, and scroll anchoring.
`CONSOLE_DOCUMENTS` maps the Studio path to `list` for screenshot capture.
The New item button and the List store use `page.list.owner`.
Saved New item requests with either page name use the same List filing path.
`page.studio.owner` sets the owner when the console shows the Studio as unavailable.
The Studio uses the List status age limit and has no `status.studio` key.

#### Org chart view

The **List** and **Org** buttons switch between the List and the org chart (Lists 1103 and 1239).
The buttons have equal widths in a 32 px high switch.
The switch sits at the right end of the Live status row.
In a narrow window, the switch has its own row below the status.
The browser keeps the view and the open person in `localStorage` (`studio-view`, `studio-org-person`).
In the Org chart view, the page hides the List filters and rows. A List refresh keeps the switch and the chart.
The Org chart uses the same sticky header as the List. At phone widths, only the title stays in view.
The body holds the current view. The switch updates the pressed state of both buttons.
`org_chart.py` builds the chart. The browser reads it from `/console/studio.html?org-chart=1&person=<staff id>`.
The chart fragment includes inline type icons so it also works in a Studio tab without the shared SVG symbols.
It reads the chart again at each Studio refresh, but not while a drag or a save is in progress.
If the first read fails, the view shows "The org chart is not here yet, because <reason>. You do nothing." The reasons are the same as for a save.

- Each active producer has a column with its picture and the count of its own queue.
- Columns go in the order of the producer tabs of the List view (`list_page.staff_order`): by the shown name.
- `producer_map.producer_for` gives the producer of each showrunner and unit. The page adds no map row.
- A showrunner shows under its own producer. It also shows under the producer of each of its shown units, with only the units of that producer.
- A unit shows only when it owns an open item. A unit with no active showrunner stands at the showrunner level.
- A member with no producer shows in one last column, **No producer**. The column shows only when it has a member.
- The chart counts the rows in each person's queue. It sorts people by count, then by name.

Each producer, showrunner, and unit has a Run switch. A press starts `agents pause` or `agents resume` in the background.
The switch changes at the press. No press disables another switch.
The server runs one command at a time, so the page sends the presses in order.
The column shows a count and a progress bar while the command runs.
The other switches of the tree change when the command reports each member's state.
A failed command puts its switch back and shows the reason above the chart.
A paused member appears grey. A member paused with its parent has a disabled switch.

A click on a person opens its queue under the chart. A second click or the fold button closes it.
The old queue closes at the press. A failed read opens the old queue again and shows the reason above the chart.
The old model uses `the_list.owner_queue` and `the_list.queue_json` for Working, Queued and New, in that order.
The new model uses `owner_work.read_many` for the counts and the open queue.
It counts a Plan by the state of its members across all owners. It excludes Delivered work.
The new model shows and counts Scheduled rows between Queued and New.
The right end of each Scheduled row shows the start time or the repeat rule and the next start time.
The chart hides empty parts. An unreadable order file stops only that owner's queue from opening.

- Each row shows the item number, the producer, the top priority flag, the type icon (`the_list.item_type`), the title and pills for the state mark, New answer and Parked.
  New answer shows one time, in the color of `list_page.MARK_TONES`, also when it is the state mark.
- A blue bar runs along the left side of the whole open queue.
- A Working row shows its ETA. Marks show with the row in its saved queue part.
- In the new model, a Queued Plan follows the other Queued rows. It has no grip or place.
- Drag a grip or press Arrow Up or Arrow Down on it to move a row among rows with grips.
- A New row has three buttons: **Bottom of queue**, **Top of queue** and **Start now**.
- The item number switches to the List view and opens the item.

Each action posts the signed List action body with one of the actions `queue-bottom`, `queue-top`, `queue-move` and `queue-start`.
`queue-move` puts the item before the row that the words name. Empty words put it after the last row with a grip.
With the new model, nate can drag a Queued item to any place in the owner's queue, across List folders.
Before a drag or **Bottom of queue**, the server appends missing Queued items to the saved order by item number.
It leaves out Plans and Questions, because they have no place in the queue.
This keeps the order that the page shows until the move.
**Start now** gives an item without a date the ETA **No ETA yet**.
Start now sends the owner the words `Studio: nate started item N from your queue.`
The item log shows this message as **Start message for**, **Start message sent to** or **Start message could not reach** the owner.
The message does not count as words of nate.
When the item has no time, the message gives the owner a `the_list.py start` command to set its ETA.
Each action moves its row at the press: Top and Bottom of queue into Queued, Start now into Working.
A failed save puts the row back, shows its reason in the queue head and reads the queue again.

#### Messages from an owner move

The item log shows one entry for the message to the former owner.
The delivery result replaces the waiting state in that entry.
For example, the log shows one of these lines before the message text.

- Message for workqueue — Owner move
- Message sent to workqueue — Owner move
- Message could not reach workqueue — Owner move

Studio excludes this message from **Retry words** and does not forward it to the producer as words of nate.
The answer to the Plan check shows the time in the user zone in the same format as the log.

#### Move question history on a copy

1. Copy the records to a private directory. Keep the paths relative to the home directory.
2. Include `.local/state/showrunner`, `.local/state/message/review-asks.jsonl`, and `.local/state/staff/staff.json`.
3. Include the delivery files and image records under `.local/share/review-links`.
4. Include the Question notes in `rust/hanadocs/issues` and the tables in `rust/hanadocs/change-review`.
5. Select a separate private directory for the archive and reports.
6. Run `scripts/lib/py -m scripts.review_links.move_question_history --root COPY --output REPORT`.
7. Check `counts.json`, `no-destination.json`, `destinations.json`, and `failures.json` in the report directory.
8. Repeat the same command after a write failure. Keep the original `history.zip`.

The tool makes one archive before it writes any List item.
It includes the staff file when present and refuses symbolic links in the copy.
It checks the sources against the archive on each retry.
The saved source path in a List item identifies the original destination on a retry.
The tool reports ambiguous history matches and continues after each invalid JSON line.
The tool keeps all sources. It sends no messages.
It checks saved List references, filing reservations, review keys, delivery paths, and owner records.
Each log line with a question counts as one record. Each picture question counts separately.
Each delivery file and each Question note counts once.
The moved count covers records that reach items without question history.
The merged count covers records that reach items with question history.
The tool reports missing or conflicting destinations separately from write failures.
The home directory requires `--live`. The live move needs a separate order after phases 2 and 3 reach main.

#### Question and answer inventory

Review and Studio use the List conversation when they can verify the link to the List item.
Staff and Studio store each new question and its registration on the List item.
Review resolves an owner and Q number to the List item through the owner index.
Older questions keep their original reply address until phase 4 of List 2973.
A new Ask sends a reply command that names the List item and its question ID.
The List item holds the new words and the send intent before the server starts delivery.
To check older records in a private copy, run
`scripts/lib/py -m scripts.review_links.prove_list_conversation <List directory>`.
The command prints each checked item and identifies the items that need their legacy records.

Run `./scripts/lib/py -m scripts.review_links.answer_sources count` to count saved questions and answers.
The command reads staff Questions, sent Question and scoped replies, inline List answers, and picture answers.
For each source, it prints the number of records, exchanges, read and unread answers to Nate, and records with and without List links.
It checks each List link against the saved List items and prints each broken link.
Go, Approval, verdict replies, and chat transcripts are outside this inventory.

`answer_sources.read_exchanges` keeps the source key and exchange ID with the direction, participants, words, times, read state, and List links.
Follow-ups share the source key of their original Question.
The reader preserves missing times and reports answers whose read state is unknown.
The command reads the existing stores and reserves no List numbers.

Run `./scripts/lib/py -m scripts.review_links.answer_sources migrate` to preview List filing by source.
Add `--apply` to file the exchanges and print their List numbers.
Each source question has one List item.
Follow-ups use that item and keep their own read state.
An ordinary List item that receives an exchange keeps its state and links.
A source files when one of its exchanges is open or has an answer.
The item then also gets the closed original question, so its title and state come from that question.
A closed staff question with no answer in any exchange stays outside the migration.

Run `./scripts/lib/py -m scripts.review_links.answer_sources move-open` to preview the questions that move.
Add `--apply` to file them with the live List route and print their List numbers.
The command files each open staff question and each open sent question that has no List item.
A sent question with a native receipt files as a new item, as a live send does.
It also adds the missing exchanges of a question that the List holds only in part.
It also closes a **Working** question to Nate whose original question is closed and that has no open exchange.
A second run finds nothing to move and changes no file.
Review hides each moved question.

#### Question items in the Studio

The List saves the question kind and native source key when it files a question item.
One resolver finds the List item for a staff question or a submitted question.

1. Use the submission's List reservation if it exists.
2. Defer to Studio Send if it owns a routing decision that is still pending.
3. Use the exchange's new-item reservation if it exists.
4. Use the question link in the List item's creation log when it identifies one item.
5. Use a Review move marker that matches the number and source of one saved Question report.
6. Use the original List link from a verified transfer receipt when it identifies one item.
7. Use the exchange's saved linked-item reservation if one exists.
8. Stop if the history requires a verified destination and the earlier steps give none.
9. Use a unique current link if the question has no such history.
10. Allow a new item when the question has no destination history or current link.

A submitted question's native receipt counts as history during migration.
Live filing can still use the current link or file a new item for an untransferred submission.
An ambiguous link or a move without verified proof leaves the question unresolved.
A Question report filed by `move-review-waits` keeps its ordinary List workflow.

- `_native_question_exchanges` calls the resolver during both staff and submitted question planning.
- `_reload_review` uses that path again during apply and live Review filing.
- New questions use the List writer. A private Q record holds the conversation when the List has no keeper.
- When the keeper returns, recovery reserves one List number and moves the conversation with its replies.
- A retry keeps public messages and adds missing private messages before it updates the Q number link.
- Recovery reports each invalid registration or conflicting message and continues with the next question.
- A registration without an `asked_by` field stops recovery of the remaining questions.
- If the private question was withdrawn before publication ends, recovery keeps the open public copy.
- If a refusal cannot get a Q number, filing fails and the refusal stays pending.
- Legacy Question notes use the resolver in `file_saved_question` and `file_list_submission_question` until List 2973 phase 5.
- `move-review-waits` calls the resolver under the question and exchange locks before it files a Question report.
- `_keyless_question_origin` and the final migration pass call it through `_resolved_question_origin`.

The move defers a question if a List filing already owns its destination.
An unreserved route is pending while it is valid, unavailable, or skipped with a pending first notice.
The move writes no marker while Studio needs to finish the routing decision or save a filing receipt.

Find unresolved completed questions in Review under **Done**.
The Studio displays a keyless row as an ordinary item and logs that it needs a source key.
The loader preserves the saved row and assigns no source.
Apply reports unresolved keyless rows and continues with other rows.
Replies on Changes, Bugs, and Investigations keep the ordinary List workflow.
A question to Nate starts in **New** with the **Needs me** mark and appears under **Questions**.
**Answer question** opens the answer window in the item.
After Nate answers, the item shows **Working** until it closes.
Before Nate answers, the asker, the asking unit's parent showrunner, or the item's producer can close the question in any state.
After Nate answers, only the asker or the asking unit's parent showrunner can close the question.
Clear the **Needs me** mark before you close a question outside **New**.
An unread reply stays unread when the question closes.
To close a filed question that no longer applies, run `the_list.py close --id L<n> --words "<reason>" --source <name>`.
Use one nonempty line for `--source`. Omit the clock time and the log separator ` — `.
The command checks permission under the source and List locks.
For an open source, one write saves the withdrawal, the closing words, the List destination, and the caller.
If that write fails, the List row stays open and Nate can still answer.
If the source is already closed, the command saves the same details before filing.
After the source write, ordinary filing or a retry saves the closed exchange and the closing words together.
The **Closed** log entry on the List credits the caller for the closing words.
The **Closed** log entry records the name of a non-producer who closes the item. Studio omits this field.
If filing leaves the row open after withdrawal, any caller with close permission can finish it with the saved words.
The log names the caller who closes the row after another caller saves the withdrawal.
If ordinary filing saved the closed row before the receipt failed, the retry keeps the row's closing words.
A retry keeps the saved words while the close needs a List write, receipt sync, or notice receipt.
If you supply different words during recovery, the command shows the saved words when recovery completes.
After the close completes, the command refuses different words.
After filing, the asker receives one notice if the withdrawal names another caller and the asker has a staff row.
The notice names the caller who withdrew the question and includes the item and saved words.
Skipping a repeated run sends no close notice.
The notice uses the source saved with the close to name whose words they are.
A notice failure leaves the close saved. Repeat the close to send only the notice.
The notice uses the same delivery key on each attempt.
A type edit requires a receipt for a due notice so the close command can still retry delivery.
If the source question is missing or the exchange ID or asker differs, ask the List producer to check the linked records.
If two questions claim the same initial answer, ask the List producer to resolve which question the reply answers.
On a retry with a matching receipt, the command syncs the receipt directory before it removes the recovery record.
The command syncs the directory again to save the removal.
If this sync fails, the command restores the recovery record with mode `0600`.
The withdrawal records whether the item was **New** when the close passed authorization.
On a closed row with an unfinished receipt, the producer can retry their own saved close.
They can also retry a close that began in **New** if the asker did not close an earlier withdrawal.
For older withdrawals, the command checks the List log for the prior state.
Studio and producer edits preserve the question type until filing confirms the saved close.
If the initial exchange closed without an answer, a type edit verifies the exchange receipt and syncs its directory.
The edit clears the exchange journal if every entry matches the saved row and receipt.
A filing can close a **Working** question to Nate when the original question closes. A reopen keeps the item open.
A question Nate sends from **New item** starts in **Working**.
Send and restart recovery file the question with the stable request key from the locked submission.
They keep the original keeper and number for a reserved row.
They check the current keeper under the question filing locks for an unreserved route.
If a keeper is active, they file the question and verify the native source in the saved row before claiming the notice.
Both paths use the locked resolver and `scan_list_records`.
The scan reads closed rows and supported legacy rows that lack a source key.

- **Found**. Send and recovery verify the saved native source before claiming the notice.
- **Reserved**. Filing resumes at the saved keeper and number.
- **Absent**. A complete scan without a destination permits allocation or the allowed fallback.
- **Studio pending**. Other writers wait for Studio to finish its filing.
- **Incomplete or unresolved**. Filing and the notice stay pending. Recovery logs the failure.

Review moves, report filing, exchange filing, and migration apply also use `scan_list_records`.
List scans and filing checks identify a row by its resolved List folder and number.
Aliases share one row and one folder lock.
The Studio maps alias keys to the displayed row for queries, saved links, and refreshes.
Retries use the keeper saved with the reservation or receipt.
A legacy number can use verified source evidence to recover a former keeper.
A link to the reserved number in another folder keeps filing and the first notice pending.
A link to another number leaves the reserved destination in use.
The fallback preserves the route for recovery if the keeper returns before the claim.
The pending delivery marker remains if row verification or fallback saving fails.
A reply to the native question or a Studio follow-up changes the item from **Working** to **Answered**.
An open question card shows **Make it a work item ▾** after an answer to its own source exchange or a Studio follow-up.
The menu also shows under **Needs me**, after **Mark read**, and on **Delivered** and **Closed** questions.
The open question item shows the words of the question one time (List 1029, nate 2026-12-01).
The question card shows the question, so the body omits a description with the same words.
A latest status that is empty or repeats the question shows `Answered by <name>.` or nothing.
When the lead question card shows an answer, the item omits a written Latest status that only repeats it (List 1678).
A status repeats the answer when each word it adds, except words such as "answer" or "specifies", is in the question or the answer.
A sentence start that only says who answered and when, such as "`<name>` gave the answer on Nov 29 at 16:40 EST", adds no word.
The rule matches the form of the sentence and has no list of names.
A status with new facts stays.
The log omits each field whose value is the question or its start.
The open item uses the row for the State box (List 1030).
The menu lists Bug, Enhancement, Investigation, Proposal, Efficiency and Task.
The first five choices convert the question immediately and send no notice.
**Task** shows the question owner under **Where it goes**.
Use **Change** to select another assignee from the New item choices.
Press **Make it a Task** to confirm the assignment.
The Task keeps the producer and uses the assignee as its owner.
If the assignee is a unit, the Task records the unit name. Otherwise, Studio clears the unit field.
Studio sends the assignee one notice with the item number and the question and answer.
If the save fails, Studio restores the question and shows the error.
The menu opens next to its button and fits inside the browser window.
A choice keeps the item number, its words and its log.
The item saves the chosen type and moves to **Working**. Its unread mark clears.
An open linked card immediately shows the saved type icon, title and tags.
Efficiency saves the **Proposal** type and adds the `efficiency` tag.
Bug and Enhancement put the kind before the title, for example `Bug: <title>`.
Investigation, Proposal and Efficiency add the tag of the same name.
The converted item has no conversion menu.
An older conversion could leave a stored **Question** type with no question source.
The card uses the stored type and has no conversion menu in this case.
Question rules follow the item's current type (List 1102).
An item with a type other than Question keeps its question record but follows the ordinary item rules.
An answer does not set **Answered**, and **Mark read** does not close it. A reopen passes.
When nate asks a follow-up on an **Answered** Question, Studio saves **Working** and shows **Answering**.
The row names the recipient while nate waits for a reply.
A question item that waits for its first reply also shows under **Answering**.
A closed staff question with an open follow-up files in **Working**.
An unread reply puts a question item under **Answered** unless a follow-up keeps it under **Answering**.
This includes **Closed** questions and questions with the **Needs me** mark.
**Mark read** clears a reply mark. An answer from Nate also clears the mark of each earlier reply.
An answered question leaves the page and the counts at once and stays hidden until the next refresh brings its saved state.
The reply mark stays when the asker or producer closes a question to Nate.
The **Answered** filter includes parked question items with an unread reply.
An **Answered** item shows the words box and **Mark read** even when another question awaits a reply.
An **Answered** Question offers **Mark read** after its unread mark clears.
**Ask a follow-up** appears in the button row whenever nate can ask a follow-up.
It names the available item owner or the List producer.
**Mark read** with words and **Tell** use the same recipient.
Studio shows each saved question time and answer time once.
The follow-up heading shows “Question from nate” and the time before and after the reply.
**Mark read** and **Tell** can close an **Answered** Question with “Read by nate”.
An open agent question or an unseen reply prevents the close.
**Mark read** closes a Question from nate even when he sends words.
For a Question to nate, **Mark read** saves **Working** while a question waits for an answer.
It also saves **Working** if a new ask or park came after the shown update.
Otherwise it closes the Question, even with words.
**Tell** alone keeps the state while a question or ask waits or a park remains active.
An expired park permits the close.
**Tell** also keeps the state if Studio cannot confirm that the page showed all linked replies.
Other actions that mark replies as read keep their own state changes, even when nate sends words.
A new unread reply reopens a **Closed** Question under **Answered** with **New answer**.
Studio refuses **Mark read** with words if the owner changed after the form opened.
Studio keeps the request while it waits for confirmation.
Studio checks the save receipt. It reports a save fault when the server confirms that the save failed.
After a restart interrupts a held Mark read, Studio checks the List receipt.
A missing receipt confirms that the interrupted Mark read did not save.
A saved receipt clears the unknown outcome message.
Studio applies the receipt to the open dialog for that item, including a dialog that the user reopened.
The ask or park log entry saves the previous update fingerprint.
**Mark read** accepts the previous update fingerprint when only asks or parks changed after the form opened.
When **Mark read** closes the Question, it clears all unread updates.
The Closed card hides ask controls, and Console counts no unread update for the close.
When **Mark read** leaves the Question open, it reads the shown reply and keeps the newer ask or park unread.
The Log shows an **Unread** tag on each ask or park line that Mark read kept unread.
Studio refuses a reply that the form did not show.
When Studio refuses a stale read and a reply is unread, it says “A new answer arrived. Read it, then press Mark read again.”
When Studio refuses a stale read with no unread reply, it says “The question changed. Read it, then press Mark read again.”
The asker can close a question in **Working**.
The asker or the item's producer can also close an unanswered **New** question.
**Tell** sends to the question owner. **Ask question** sends to the recipient named in the form.
When the recipients differ, each button names its recipient.
The browser keeps those words until it receives confirmation of the save.
If Studio confirms a refusal, it keeps the draft and says that the words were not sent.
The saved request keeps one delivery record so a retry sends the same words only once.
The List checks question state changes when it saves the item.
The Park control for a Working question shows the parking choices and omits the schedule fields.
The Studio uses the same row and **Working** badge for questions and other work.

Migration keeps open questions waiting for Nate.
It moves Nate's questions with an unread reply to **Answered**, including a closed question.
It closes questions Nate already answered and logs “Closed when questions became items”.
Conversion saves the read marks for individual replies that the legacy List acknowledged, including through Park or Close.
The saved marks keep those replies read when migration runs again.

New questions and answers use the same writer after the source saves.
The writer keeps the source key, exchange ID, and question and reply origins.
A reply uses a tag, a verified log event, a slot answer, or a native record answer.
An unanswered exchange records that it has no answer.
A slot question uses its source key and question ID.
An anonymous log question needs independent evidence to share that ID.
A native Question keeps its saved pairs even when a reply cannot claim a log event.
A unique request interval can supply reply metadata when saved tags and other stronger evidence permit the match.
A submitted Question can use its original question for the first owner reply.
A closed staff Question can recover one log pair from its saved reason.
A legacy Bug can use its original question when one owner reply matches the saved answer before a later request.
A different earlier Investigation reply requires a later verified question and reply that match the saved answer.
One verifier selects the log replies and the current slot answer for filing and Review.
One verifier reads the source owner, terminal events, slot state, saved pairs, tags, and reply digests.
It reports verified ownership, conflicting evidence, or missing evidence.
Approval, decline, or supersession ends the request for every type of reply proof.
Feedback or a replacement question also ends the initial submitted Question request.
Each submitted Question and Investigation reply must match its owner.
An open slot cannot supply proof of an answer.
A reply identity uses its resolved author ID, time, and words.
The writer checks the complete source, including saved and pending rows, before it saves an exchange.
When multiple exchanges claim one reply identity, the writer leaves those exchanges unresolved.
A Change slot answer can file without a known author.
An unknown author matches any author when two replies have the same time and words.
The slot answer and its competing replies stay unresolved when they match.
If an Investigation restores its original answer to the log, Review uses the verified log position and keeps the saved binding.
A conflicting or unverified log reply stays in Review.
The native question and answer can still file when the log association remains unresolved.
A verified exchange keeps its filed ID.
New anonymous log exchanges use a digest of the prompt, its time, and the reply event.
Verified Feedback replies remain in Review outside the unresolved question count.
The preview reports each unresolved reply source and its reply count.
The preview and migration log also list unresolved question destinations and keyless rows.
Review keeps an Investigation or native Question visible while an outgoing question needs action in Review.
Review also keeps the card visible while a reply remains unresolved.
Review requires matching `.saved` receipts for the verified List exchanges that cover the question and replies.
Review hides a moved report only when its readable List row matches the source, report kind, and destination.
Review counts and card refreshes use the same check as the table.
Review keeps the source visible if the List row is unavailable or fails verification.
An Investigation or Bug move saves its mode in the native record before it writes the List row.
It saves the selected destination before it publishes the row.
Review keeps the card visible and refuses actions while the move is pending.
Review hides exact reply copies when the List has matching receipts.
The move command resumes the saved mode and verifies the source, report kind, and destination.
One native save records completion and clears the pending move.
Older pending Bug moves stay visible in Review until verification succeeds.
An Open Change with one verified slot answer on the List can move to the List when the answerer is unknown.
A later slot change leaves the filed reply binding and answer text intact.
A filed question can receive an answer or close after withdrawal.
The writer also updates read state and verified question metadata.
The writer rereads the source under its filing lock.
The List allocator records the destination before it advances the counter.
Allocation recovery saves the counter and the source reservation before it removes the journal.
Fresh creation can recover allocation metadata without reading List rows.
A durable marker identifies a counter that contains only exchange allocations.
An older journal can restore a missing marker when the folder is empty and the counter equals the reserved number plus one.
A rejected batch keeps that marker. A corrected batch can reserve new numbers but cannot reuse a reserved number.
Publishing a row clears the marker so an initialized folder cannot accept a second batch.
Source recovery checks the complete List before it writes the reserved row.
The writer saves pending exchanges before it writes the List item.
A new unread Review answer adds one log entry with its words, time, and author in the same save.
The Studio shows **New answer** on the row and includes the item in **Answered** while a reply is unread.
Mark read clears the mark and keeps the log entry.
A reply to a question asked on the List keeps its existing route.
A retry uses the recorded destination and pending exchanges.
A repeated Proposal or Efficiency reply can finish filing after the reply saves.
A retry keeps the saved answer entry and its read state.
Old bindings keep their encoded form for receipt checks.
Migration rewrites verified bindings in place and issues receipts after the new List data is durable.
An unverified Investigation binding remains visible in Review and requires a separate repair.
Review keeps the answer visible if the List receipt write fails.
A successful retry saves the receipt and hides the Review copy.
Review reads the List file without taking the writer lock.
A failed pending exchange read leaves that card in Review.
A unique reply digest can verify a moved log event.
Review locates a moved log question in the verified reply's request interval.
A new reply uses its digest as its ID when a saved reply owns the position ID.
The handoff hides each filed reply in the card body and log.
Review keeps separate decisions and unread replies that remain in Review.
Old links to a filed Review answer open its Studio item.
Use **Answer question** on a Studio item to answer an open staff question.
If **Your words** is blank, **Answer** sends the selected choice.
The Undo toast shows **Saving.** while the Question card waits for the save.
If the server refuses the save, the card shows the reason.
The card keeps the notice, the words, and the selected choice when it reloads in the same Studio view.

### Workflow page

Select Workflows after Studio in the console menu to open `/console/workflow.html`.
The shared heading shows the page owner and the New item button.
The workflow examples make no changes to the List.
Each request reads `config/workflow.conf` for the tabs, item types, steps, words and mark icons.
The examples in `scripts/review_links/workflow_page.py` use fixed names for these words.

Select a workflow and an example in the Show row.
Use Play, the arrow buttons or the arrow keys to follow the item.
The address ends in `#<workflow>/<scenario>/<step>`. The first step is zero.
For example, `/console/workflow.html#code/normal/1` shows the second event.

### Mockups page

`/console/images.html` shows registered images with their instructions, oldest first.
A new image goes to the end, so the cards above it keep their places.
The console lists it as **Mockups**, with the Lucide `image` icon.
Use `/console_shot` on natedev to compare a Builds page element on local `origin/main` and a branch.
The command makes each page with the template and the code of its own commit, so a change in a shared page file shows in the picture.
The command uses one clock and one private reading. For feed changes, supply separate readings with the same `read_at`.
It writes `before.png` and `after.png` outside the build queue in a scope.
`command.memory_max_gib` in `config/detached_runs.conf` sets the memory limit of the scope.

A showrunner or unit uses one command to register an image, a pair or a sequence.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py register (--image PATH [--two-halves] | --before PATH --after PATH | (--image PATH --name "NAME")...) --title "TITLE" [--purpose "PURPOSE"] [--changes "CHANGES"] [--decision "DECISION"] [--look-for "POINT"]... --owner STAFF_ID (--change ID | --phase ID) [--list-item L<n>]
```

- The Console checks the title, Look for lines, picture names, and three review answers as one caption.
  Each line describes what Nate does and sees without prior knowledge.
  The fixed check refuses other List numbers, phase IDs, and internal terms. The same refusal names the title limit and the model findings.
  The next caption that keeps the fixed rules and the limit is stored.
- Name the action and its result in the title. Give one `--look-for` for each additional point the user needs to check.
- Supply the answers to **What is this for?**, **What changes?**, and **What do you decide?**.
  The record stores these answers as `purpose`, `changes`, and `decision` in `review_brief`.
  The card shows the answers above the picture. The card skips blank and missing answers.
  A card with answers and a List link shows the List number and title below the picture title.
- `max_chars.image_title` in `config/review_links.conf` sets the title limit. The default is 80 characters.
- `scripts/review_links/reply_shot.py <markdown> <columns> <png>` renders a Markdown reply in the Claude Code terminal.
  It resumes a placeholder transcript in Xvfb and xterm, so no model call happens.
  It cuts the shot at the first blank band of `reply_shot_gap_rows` pixel rows, so the page shows readable text.
  `config/review_links.conf` sets the wait, the terminal rows and the band height.
- The owner is the staff id that made the image. The command refuses an id that is not in the staff record.
- The command accepts `.png`, `.jpg`, `.jpeg`, `.gif` and `.webp` files.
- Use `--image` alone for one `.mp4` or `.webm` video. Pairs, sequences, two halves and change images require pictures.
  The server streams the file and accepts one byte range for a seek.
  The card shows the first frame. Press **Play** or **Pause** to control playback.
  Move the time bar to select a time. Press the video to enlarge it. Press it again or press Escape to close the large view.
  A refresh keeps the video, its size and its playback state for the same card and file.
  A failed request pauses the video and keeps its place. **Play** loads the video again.
  If the first load fails, the next refresh loads the video again.
  If the file is missing, its text stays. Each refresh asks for the file, and the video returns when the server sends it.
  The error text shows for a missing file or a file that the browser cannot play. A refresh does not load a file again that the browser cannot play.
- Use one nonempty line for the title and one for each point.
- Use `--two-halves` for a single file with two halves other than before and after.
- A sequence shows a workflow as two or more images in order. Give one `--name` for each `--image`, in the same order.
  Each name is one nonempty line within the title limit, and it gets the fast check.
- The command runs the fast check and the model review before it copies the image.
  The model receives the title, the look-for points, and the image layout.
- Use `--list-item L<n>` to link the picture to a List item.
  Registration searches the current and old List folders.
  The picture record stores the List id and its keeper id.
- It copies the image to `<review root>/images/<12-hex id>/image<suffix>` with a private `.review-link-image.json` record.
  The record stores `title` and the `look_for` list. It also stores the full text in `caption` for older services.
  The page uses the full `caption` as the title if the record has no `title`.
  A pair copies `before<suffix>` and `after<suffix>` to one folder with one record and one id.
  The record keeps the after image in `file` and the before image in `before`.
  A sequence copies `image-1<suffix>`, `image-2<suffix>` and on to one folder with one record and one id.
  The record keeps the first image in `file` for older services, and each file and name in order in `sequence`.
  The page leaves out a record whose sequence has fewer than two named images or does not start with `file`.
  It builds the folder under a private draft name, then renames it, so the page never shows a partial image.
- A new registration replaces each older copy with the same owner, List item and title.
  The command removes an older copy only while it has no answer and no question, and prints `replaced <id>`.
  The removed copy keeps its answers file with `replaced_by`, so an answer to it names the newer copy.
  A link to that copy opens the picture at the end of the replacement chain.
- It prints the image file links (before, then after, for a pair; each image in order for a sequence) and the image's own console link:
  `http://<host>:<server_port>/console/?page=images&at.images=%2Fconsole%2Fimages.html%23image%3D<id>`.
  `console_paths.console_place_query` builds the query from the console's place key.
- The server serves the copy, so the user never needs the source path.

A card with an image shows these parts in order.

1. The full title in normal weight at the List title size. The title wraps when it exceeds the card width.
2. The optional points as bullets in the secondary text color.
3. The details with aligned labels for the owner, subject, and time.
4. The image link. A pair shows both images under **Before** and **After** labels.
   A sequence shows one image with its place and name, such as **2 of 5** and "Builds: the run queue".
5. The **Feedback** field. `feedback_rows` in `config/review_links.conf` sets its height.
6. The **Approved**, **Send Feedback**, and **Ask question** buttons.

A plain click on a single image or either pair image opens the shared image zoom (item 707).
The zoom is a panel over the page. A dim backdrop covers the rest of the page.
The panel spans the area of the image: the item with its log (`.list-panel`), a dialog such as New item, an element with `data-image-zoom-area`, or `main`. It is at least 480px wide.
The panel starts at the top of the image, and moves up when the image needs more room. It stays in the view with a 16px margin.
A tool row is at the top of the panel: the badge and arrow buttons of a group, then − (Make smaller), the level, + (Magnify), Crop, Open in a new tab and × (Close).
The image starts at Fit: the whole image shows in the panel, and never larger than its natural size.
The steps are Fit, 1.5×, 2×, 3× and 4× of Fit. + and = step up and − steps down. A click on the image steps up and keeps the point under the pointer in place.
A tool that turns off at the end of the steps is dim, and focus goes back to the panel.
A magnified image scrolls in the panel.
Escape, × or a click on the backdrop closes it.
**Crop** shows only for an image whose nearest card has an editable feedback box that takes pictures. A pasted picture has no Crop tool.
The crop goes to that box: a picture of a question to the box of that question, a picture of an item to the form of the item, and a picture of a change to the box of that change.
Crop shows a box over the image and dims the rest. The box starts at the part of the image that is in view.
A drag on a corner moves its two sides. A drag anywhere along a side moves that side. A drag inside the box moves the box.
The arrow keys move the box one pixel of the image, and ten pixels with Shift. The box stays in the image and has a minimum size.
X (Cancel crop) and Escape leave crop mode and add no picture. The next Escape closes the zoom.
An Escape that ends a text composition does only that.
A magnified image keeps the middle of its visible part when crop mode starts or ends.
The check (Use crop) makes a PNG of the box at the natural size of the image and leaves crop mode.
The PNG goes into the feedback box as a pasted picture, through `document.pastedPictures` of `pasted_image.py`.
A PNG above `new_item.max_image_bytes` or the side limit of the server, or with an area at or above its area limit, becomes smaller in proportion until it fits. No message shows.
If the browser cannot make the picture, the box stays and a line says "Your browser cannot make this picture."
In crop mode, a pane beside the panel shows the feedback box, its pictures and the buttons that send the words of the box.
The buttons have the look of the page. Close item, Park and Mark read are not in the pane.
The pane stays after Use crop. It has a second box with the draft key of the page box, so both have the same words and pictures.
From the press on Crop until the pane closes, a page refresh waits. The rule is in `pageTypingPause` of `page_frame.py`.
An answer that is on its way at the press can still replace the card. The pane then uses the new box with the same draft key.
A dialog can show a copy of the row of a List item. The pane uses only a box from the dialog or the page that had its first box.
If there is no such box, the pane shows no send button, and its words stay in the draft.
When the pane closes, the page applies the waiting refresh. If that refresh removes the card, its words and its crop stay as a draft.
A window without room for the pane has the same rule until the zoom closes.
A button in the pane closes the zoom and presses the same button of the page.
A window without room for the pane has no pane. The crop then goes to the box of the page.
In a pair zoom, a badge in the tool row says Before or After.
The left arrow key shows the before image and the right arrow key shows the after image.
A left and a right arrow button in the tool row do the same. A button is dim and off at the end of the pair. A move shows the next image at Fit.
A hover or keyboard focus on a button that is on shows a tip, such as "Press ← to show Before". On a Mac the tip names ◀ or ▶. A screen without hover shows no tip, so a tap only changes the picture.
A single image has no badge, no arrow buttons, and ignores the arrow keys. An arrow key with a modifier keeps the browser action.
In a sequence zoom, the badge shows the place and name, such as "2 of 5: Builds", and the arrows move through every image.
When the zoom closes, the card shows the last image that the zoom showed, and that image takes focus.
The page keeps its scroll position and returns focus to the image link that opened the zoom.
Shift, Ctrl, Meta and Alt clicks retain the browser's link action.
Middle clicks and the right-click menu retain the browser's link action.
`page_frame.ZOOM_STYLE` and `ZOOM_SCRIPT` supply one zoom through `change_page.document`.
`page_frame.with_zoom` adds them in `serve.owned_document` to each owned console page that lacks them.
Every image link with `data-image-zoom` uses it: the Mockups page, the Changes page, the Review page, the List and Studio item screenshots, the New item screenshot and the pasted image previews.
One document click listener handles `data-image-zoom` links, including links from later page updates.
The modal dialog takes focus and uses the image's alt text as its accessible name.

**Owner** is `<name> (<kind>)`, or `Unknown session: <id>`. **For** is `Change <id>` or `Phase <id>`.
**Added** is `MMM dd, yyyy, HH:MM` on the 24-hour clock in the user's zone (`config/user_zone.conf`).
The Mockups page shows every waiting image, oldest first, with no age filter.
A pair shares one title, bullet list, details block, Feedback field, and set of answer buttons.
A sequence shares them too.
Above its image, a bar has the ‹ and › buttons, the place, the name and a key hint.
Below its image, a strip of small pictures shows every image, and the shown one has an accent border.
The left and right arrow keys move when the sequence, a button or a small picture has focus; a modifier keeps the browser action.
A ‹ or › button is dim and off at the end. A button that turns off gives focus to the sequence.
A click on a small picture shows that image.
The key hint names ← and →, or ◀ and ▶ on a Mac. A touch screen or a card narrower than 480px has no hint.
A page refresh keeps the shown image of each sequence.
The owner can delete both images with one command.
On a page 1108px or wider, a single card is 680px wide while the group panel is 300px or narrower, and a pair card is up to 1376px wide; both are centered in the images pane.
When a pair card is narrower than 600px, its images stack, before on top.
A page URL with `#image=<id>` opens at that card.

A group is a run of shown cards in a row with the same owner.
A panel at the top left of the images pane lists one row per group, in three columns: owner name, count and the time of its first image.
The owner name has no kind, such as `(unit)`.
The panel has a rounded outline and thin lines between its rows and columns.
Above 900px each panel column is as wide as its widest cell, so no name or time wraps; a wide panel can stack a pair below 1108px.
The panel stays in place while the cards scroll.
Each row shows a hover color, and a click on a row goes to the first image of its group.
On a narrow screen the panel goes above the cards and scrolls with them, and its owner column takes the spare width.
When no images wait for an answer, the page shows **No images registered.**
The page reads its cards every `page_refresh_seconds` while the tab is visible, as Accounts and List do.
It also reads them when the console shows it again and when the tab becomes visible.
A hidden frame makes no request.
When a refresh brings a newer page script, the shared `reloadForNewScript` loads the page again in place of the swap.
An older script does not bind the new card forms, so a form would post outside the script.

Each answer button posts the image id, the button's answer, the feedback text and a token signed with the console browser token.
The server checks the token.
**Approved** needs no text. **Send Feedback** refuses empty text with **Enter feedback first.** and keeps the card.
Feedback always means that the image is not approved, so the page has no separate **Not Approved** button.
A card loaded before that change can still post `not approved`; the server refuses it with **Not Approved was removed. Use Send Feedback.**
The card leaves the page when the shared Undo toast appears.
**Undo** restores the card and focuses the feedback field with the typed words.
The server saves no answer for an undone send.
While a send runs, a refresh checks only the script version.
An image leaves the page while each open question has a live sender or confirmed acceptance and no feedback needs delivery.
The page also hides an image while the server recovers its verified delivery on startup.
A failed or unconfirmed delivery returns the card.
Only a confirmed failure shows the shared question failure line.
When the owner answers the last open question, the card returns and the console shows a new update.
The card shows the newest question and its answer, if available.
An earlier unanswered question whose send failed stays above the fold with its failure line.
Select **Earlier questions** to see the other earlier questions, oldest first.
The button shows how many questions the fold contains.
The fold starts closed.
A refresh keeps the fold state.
The button appears only when the fold contains at least one question.
The first line names the answer: `From the user (via the Mockups page): ` and then `your image is approved.` or `your image is not approved. The feedback follows.`
The Images command checks replies to questions before it takes the image write lock.
The writer checks that the question is still open.

The server sends the answer to the owner's staff id.
For a linked picture, the server saves the verdict and the user's words in the List log before it sends.
If the item is open after the answer, the same List write sets Next step to `<producer name>: act on nate's answer to picture <id>`.
An item that stays Delivered or Closed keeps its next step.
It clears only the unread replies of that picture. Other unread List replies stay unread.
It keeps open List questions.
It closes open asks that name the picture id and keeps other asks open.
An answer clears the Needs me mark and keeps the work state.
Feedback changes Delivered to Working. Approval leaves Delivered for the producer to close.
The answer keeps the existing ETA.
The server sends the answer to the item's saved producer and the picture owner.
One staff id receives one message if it serves both roles.
The server resolves each recipient to its current session and calls `send.py` once.
`send.py` does not retry an ordinary failure.
An answer message gives the verdict and any feedback.
**Send Feedback** asks the recipients to show the user a new picture unless the feedback asks them to skip it.
Words with **Approved** add a change line: if the words imply a change, the owner answers with a changed picture.
For a current picture it also gives the image links, the title, the look-for points, and the subject.
The question message also includes the title, the look-for points and the same change line.
For a removed picture it gives the picture id.
The message includes the List id for a linked picture.

A private answer record outside the picture folder saves the words, delivery key and recipients whose messages the transport accepted.
The server checks saved feedback during its maintenance pass.
It uses the saved delivery key to send the words again.
The server doubles the delay after each recovery attempt that still needs delivery.
The recovery delay starts at 5 seconds and stops increasing at 300 seconds.
If the picture owner is unavailable, the server sends the feedback and the reason to the item's producer, else to the owner of `page.images.owner` or its fallback route.
When that route has no row, the feedback waits and the next recovery pass sends it.
If delivery fails after the save, Mockups returns HTTP 503 with a receipt for the saved words.
The page clears the submitted draft and shows the saved words with their delivery status.
Send uses the shared staff receipt to confirm acceptance if it cannot read the handoff on the recipient's machine.
Mockups shows that picture's wait through refresh and reload.
Send records delivery and clears the recipient’s pause waits in one write.
Send keeps the waits until the recipient accepts all late feedback.
Each retry includes the feedback that arrived after the failed attempt.
If a late receipt excludes new feedback, Send keeps the file and the waits.
The next pause and resume deliver the file again. The recipient can receive earlier words twice.
A new pause before Send seals the file keeps the words and their waits.
Mockups clears the wait on refresh after recovery confirms delivery.
The original acceptance prevents a second send.
A repeat guard hold keeps the feedback pending until Send can retry it after the guard window.
The message system releases the original words with the resume continuation.
If a picture returns, the server uses its registration for new feedback and keeps the saved route for earlier feedback.
The live picture gets `feedback_at` after the transport accepts the answer for every recipient.
The page then hides the card unless a new question answer needs review.
Delete creates the empty `removed_from_mockups` file in the picture folder while it holds `images/.review-link-images.lock`.
The Mockups page and the waiting count skip records whose folders have this file.
The server keeps the picture's record and files. Links in items still open the picture, even if the tab has a retry draft.
The Links box shows a video link without a thumbnail.
The Links box shows one thumbnail for a picture or two side by side for a pair.
The Links box and change cards use the same 280-pixel thumbnails and click-to-zoom viewer.
The Links box shows one row per picture. The first link to that picture supplies the row.
The picture record also links a picture to its item with `list_item`. A picture without a link in the item text gets its row from that record.
These rows follow the other links, oldest picture first. Each Studio render reads the images folder one time for them.
Relative Mockups links and absolute links to the configured console host and port can show pictures.
The host match ignores letter case.
Links to other servers stay plain links.
The trash button hides the row and sends the signed delete request to the server at once.
The server holds the request for `undo_seconds.remove`, which starts at five seconds.
Undo cancels the hold and restores the row.
The server keeps the hold if the tab closes or reloads. Another delete for the same picture uses that hold.
The server deletes the picture if any item that joined the hold still shows the picture in its Links box.
The server includes active picture holds in the Studio HTML.
After a reload, the page hides the row and offers the remaining Undo time.
Undo in one tab restores the picture in other tabs that track the hold.
A failed delete restores the row and shows the error.
An open List overlay refreshes the Links box when its rows change.
The Links box omits removed pictures. Picture links in item text still open the kept files.
Recovery closes unsent questions for removed pictures.
An open card can still send an answer after deletion.
The toast shows **Sending.** during the send.
The send receipt shows **Sent to** with the recipient names.
If the picture record is unreadable, Mockups shows it as unreadable.
If a save or delivery fails, the server answers 503 and names the step or recipient.
On reload, one card groups the saved attempts for a removed picture under one title and set of look-for points.
Each pending attempt shows its saved words and status.
The same card shows a different draft when the draft can still be sent.
The card folds earlier questions when the picture record remains.
An image link opens the picture on that card with its saved attempts and draft.
Older records without a saved title show the picture id.
The page also shows the pending attempt if the picture folder remains after its record is removed.
The browser keeps editable drafts separate from saved answer attempts.
The tab saves drafts with words or a pending action, including approval without words.
An empty feedback or question field shows its error on the open card.
The error alone does not create a draft when the picture disappears.
The Feedback field uses the shared paste script in `pasted_image.py`.
A paste shows a local thumbnail. A refresh keeps the pictures with the editable draft.
The paste status shows why the browser refused a file.
Delete image removes one picture. A read-only box keeps only saved previews.
Approved, Send Feedback and Ask question hide the form at the press.
The browser sends the pictures after the server confirms the words.
Before each submit, the browser saves the draft and the action and round for an unchanged answer.
The Mockups snapshot omits pictures with active sends and pictures with a saved verdict.
The snapshot confirms matching drafts from saved deliveries, even after the hold result expires.
Mockups rejects snapshots older than the newest one it has seen.
After an Approved or Send Feedback answer times out, the tab hides that picture until a snapshot acknowledges the request ID.
The server only acknowledges a request that it handled before it started the snapshot.
The receipt stays in server memory, and the tab does not store the pending answer across a reload.
The tab sends each request ID with the generation of the server that served its newest snapshot.
A server restart loses the receipts.
The new server acknowledges a request for an earlier generation when the request never reached it, so the snapshot shows its result.
Mockups and Review check the script version before the snapshot sequence so a rollback can reload the page.
A reload restores the drafts, including drafts for removed pictures.
A complete snapshot restores an editable draft for a removed picture.
The signed card reference supplies the picture owner and List item when the picture record disappears.
When the picture or List record is missing, feedback goes to the owner without a List write.
Feedback goes to the Mockups page owner (`page.images.owner` in `config/console.conf`) if the card has no known owner.
The tab saves a failed draft's error with its words and shows both after a reload.
If draft storage fails, the page keeps the drafts in memory and blocks automatic reloads.
While one request is active for a picture, its submit buttons are disabled.
The buttons remain disabled until response handling and card removal finish.
Other pictures can accept a request during this time.
A send or Retry clears the matching draft only when HTTP 200 confirms completion and the draft has the same revision.
A refresh keeps each Retry error with its saved attempt.
The linked answer stays in the List log if delivery fails or the owner deletes the image.
The browser retries a timed out save with the same picture and request ID.
An agent deletes an image with this command:

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py delete --id ID
```

Delete and replacement leave List items as they are.
`images.py clean-links` counts links to missing pictures. Add `--write` to update the List fields and existing Log entries.
Both modes refuse if the Mockups images path is missing or is not a directory.
If the cleanup finds picture links, both modes require at least one link to a live picture or a live replacement.
A picture counts as live only if its record is readable. A picture with a saved removal mark keeps its links while its folder exists.
An unreadable record causes cleanup to keep the item unchanged.
After each rewrite that changes a link, cleanup checks the images folder's device and inode. A missing or different folder stops the item's update.
A link update keeps the item's unread state and Log entry count.
When cleanup changes unread Log content, the open page can report that the item changed.
A link uses the live replacement when one exists. Otherwise it becomes `(picture deleted)`.
A retry matches the saved words when each submitted link stays the same or names a recorded replacement.
The retry matches a deleted marker when cleanup finds no live replacement.
The other words must match exactly.
For JSON arrays, the retry compares each quoted string and preserves the text between strings.
If the check cannot read the picture state it needs, the request stops before it changes the List.
After a send succeeds, feedback completion keeps the latest words without reading the picture state.
A fresh Ask joins an open question only when the words and recipient match exactly.
An interrupted Ask requires the exact words in its saved preparation.
`clean-links` reports failed items and continues, including when it cannot reread a rewritten Log entry.
The command exits with status 1 if any item fails.

### Placement disk POC page

`/console/placement-disk.html` shows the placement disk proof of concept from Hanadocs.
It uses the label `Placement disk POC` and the `torus` icon.
The server reads the HTML file named by `placement_disk.file` in `config/console.conf` on each request.
It does not copy the file, so an edit to the file shows after a page refresh.
The server adds the page owner control at the first `<h1>` after `<main>`.
The panel adds the frozen top height to its top padding when it scrolls a control into view.
When the file is missing or unreadable, or the `~` path names an unknown user, the server returns 503 with `The Placement disk POC page is not available.`
The page loads three.js from cdnjs. Served page documents send no Content-Security-Policy, so the load works in the console frame.

### Jack panel POC page

`/console/jack-panel.html` shows the Jack panel proof of concept from Hanadocs.
The `Jack panel` tab follows `Placement disk POC` and uses the `plug` icon.
The server reads `jack_panel.file` from `config/console.conf` on each request.
The server adds the owner control at the panel heading.
The server returns 503 when it cannot read the file.
The page uses WebGL and loads three.js from cdnjs.

### Rebuilds page

`/console/rebuilds.html` lists machines that require a rebuild and shows commit details.
On each machine, the status line starts one refresh when the local comparison expires.
Studio and the Rebuilds page use that cache.
The page combines the cached system comparison with open rebuild needs and completed requests.
The server serves it only in a folder that holds the browser manifest.
It has no navigation entry; `?page=rebuilds` opens it.
A `data-rebuilds` block carries `data-count`, the number of machines, and `data-label`, the link label.
The page shows one block per machine, with natedev first, then the Mac.
Each machine block shows open request reasons and groups them by requester.
The affected session appears when a request has no requester.
The Commits section lists subjects for commits without an open request.
The section lists commits on the configured ref after the verified running revision.
`rebuild_row.read_changes()` reads them from `<rebuild.cache>-changes.json`.
The status line refresh writes that file.
The commit author time appears beside the subject.
The `Claude-Session` line identifies the author through the transcript for that Remote Control session.
Each section groups entries by owner.
The owner with the newest entry appears first.
Entries with the same owner and displayed time share one time.
Names come from the current staff record as `<name> (<kind>)`.
An unknown session appears as `Unknown session: <id>`; a commit without a known session shows `Unknown session`.
The time shows in the user's zone as `Nov 15, 2026, 08:45` (24-hour), in gray text that keeps at least 4.5:1 contrast.
A listed machine without a recorded change list shows `The change list is not available yet.`
When no machine needs a rebuild, the page shows `No rebuilds needed.`, with a count of 0 and an empty label.
Completed requests remain available below the waiting machines.
They appear once per machine and commit, newest completion first.
The page names each damaged archive and shows the valid records.

Machine headings use 20px text; owner headings use 17px; the changes use 15px.
The content column is up to 1060px wide.
The machine blocks sit side by side when each block has at least 420px, with 48px between them; otherwise they stack with 32px between them.
At 480px or less, each time sits above its reasons.
Controls wrap on narrow screens, keep a minimum height of 44px, and show keyboard focus in both color themes.

### Answering a change review

`change_page.py` publishes one page with every waiting change from every configured showrunner list.
Run this command without a row count or batch size:

```sh
scripts/lib/py scripts/review_links/change_page.py
```

The page finds list paths through `change_review.lists_directory()` and the existing filename prefix.
Each GET reads each list once through `change_review.review_snapshot`.
With the changes route at `source`, the reader checks each row against the table header.
With the route at `moved`, the page reads each change from its List item.
A table row without a matching item supplies history only.
The page keeps the full key of a native change.
The page uses the list name and local number for an older change.
The writer locks the item and saves the fields and events that the action changes.
A batch saves all edits for one item together.
Delivery files keep the recipients, attempts and receipts for retries.
The item identifies the current validation attempt.
A completed validation keeps its attempt, feedback and recipients.
A batch continues the other reports and validation updates if one report fails.
The page uses `feedback_ids` in the change details to identify feedback.
The browser receives every waiting row in that response.
It shows one row at a time.
The page resolves production documents from the update timers, staff records, and the list's production references.
A list with no available production document retains its rows with a notice and no answer controls.
The page never uses a review list as a production document.

Tabs show each showrunner and its waiting count.
`scripts/production/change_routing.py` owns the routing rule for the page, the status line, and `/next`.
Each row stores one fixed staff id in the `Producer` cell.
The cell stores no name.
If the staff snapshot identifies a new row's producer as a retired unit, the row uses the Production showrunner's ID.
The router reads the name and parent ids from the staff record at use.
A unit producer belongs to its current staff showrunner.
A showrunner producer belongs to that showrunner.
An empty Producer cell belongs to the list's showrunner.
A rename leaves the Producer cell as saved.
An unknown id, a producer with no current session or a broken parent chain belongs to `unrouted`.
The page shows its note under the change.
The router prints the note and change id to stderr.
A verdict on an unrouted row saves without sending a message or recording a delivery failure.
An unrouted row offers no question control.
The server refuses its question submissions without saving.
The Production cell supplies no tab or message recipient.
The console server logs each unrouted row and sends no alert: `serve.main` sets `change_routing.UnroutedAlertPolicy.LOG_ONLY` before it starts.
Commands outside the server send one alert for each new unrouted row in the change-review folder.
The list's resolved parent must equal `change_routing.configured_lists_directory().resolve()`.
The `lists_directory` setting names this folder.
`CHANGE_REVIEW_DIR` is a test override for the reader folder.
This override never makes a list real.
Lists outside this folder print the routing note without sending an alert or writing an alert record.
It alerts only from the production staff record; a `STAFF_FILE` override never alerts.
When the producer of the row has no current session, the alert goes to the holder of `missing-agent-questions`.
If that holder has no session, the message waits in its queue.
`unrouted_alert_recipient` in `config/review_links.conf` names the duty for all other unrouted alerts.
A routed change goes to this root showrunner when its list has no staff showrunner or its production document is gone.
An unknown producer id, a producer with no current session or a broken parent chain keeps the change unrouted.
An unrouted change uses the list's document when available.
Otherwise, it takes only the root showrunner's document and keeps its owner.
The page, the verdict and the footer counts use the same owner.
The router keeps an available document, including a document that an earlier verdict added to the list.
Otherwise, the router uses the root showrunner's current document.
If neither document is available, the page shows the unavailable message.
If the root showrunner is unavailable, the router keeps the original owner.
The router reads the root setting once when it first needs this rule.
`unrouted_alert_retry_seconds` starts at 60 and accepts 5 through 3600 seconds.
The router reads both keys when it uses them.
A private record stores the last attempt time and accepted alert for each row and reason.
A nonblocking exclusive lock prevents concurrent renders from sending the same alert twice.
The router marks the alert only after the sender accepts or queues it.
A failed alert prints one stderr line and remains pending until the configured pause ends.
An alert configuration or storage failure does not stop routing.
A new reason permits one new alert.
A crash between acceptance and the durable mark can repeat an alert.
Routed rows and rows that need no user answer send no routing alert.

The status count watches the routing configuration, staff record, review lists, and delivery records.
The owner's staff document supplies the production document when the file exists.
The supplied production document for that showrunner is the fallback.
A missing document reference in the source list does not block a row with an available owner document.
An unrouted row retains verdict controls when its list's staff showrunner has an available document.
In that case, its owner remains unrouted and receives no message.

`merge_checkpoint` and `gate` call `change_review.list_ready` to add checkpoint changes with their Producer IDs.
A row covers a text-matched change when its merge contains that checkpoint or its merge is unknown.
A row of another merge covers a checkpoint that its merge brought, with any words.
An approved Mockups page answer for the line's picture covers the line, and no row is added.
An edited row covers a change from the same merge only when its Producer matches the checkpoint unit's fixed staff id.
Within each producer, pair ready changes first, in commit order.
Pair held changes next only when all uncovered held changes for that producer wait on one step.
An empty Producer cell or an unknown checkpoint producer permits only text matching.
`gate` reads the staff record before the merge.
`merge_checkpoint` reads the staff record before the push.
An unreadable staff record stops either run before anything is pushed.
`merge_checkpoint` also undoes its unpushed local merge.
One read supplies the rows for each run.
Each writer matches the branch to a unit staff row through its worktree branch.
An exact Branch name wins over a Plan, Unit, or worktree alias.
The staff lookup prefers present worktrees, then the latest row within each worktree state.
An unregistered unit writes an empty cell and one named note.
`change_review.py add --repo <directory>` stores the unit id of that worktree.
A showrunner directory or an unowned directory stores an empty cell.
A verdict retains the Producer cell in Reviewed.
Publication saves the row with an empty `Item` cell.
The publication journal identifies the saved row independently of inferred items.
Put `| item L123` before `| image` to name the work item for one `Change-Review` row.
Put `Change-Review-Item: L123` on a checkpoint to set the default for its rows.
If neither field names an item, use the digits in the commit subject scope, such as `fix(123):`.
Next use the item from the nearest recorded checkpoint on the commit's first-parent line in the merge range.
A recorded outer merge starts its line at its second parent.
Read the first number in its phase ID, such as `L123`, `l123b`, or `l123p2`.
If unrelated checkpoints carry the same commit, publication names both in one warning and skips the phase item.
An unavailable item gives a warning. Publication tries the next source, or creates a separate item.
For a manual row, pass `change_review.py add --item L123`.
With `--merged`, `add` finds the merge that carries a supplied row commit.
It searches `origin/main` if the production's merge branch lacks the commit.
With a merge ID, it searches for the row in that merge's own commits.
It uses the same checkpoint row selection as `list-ready`.
Fast-track writes `Change-Review-Item: L123` when its reason names one item.
Examples include `List 123:`, `List item 123:`, `List 123 rows:`, `List 123 (...)`, and `List 123 part 2:`.
Publication also reads these forms in older fast-track commits.
The reason must start with an item reference that begins with `List` or `Item`.
References, parenthesized notes, and list separators can continue the list.
Outside a note, the first other word or colon ends the list.
A bare item ID must be a separate word with uppercase `L` directly before the digits.
A range needs a dash with no spaces and an end above its start.
An invalid range names no item and gives a warning.
Each row needs its own item when the reason names a range or several items.
This includes `Items 1671-1673:`, `List 123, 124:`, and `List 123 (with List 124):`.
A row without its own item gets a separate item. The warning names the items in the reason.
Publication attaches each review key to the named work item and saves that number in the row.
The work item can contain many review keys and can be Closed.
The link preserves the unread state of a Closed item.
If the row names an unavailable item, publication reports the bad cell and tries the commit default and the phase.
If another item already holds the key, publication reports the conflict and leaves the cell empty.
When work has no named item, publication uses a direct `ListItem.reviews` key that identifies one item.
If `joined_rows` shows that the key moved, publication requires proof that the join moved the List links.
This also applies when the named item already holds the old key.
If an existing link is ambiguous, publication leaves the Item cell empty and reports the conflict.
Publication creates a separate item when the work has no named item and no item holds its key.
A second edit saves the item number. If that edit fails, publication removes the links it added and retains other List edits.
Repeat the command to finish publication after a failed write or an interrupted process.
The retry checks the Review Item cell and the List link before it clears the pending publication.
A producer can run `change_review.py move-item --row OWNER/C123 --from L456 --item L789`.
Pass `--list PATH` for a Review file outside the configured Review folder.
The command moves the link to the work item and updates the Review Item cell.
The command preserves the work item's state and unread flag.
The command refuses a separate item with Nate's answer or verdict. It also refuses a verdict saved only on the Review row.
If Nate only read the change, the move writes a `Read change OWNER/C123` line in the work item's log.
The command refuses the entire move if the separate item has unrelated activity or another saved record refers to it.
The command checks the configured Review folder, sibling lists, production documents, and registered external Review files.
It also checks Review files tracked in the Git repository that contains the configured Review folder.
The command cannot find an untracked Review file outside these sources if it predates the registry.
The command refuses the entire move if it cannot read or validate a discovered Review file.
A failed write restores the original files when possible.
If the command cannot restore the separate item, it retains the saved work item and Review row.
Repeat the command to finish the move or its pending commit. The commit includes only the move's Review changes.
A withdrawal keeps the `Item` cell in Reviewed.
A failed verdict uses a Closed item only while that item holds the review key.
A list join moves the review key on its holder and records the current key for each report.
Each report keeps its original evidence key in storage.
`change_review.py backfill-items` reports the list owner, change title, verdict and proposed List item from both tables.
The report writes no files.
The `--dry-run` table keeps the row keys for `--plan`.
`backfill-items --write` saves each row's List item in its Item cell, in one list write per list.
A matched row, or a row that `--matches` names, gets its item. An unmatched row with a closed verdict gets `before the List`.
An unmatched open row gets a new open item. `--owner` sets the owner of a list with no routed owner.
`backfill-items --trial <folder> --slices <n>` writes `trial.tsv` with each row's item, match and plan, and `slice-<n>.tsv` files with the unmatched rows for hand matching. It writes no List item.
Backfill also links a row when its cells other than the title name one List item.
Backfill can use an exact alias from `joined_rows`.
It can also propose one explicit `List <n>` reference from the subject or body of a commit that matches the row title.
It skips List references in trailers.
It proposes a new item when it finds conflicting references or no link.
The `Does not work` verdict uses the normal List report state rules.
Delivery records store fixed staff ids.
Each send reads `staff.snapshot()` and sends to `session:<current_session>` from the saved staff row.
An account move changes the next recipient address without changing the stored staff id.
The status line counts the same staff groups and shows a separate `unrouted` item.
The `unrouted` count covers all page lists across independent production roots.
The page and status line use the same waiting rule.
Saved verdicts, validation requests and open questions leave the user count and queue as soon as they save.
The page, footer, and `/next` use this rule regardless of delivery results.
Review shows one row per record and keeps one card open.
The type, owner and state controls select the visible rows.
Queue keys and prerequisites retain their list-based IDs.

The record's `Kind` column remains the only source for the kind.
Set it with `change_review.py set-kind --production <showrunner name> --row C27 --kind 'See in action'`.
Use **See in action** for a change to something the user runs or sees.
Use **Read only** for other changes.
Both kinds appear.
An older row without Kind shows no kind line.
The page shows every row with its recorded kind.

The Review address is `/console/review.html`.
A link can name a row by its key or by the ID the row shows.
Each Change card shows its check text and recorded proof as plain paragraphs that keep their line breaks.
A showrunner Answer on a Change or Investigation card, and a Reply on a Question card, show code blocks with a copy control.
A code block is fenced code or a line that holds only one backtick span.
Other backtick spans stay inline code.
The **Your words** box is `review_words_rows` lines high; the setting starts at 4.
The box accepts line breaks for every outcome.
The server converts CRLF, CR, and Unicode line separators to newline characters.
The verdict cell joins stripped, nonblank lines with one space.
The message and a question keep the normalized line breaks.
Works with text saves `works: <text>`.
Does not work with text saves `not works: <text>`.
On a standalone change, Send feedback sends the words and transfers the change to the showrunner.
Each verdict saves the text from **Your words** as its comment.
The existing `change_review.lands` function decides whether the verdict lands or returns the row.

An open Studio item shows the changes that name the item and have a saved link on it.
The **Changes** heading counts **Done** rows with a **Works** verdict and rows with a current backfill closure.
The backfill skips rows with a saved verdict, including a validator's fault.
Each change row shows its number and title, On main, ETA and Verdict.
A change always has its merged commit, so On main reads **on main** or **not yet** and ETA shows —.
The Verdict column has three icon buttons with labels that show on hover and focus.
For a backfill closure, the column shows the saved verdict on one line below the buttons.
The line uses an ellipsis when the text does not fit. Its tooltip shows the full text.
Unselected icons are grey. The selected icon uses green for **Works**, red for **Does not work**, or blue for **Showrunner checks**.
An unavailable button has `aria-disabled="true"` and keeps its color. It shows its label on focus and ignores activation.
The thumbs set or change a verdict without opening the change card.
The thumbs-down button saves the words from the item box. An empty box saves a verdict without words.
After **Does not work** saves, the next step says “The team repairs the change.”
The first reply or a late receipt clears the submitted words if the item box still has them.
The item box keeps newer words. A thumbs-down receipt leaves the change draft in place.
**Showrunner checks** opens the change card and puts the cursor in its comment box.
The user can also open the Review card from the change title.
**Send feedback** on this card sends the words once to each distinct owner and producer of the item.
The button names the recipients. The server reads the current recipients under the item lock.
The notice says “Sent to <owner> and <producer>. The change comes back to you with their answer.”
If one agent has both roles, the notice names that agent once.
The whole item returns to **Working** with **No ETA yet**, even if other changes need review.
Feedback saves no verdict and selects no thumb.
The line “Your feedback is with the team.” appears below the title at the press.
Delivery, closure, a later verdict or withdrawal ends the line. An earlier verdict has no effect.
A later return to Working does not restore the line.
The item receipt identifies the press. Feedback without that receipt shows no line.
For a moved change, one item write saves the feedback, conversation, receipt and state.
After a write error, recovery checks the change for the feedback event before it sends the words.
For a separate change log, the server saves the words there first.
If a recipient still needs a retry, the server keeps the delivery pending even if another relay used all its attempts.
Without an owner, the page says “Assign an owner before sending feedback.”
For empty feedback on a linked change, the page says “Enter feedback.”
For a scheduled item, the page says “Send feedback after the item starts.”
The card shows the change age and an amber **Open** badge.
The Studio uses a muted title for a change with a **Works** verdict.
The studio icon stays blue until a verdict ends the check.
The Review card shows the question and answer between the Review log and **Your words**.
A new question on a Change reads the shown answer, also in a Review card window. A later answer stays unread.
The item moves to **Answering**.
The open or closed List detail shows each unread reply before the folded Log.
The unread reply block includes linked Change replies before you expand a Change.
The **Answered** filter and **New answer** mark use the same unread replies as the block.
**Mark read** clears replies through the newest reply time in the block.
Replies with a later time stay unread.
If the detail did not show an unread reply at or before that time, **Mark read** reloads the detail and clears no replies.
Giving a Go reads the answers of the item that the page showed.
**Mark read** saves a receipt for each linked Change with a shown unread reply. The receipt has the time of the newest shown reply of that Change.
The item holds the receipt of a moved Change and saves it with the same List write. If the write fails, the replies stay unread.
The review list holds the receipt of a Change that is not moved. That receipt saves before the List write and stays if the List write fails.

**Ask showrunner to check** sends the showrunner the row ID and **the user asks you to validate this**.
The message includes any feedback from the form.
This answer writes no verdict and runs no feature-log command.
The row leaves the view when the request saves.
The review list retains the row until the showrunner saves a verdict.
A direct link shows **With the showrunner for validation** in the card details.
The delivery record preserves this state across page loads and server restarts.
The page calls `next_item.move_to_end` to move the row to the end of the showrunner's own queue.
The CLI keeps its current form and still moves the pinned item.
An unknown key raises `NextError` before the queue changes.
Rows from an earlier list use their qualified keys.

**Ask question** uses the **Your words** field.
The server refuses empty questions and questions that contain only whitespace.
It saves no verdict and runs no feature-log command.
The server stores the question before it sends one message to the row's showrunner.
The message names the row, list, production, change, and question.
It includes a separate `Question id: <id>` line.
The saved row leaves the view without opening another card.
An open question survives page loads and server restarts.
A failed HTTP save keeps the typed words and restores the form.
A direct link shows the open question without verdict buttons.

The owner answers with `scripts/review_links/change_page.py answer-question --item <Review key> --question <id> --text "<answer>"`.
The command refuses a row without an open question.
The command refuses an old or unknown question ID.
The same ID and answer text change nothing and exit 0 on a rerun.
The same ID with different answer text is refused.
The row returns to Open after the answer saves.
The page shows the question and answer below the change, with the usual answer buttons.
Question and Answer show text lines in paragraphs and use the same list forms as How to check.
The answer keeps its internal line breaks and strips only whitespace at its two ends.
All text is escaped, including text in list items.
The user can ask another question or save a verdict.

Send feedback uses the existing sender and stores `kind: feedback`.
The message includes the feedback ID and the command to record the action.
The recorded action returns the change to Open.

Each answer uses a background `fetch` POST.
After the save, the row leaves the view without opening another card.
A refusal keeps the row and typed text. The row shows the reason.
The browser retries a lost request or reply.

The fixed `console/` folder holds the all-list browser's private `.review-link-browser.json` and no HTML file.
The first `change_page.page_url` call creates the folder and the manifest with a hard link, so two first requests keep one secret.
Later calls keep the same manifest, so a page stays valid across merges and restarts.
This manifest contains a random page secret and an optional initial row key.
It stores no copied rows or answers.
Each prepared row receives a token signed from that secret and its qualified list/row key.
The server accepts only a row with that token and a row that remains in a configured list.
The request cannot select a local path, command, or recipient.
The server never serves private manifests.
Each form contains only row, token, outcome, and feedback.
Each browser form names its page as the save URL.
Unknown rows, extra fields, wrong tokens, POST queries, and invalid outcomes receive 4xx.
Path fields, command fields, and non-ASCII tokens also receive 4xx.

Older selected-row links still work with their existing plain HTML forms and 303 responses.
Their `.review-link-changes.json` manifest keeps its immutable row allowlist.
The selected-row publisher still accepts `--production <showrunner name> [--list LIST] C27`.
It requires a valid kind, description, and proof for each selected row.
The normal command uses the all-list page instead.

The server accepts writes only when its bound address equals the current `tailscale ip -4` address.
A different bind or a failed address lookup refuses the write.
The server resolves each row's Production staff name across the root production's complete hierarchy.
A child page can therefore answer sibling rows on the shared root list.
An unknown production is refused before the verdict saves.

The server follows `CloseChangeReview` in `commands/showrunner/produce.md` before it saves a new verdict.
It selects projects through `ProjectSpec.closes_by_change_review` in `scripts/feature_log/feature_log.py`.
`feature_log.project_of` identifies the owning production's repository from its origin.
There is no second project policy list.
Projects outside that policy skip the feature-log operation.
A row with no proposal also skips the operation and saves the user's answer.
The server calls `feature_log.land_review` and `feature_log.drop_review` with `if_proposed=True`.
The writer checks proposal absence under its existing lock on the host that owns the feature log.
On the Mac, each function forwards the matching `feature_log.py` command to natedev through SSH and captures its output.
An absent proposal returns `skipped: no proposal for <row>` and is not an error.
Malformed proposals, incompatible states, and SSH failures raise `FeatureLogError`.
The server makes no separate proposal lookup.
A Hana list uses a bare review ID, such as `C27`.
Other feature-log review IDs retain their filename's showrunner name, such as `natedev/C27`.
These stored IDs stay valid when the `--row` argument names another responsible showrunner.
A landing answer calls `land_review`, which lands the proposal with the verb that the proposal records (`add` or `supersede`).
A returning answer calls `drop_review` with the saved verdict.
An operation failure keeps the row open and sends the showrunner the row ID and the `FeatureLogError.diagnostic` text.
The server sends one alert per list, row, and error text.
It saves sent alerts under `.review-link-closeout-alert-*.json` in the snapshot root.
The delivery lock serializes the alert check, send, and record write.
Repeated saves and server restarts retain this record.
A different error or row can send another alert.
The server does not repeat the feature-log operation for a saved answer.

The server then calls `change_review.save_verdict` with paths from the configured list and production records.
It returns `VerdictSaved` with the output lines, or `VerdictRefused` with the refusal text.
`save_verdict` serves the page and the `change_review.py verdict` command.
Single and batch verdicts share the same stale-ID check.
Both paths take the delivery lock before the list lock.
They check the current exchange and save while the delivery lock remains held.
Batch verdicts use the validation message's ID in the `validation` field.
A refused batch exchange leaves every list unchanged.
Both paths retain their conflict checks, scratch cleanup and list commit behavior.
Classified rows retain Kind, How to check, and Production in Reviewed.
Older rows without Kind retain their existing Reviewed table behavior.
An identical saved answer changes nothing and sends nothing; a different saved answer is refused.

The feature-log and verdict calls run in the server process on the request's HTTP worker thread.
They start no child Python process.
They change no cwd, environment, `sys.argv`, stream or process umask, so other request threads are safe beside them.
Each call takes its own `flock` on a new open file.

The all-list page returns JSON with status 200 after `change_review.save_verdict` writes the answer.
Older selected-row pages retain their 303 response.
The server checks whether the feature proposal can accept the verdict before it saves.
The pending intent records the feature proposal and the reason for replacing a wait.
The server syncs the Review list directory before it closes the feature proposal.
If the sync fails, recovery retries the sync before it closes the proposal or sends the verdict.
If Git cannot commit the list, the server logs one warning and continues.
The server keeps the intent until Git commits the Review list.
The existing code check starts one retry thread when a verdict needs a commit.
The retry commits only the list. It sends no message and repeats no feature closeout or linked List fault.
If another writer already committed the list, Git creates no new commit.
The server keeps the intent if scratch cleanup still needs it.
A List close in the server uses the same retry.
A separate List process or the verdict command saves the intent for the next server start.
Another list write can commit the verdict first.
Recovery retries temporary closeout failures.
A permanent conflict alerts the row's showrunner once and ends the closeout.
Recovery uses the saved reason to write the same production log entry as the request.
The request thread flushes the response before it runs the existing `scripts/message/send.py` sender.
The server starts no detached shell for message delivery.
The all-list page sends to the row's current staff showrunner.
Older selected-row pages use the same staff route.
The saved verdict selects recipients when a new message attempt begins.
An exact `works` verdict goes only to the showrunner.
**Send feedback** and **Ask question** on an open standalone change send the words to the showrunner.
The change moves to Waiting.
When one staff unit owns the change, every other verdict also goes to that unit.
The Producer cell identifies that unit through its fixed staff id.
An empty Producer cell belongs to the list's staff showrunner.
Retries retain stored staff recipient ids.
Older records without recipient ids compute the same recipients as a fresh verdict send.
No agent polls for answers.
`DeliveryStatus` owns one private delivery record per review list and row under the configured review root.
`scripts/production/delivery_state.py` owns its typed states and decoder.
Both the page and waiting-count readers use this decoder.
The record has separate validation and verdict slots, each with its latest attempt ID and state.
Its question slot holds the latest question and its answer in the same record.
`NoQuestion`, `OpenQuestion`, and `AnsweredQuestion` state who must act next.
Each new question gets a `question_id` from `secrets.token_hex(4)`.
An open question stores `question_id`, `text`, and `delivery`.
The delivery contains its attempt ID and state or `null` after delivery.
An answered question stores `question_id`, `text`, and `answer`.
The command replaces the open question with the answered question under the delivery lock.
After a final failure, Change shows the question and the Ask form again. The legacy queue count stays the same.
In Review, the Change card moves from Waiting to Open. It shows the failure and only the Ask action.
If the result write fails, Review saves the refusal in the question dispatch record.
The card still shows the failure after a restart.
Open limit for Review answers (List 3082). If both result writes fail, Review cannot retain the refusal across a restart.
A successful new Ask returns the card to Waiting.
A new Ask with the same words starts one send. A repeat of a saved List request ID starts no send.
A fresh question after an answer gets a new ID.
Before the verdict write, the server stores a pending intent with a new attempt ID.
If this intent write fails, the server refuses the verdict write.
The record stores staff recipient IDs without page context.
The server reads the owner and its production document at use through `StaffRouting.owner_and_production`.
`DeliveryIntent` models a pending send; it has no failed state.
`ValidationRequested` keeps validation ownership and feedback after delivery or an alert.
Only a showrunner answer returns an open question to the user.
The page shows the recorded verdict or the current state in the card.
The shared question renderer shows “Question not delivered.” after a confirmed failure.
The page has no Resend or Retry buttons.

Each page render reads `feedback_rows` once to set the height of the feedback boxes.
Review calls `send.py` once per recipient for each delivery, including new questions, List feedback, Go decisions, and scheduled notices.
`send.py` counts unconfirmed relay attempts up to the configured limit.
It does not retry an ordinary failure.
The `delivery_tries` limit in `config/review_links.conf` defaults to three attempts, including the first send.
Later attempts check the receipt without another relay.
Review uses the record and saved attempt to identify each message.
Retries and recovery use the same key for each staff recipient.
List feedback uses its saved request ID.
Image feedback uses the image registration, action, and feedback to identify the attempt.
The server saves the answered question IDs before the first send.
A retry hides the image only if no new question answer has arrived.
A skipped send can save the feedback mark after a failed write.
`QUEUED` and `KEPT` count as kept.
`SKIPPED` confirms that the sender already accepted the key.
For a Review send, `PENDING` means the message may have arrived.
Codex queue retries reuse the same client message ID.
A timeout before the queue request reaches the socket is a definite failure.
The server stops delivery for that recipient.
After an ordinary failure or an exhausted relay, the server alerts the showrunner who owns the item's tab.
For a Review producer tab without a showrunner, the server uses the configured routing alert duty.
For a List question, the item owner determines the alert route.
If the showrunner is the failed recipient, the server records the failure without sending an alert.
The alert names the list, row, recipient, number of tries, and last error.
It states that the user's answer is saved and requests a manual handoff.
Each saved alert has its own key.
An alert for a duty stores the duty name. Each attempt resolves the current holder or the console owner.
Recovery reuses the alert key after an unconfirmed send or a failed clear.
The server sends saved alerts outside the delivery lock.
It takes the lock to clear an alert after confirmed acceptance or final failure.
The user receives no delivery alert.

At startup, the server delivers pending records with the same retry and alert rules.
New item saves a first-message marker before it writes the native record.
A separately selected assignee receives a copy of the saved words. For a New item on the List, the copy has the answer command while the assignee has a place on the route, first or later. For a Bug, an Investigation or a Proposal, the answer guide is before the command.
The server saves the copy before it claims the first message.
For a Scheduled draft, the List saves the copy with the item before the server sends the assignment notices.
Send and Retry attempt the saved copy even when an assignment notice needs a retry.
For a New item with no List item, the copy omits the reply command of the main recipient.
Retry sends only copies whose delivery is unconfirmed and not held.
An answered item never sends its new-item notice or assignee copy again (List 2985).
A retry or startup recovery of an already sent notice first reads the item.
When the item no longer waits for a reply, the server marks the notice delivered and sends nothing.
For a List Send, the server saves the List route before it writes the native record.
The route stores the unit ID. The List write reads the current unit name from the staff record.
Pending routes with only a unit name retain the name saved with the route.
The server holds the recipient locks while it reserves a List number and saves the linked row.
It releases the recipient locks before it takes the delivery lock.
Recovery reuses the reserved number if the process stops during the List write or before the notice claim.
If the producer retires before the row saves, recovery logs the reason, skips the row, and sends the notice.
If the staff authority is temporarily unavailable, the server leaves the List write and notice pending.
Recovery still clears the first-message markers for items that already have an answer.
The delivery claim reads the native owner under the same lock as wrap.
The server clears the marker after the claim saves.
Startup recovers a marked message only when the native record exists.
Wrap saves both content digests in the move journal before it publishes the destination.
The journal also preserves the browser token digest and the deferred capture flag.
If the destination still matches its digest, startup recovery moves the current source.
If only the destination changed, startup recovery keeps that copy.
If both copies changed or a digest is missing, recovery reports the refusal and keeps both copies and the journal.
The completed move retains the original delivery path if the filing receipt is missing.
Recovery preserves attempts that a live request owns.
Recovery sends List, Mockups and Review questions again.
`resend_questions` sends each failed or unconfirmed question again while the server runs. An answered or replaced question does not go again.
A Studio Ask that closes before its message arrives goes with a line that the Ask is closed.
Recovery and live sends use the same function to alert the team before the result write.
If the result write fails, the server reports the original failure and the write error on one line.
If a List or Mockups attempt write fails, the server sends the question again with the same attempt ID.
Recovery scans each review list once and finds each record through `change_routing.delivery_path`.
It ignores the `page` field in legacy records.
The browser and recovery use `StaffRouting.owner_and_production` for the same owner and production document.
The `Production:` line names the showrunner in live and recovered messages.
It never delivers a verdict without a saved verdict in the review list.
Legacy failed records decode as nothing to deliver; they produce no send or page controls.
A legacy failed validation keeps validation ownership without a message attempt.
The server records each Change question before it starts the send.
A final refusal shows one failure line and triggers an alert.
Recovery clears a started attempt even if the server stopped before it recorded the result.
Review confirms that the question was saved before it sends the message.
A validation keeps its ownership slot and recipient IDs with state `sent`.
An open question keeps its question ID and text; an answered question keeps its answer.
The server deletes the record when every slot is empty.
One stable `fcntl.flock` protects attempt creation and conditional completion.
Sends run outside the lock.
An older attempt cannot clear or change a newer attempt's record.
Each server guards active attempts against duplicate sends.
A request owns its attempt from creation through completion.
Startup recovery skips that request's record under the same lock.
Recovery clears an unfinished verdict intent if the previous process did not save the verdict.
The pending question and its reply ID stay in the delivery record until the verdict saves.

A failed POST keeps its 4xx or 503 status.
The all-list page returns a short JSON reason and keeps the typed answer in the browser.
For a refusal, the browser shows the reason and keeps the answer form for another submission.
The server writes full errors only to stderr and the existing showrunner failure message.
Older selected-row forms retain their styled failure page and typed answer.
A fallback form needs only the page manifest and notice when row or queue reads fail.
An unknown page, invalid content type, or refused bind shows one short sentence in the same style.

Legacy browser forms use their prepared queue for Skip for now and store no second queue on the server.
Ask showrunner to check calls the existing queue writer before the response.
One stable lock in `urgency.py` protects pin, selection, and move operations across all queues.
Each operation opens the lock separately and retains atomic file replacement.
A GET never publishes or advances a page.
Older selected-row pages retain their server Skip for now form for compatibility.
The sender's repeat rules also apply when the server recovers a pending message.
The review record remains the only verdict store.

Restart each running review-links service once when this code check reaches deployment.
No NixOS or service configuration change is necessary.

### Server

`serve.py [--port PORT]` reads its default port from `server_port`.
The setting starts at 8765.
`--port` overrides the setting for one server run.

Use `--list-fixture FOLDER` to serve a private List from an existing folder.
The page owner button on the practice List opens the shared dialog with Send disabled.
The server reads List records from `FOLDER/records` and staff records from `FOLDER/staff.json`.
Open `/console/studio.html` on the fixture port.
Close uses the normal List save path in the fixture store.
The fixture reads dialog recipients from the private staff file.
Close is the only action that the fixture accepts.
The fixture omits counts from other pages.
It skips message delivery, recovery, snapshot sweeps, and code restarts.
The server checks the fixture folder before it checks the Tailscale address.
Fixture requests use the scratch directory lock during file access.
It exits with status 0 when the folder disappears.

The rest of this section describes the normal server and its initial config values.
The server reads the current settings when it needs them.

The shared check covers POST requests, New item token requests, Go token requests, Review attachment requests, and Studio picture requests.
These requests require a single `Host` header for the server's bound address and port.
The server also accepts the published host on the same port if its process receives the same `REVIEW_LINKS_HOST` override.
On port 80, the server also accepts either host without a port.
If the request supplies `Origin`, it must match the HTTP origin for that `Host`.
A Go change (`POST /console/tune`) must supply `Origin` and the token.
The server returns 403 when the host or origin check fails.

The Builds Kill action uses `GET /console/build-kill` for current handles and stop results.
`POST /console/build-kill` requires the matching Origin and request token.
The form has the same size limit as each other save: the size of the largest New item.
Both requests require the Tailscale login in `operator_login`.
The default admits the user ID that owns the untagged local Tailscale node.
The server checks the socket peer with Tailscale WhoIs.
The Builds queue verifies the detached command and its saved run slice before it offers Kill.
The first read of the detached run record determines acceptance.
The server requires `completion_after_slice_cleanup` to offer or accept Kill.
The supervisor sets that field when it publishes its process identity.
A finished or missing record on that read gives **Run already ended**.
The server saves accepted requests under `.review-link-build-kill` in its private state.
The live supervisor finishes the run record.
When the supervisor is gone, the server asks the normal reaper to check the selected record.
The reaper finishes that record when the slice is empty and recovers its pending completion.
The server saves **Stopped** when the record confirms the stop and the saved slice is empty.
It then sends the keyed notice.
A change in the detached record identity ends recovery with **Stop unconfirmed**.
After restart, the server restores saved results and resumes pending actions.
The server retries pending actions in its existing maintenance cycle.
The Builds page reads these results at `page_refresh_seconds` intervals through its existing refresh cycle.

- At start, the server runs `tailscale ip -4` (10 s timeout) and parses the output as IPv4. It creates the root if it is missing. Then it binds a `ThreadingHTTPServer` to that address and port, and prints `review-links: serving <root> on <address>:<port>`. The live server then prints one `review-links start:` line with the total seconds and the seconds of each start step in order (`start_steps.py`). After a code restart, the total starts at the exec. A background worker then repairs the List index. It is one of the start jobs (`start_order.py`). The Delivered page keeps drafts until the first complete scan. A failure at start, for example no address or a failed bind, prints one `review-links: <error>` line to stderr, and the server exits 1.
- The server repeats the address check after `tailscale_check_seconds`, which starts at 60 seconds.
  The server uses the monotonic clock. A failed lookup prints `tailscale address gone (was <address>)`. A different address prints `tailscale address changed (was <old>, now <new>)`. In both cases the server exits 1, and the service manager starts it again on the current address. If Tailscale stops but still reports the same address, the server keeps running, because its socket stays bound to that address.
- The server checks loaded module files under its own checkout after `code_check_seconds`, which starts at five seconds.
  It uses a monotonic deadline and reads the interval only when the check is due.
  It compares each file's modification time in nanoseconds and size.
  A file modified at or after the process start counts as changed, even before its first stamp.
  An older module loaded later joins the stamps at the next check without a restart.
  A changed or unreadable file requires a restart.
  The server checks live delivery attempts under the delivery lock.
  It defers the restart while an attempt is live and keeps the old stamps for the next check.
  When no attempt is live, an exception leaves the serve loop and the listening socket stays open.
  The server prints `review-links: code changed: <path>` and calls `os.execve(sys.executable, sys.orig_argv, …)`.
  Before that call, it writes two files, so that the first List item after the restart reads only the changed files (List 5924).
  - `<showrunner state>/counts/list-links.json` holds the link rows of each live List folder.
    The local server starts the List links thread before it checks the refusal index.
    The thread prepares the links of each Studio List folder with the same reader as an item detail.
    A detail that arrives during this read uses the result when the folder version still matches.
    The server can save the rows for the next restart even if nobody opens an item.
    A row holds the item number, After numbers, Related numbers, tags, dependencies, the keys of the changes that the item holds, the Plan number, the state and the answers that name a new item.
    The detail of a List item and a linked change card read only the items that hold their changes. The rows name these items.
    When the rows do not prove the holders, or when the process keeps the full List, the page uses the full read.
    The head of the file holds a version, the time zone and the stamp of `the_list.conf`. A different head gives no saved rows.
    This version is not the version of the List index. A new index version keeps the rows, so the first List item after the restart does not wait for the new index.
    Until the repair of the index, a page shows a List row from an older version, and the version of its links names this. An open card thus shows its detail again after the repair.
    When the time zone or `the_list.conf` changes while the server runs, the server does not save the link rows, and the next start makes one full read.
    While the pages show a backup of the List, the server does not write this file. It never holds rows of a backup.
  - `<unit history>/delivery_records.json` holds the text of each readable file in the `merge_records` folder beside it.
    `delivery_store.py` makes the records from this text and from the record files with one function.
  - Each row holds the full stamp of its file: mode, device, inode, size, modification time and change time.
    A reader compares each stamp, and reads each new or changed file again. A row of a removed file is not used.
  - Only the server writes these files, and only when a row differs. Each write replaces the file, so one of each exists.
    A lock file with the added suffix `.lock` stays beside each one. The files go when their state folder goes.
  - A missing, damaged or old file gives a full read. A failed write gives one journal line, and the restart continues.
  - A stop or a crash writes nothing. The next start then uses the files of the last code restart.
  It passes the listening socket's descriptor in `REVIEW_LINKS_LISTEN_FD`.
  It passes the time of the exec in `REVIEW_LINKS_EXEC_NS`.
  It passes the descriptor of the kept Studio page in `REVIEW_LINKS_STUDIO_PAGE_FD`. If the replacement fails, it closes that memory file and releases the save lock.
  The new process keeps the pid, arguments and environment.
  It takes that socket when the socket listens on the same address and port, and binds a new one otherwise.
  The kernel holds connections that arrive during the restart, and the new process answers them, so no request is refused.
  A failed process replacement or new start exits 1, and the service manager starts the service again.
- The server percent-decodes the path and removes the query. A path with a `..` segment gets 404. The server resolves the path under the root and follows symlinks. The result must be a regular file under the root. Folders and targets outside the root get 404. Index names, the `.review-link-` prefix, and atomic temporary names get 404. The server never lists a folder.
- The live server starts no automatic full memory cleanup (`full_cleanup.py`, List 6017).
  A cleanup of Python stops each thread while it reads its objects. The smallest cleanups stay automatic.
  Every 0.5 s, the serve loop checks if a cleanup is due. The interval constants are in `full_cleanup.py`.
  - Cleanup of the new objects: it reads only the objects that came after the last cleanup.
    `gc.freeze` then puts each object that stays out of the next one. An object with no reference still goes away at once.
    It runs once at each quiet moment after a request or a page build.
    At a quiet moment, no request and no build is in progress, and the last one ended 2 seconds ago or earlier.
    With no quiet moment, it runs 5 seconds after the new work started, and then every 5 seconds.
    Known limit: after a build of a large page, it takes 0.1 to 0.37 seconds. The first one after a start took 0.19 seconds.
  - Full cleanup with no page open: it reads each object, also the old ones, so it removes loops of old objects.
    It runs at a quiet moment when no request came for 60 seconds and the memory grew to 1.1 times its size after the last full cleanup.
  - Full cleanup at the memory limit: it runs when the memory grew to 3 times that size, also while a page is open.
    The temporary objects of a page build count too. At a limit of 2 times, they started a read of 0.9 to 1.1 seconds that removed almost nothing.
    This cleanup can start during a request. A request that comes during any cleanup waits until it ends.
    A full cleanup of the live server takes 0.5 seconds or more, and longer with more memory in use.
  Before the first full cleanup, the size at the first cleanup 60 seconds or more after the start counts.
  A cleanup at a quiet moment lowers this size when the memory is smaller, for example after a full cleanup during a page build.
  A request that never ends stops each cleanup at a quiet moment. The cleanups every 5 seconds and the one at the memory limit continue.
  Each full cleanup writes one journal line with its kind, its seconds, the number of removed objects, the memory blocks at its start, the last known size and the memory blocks that stay.
  A cleanup of the new objects writes a line only when it takes 0.1 s or more. One line each hour gives their number, their time together and the longest one. A restart for changed code writes that line first.
  In a loop over the rows of a page, do not read random bytes from the system for each row. Take a form value from `form_nonce.take()`.
  Each such read gives the interpreter lock back for a short time, and each waiting thread then starts its wait again.
  The other requests then wait until the loop ends. With 5,000 items, that was up to 0.94 seconds.
  Known limit: the steps that put the page text together hold the lock for 0.1 to 0.45 seconds each.
  In page code, do not write an inner function that calls itself. Its objects stay until a cleanup, and until a full cleanup if they are in use at one cleanup.
  Python 3.14.0 to 3.14.4 ignore the third value of `gc.set_threshold`, which stops the automatic full cleanup. Python 3.14.5 uses it again.
  After each Python update, run `test_no_full_cleanup_starts_by_itself`. It fails when that value has no effect.
- `/console/` is rendered at each request, as [Hana console](#hana-console) states. Older console, browser and rebuild links get a 303 to the fixed address.
- The server renders a published `changes.html` with a private manifest from the review record. A published console page, such as `memory_live.html`, gets HTTP 200 with no validator. For other regular files, it sends `ETag` and `Last-Modified` with HTTP 200 or 304. A matching `If-None-Match` gives HTTP 304. HTTP 200 also includes `Content-Type`, `Content-Length` and `X-Content-Type-Options: nosniff`.
- Content types: `.html` and `.htm`, in any case, go out as `text/html; charset=utf-8`. A type that Python's `mimetypes` lists under `image/` keeps that type. All other files, `.md`, `.txt`, `.json` and `.pdf` included, go out as `text/plain; charset=utf-8`.
- `POST /console/list-go-no` takes a No from a Needs me Go row. It uses the signed fields of a Go.
- `POST /console/list-go` takes a List Go. It passes the same host and origin check as the other POST requests.
  It writes the ledger record in `<state folder>/go-ledger/` before it closes the ask; see [Asks for nate's Go](#asks-for-nates-go).
- `GET /console/go-check?id=<go id>&caller=<staff id>` answers `go_check.py` with JSON `ok` and `text`.
  It gives 200 and marks the record used for the first check by the target, and 403 for each refusal.
- `GET /console/go-return?item=<item>&ask=<ask>&result=<reason>&caller=<staff id>` answers `go-result --state not-started` with the same JSON.
  It gives 200 when the Go is valid again, and 403 for each refusal.
- Each request writes the standard access line to stderr.

### Pasted images in words boxes

List 707. nate can paste an image into a words box. The image goes with the words to the assignee.
- Studio, the schedule editor, Review, Changes, Mockups and Builds Kill use boxes with the `data-paste-image` attribute.
- Title, filter and search fields take no image. The New item window keeps its own image upload.
- `pasted_image.py` holds the one shared script. `serve.owned_document` adds it to each owned console page.
- A paste shows a local preview. An accepted picture enables Send even when the box has no words.
- For a picture alone, the browser sends `Image:` as the words. The box hides this marker.
- The browser sends each picture to `/console/save-picture` after the server confirms the words.
- If the server cannot save a picture of a New item, the log of its List item names the picture and the reason.
- The server checks the origin, type, size and image data.
- ImageMagick sets a limit of 8192 pixels for width and height and 32 MP for area.
  The page gets both limits from `PICTURE_SIDE_PIXELS` and `PICTURE_AREA_PIXELS` of `review_submissions.py` for the crop tool.
  It allows 28 bytes per pixel at the area limit for each of the memory and map limits. It disables the disk cache.
- The server saves the image once as `<first 20 digest characters>.<type>` in `pasted/` under the Review attachment root.
- The producer receives the picture number, file name and path or the reason for a failure.
  The person who got a question also receives the pictures of that question.
- A GET of `/console/pasted-image?name=<file>` serves the image for the preview.
- The × button removes the picture. Undo or a refusal restores the submitted pictures in the open page.
- A preview is an image link with `data-image-zoom`. A click opens the shared image zoom, and the browser menu opens it in a new tab.
- A paste starts an upload to `/console/pasted-image`. The saved path goes into the draft as an `Image:` line.
- The value of `data-paste-image` is the draft key. All boxes of one draft have the same key.
- `pasted_image.py` keeps one record for the unsaved pictures of each draft key. One box on the page shows them.
- If that box leaves the page, the upload continues. The next box with the same key takes the pictures.
- Other boxes of the draft show only its saved pictures. A paste in one of them moves all unsaved pictures to that box.
- A send from any box of the draft takes all its unsaved pictures.
- If a question leaves an open item, its words go to the item message. Its unsaved pictures go with them and upload again.
- If the upload ends while no box is on the page, the path goes to the old box. Its form saves the draft, and the next box shows the picture.
- A refusal can return words to the draft while no box is on the page. The old form reads the draft before it saves the path.
- Returned words do not add the `Image:` marker of a picture alone to other words.
- A refused file without a box on the page does not hold a page reload.
- An upload stops when nate removes the picture, sends it, clears the words or leaves the page. A late answer does not put the picture back.
- **Close item** sends the unsaved pictures of the item message with its words, also from the dialog and with a repeat scope.
- **Schedule** sends the pictures of the instruction. **Start now**, **Unpark** on a schedule and each other action with a repeat scope end them at the press.
- The ended pictures return to the draft after Undo, a failed save or an action that the server did not apply.
- After a server fault, the browser tries again each 5 seconds. Without a box on the page, the next try waits until the same box or a new box is there.
- The box marks such a picture and shows "The picture is not saved yet, because <reason>. Keep this page open until it is saved."
  The reasons are the same as for an answer.
- After a refusal by the server, the box shows "The picture is not saved yet, because the Studio refused it. It stays here and goes with your words when you press Send."
  The outbox then sends the picture.
- If the browser cannot read the file, the box shows "The picture is not saved, because this device cannot read it. Delete it and paste it again."
- A box without a draft key keeps its own pictures. Their uploads stop when the box leaves the page.
- A reload keeps the saved pictures of the draft and loses a running upload.

Saved words keep the line `Image: <path>`, so the recipient gets the path. The pages show the picture in its place.
- `pasted_image.render_words` shows saved words on each page. It removes each image line and puts a small preview below the words.
  `render_joined_words` does the same for words that follow a label or stay on one line. `without_images` gives only the text.
- It reads two forms: `Image: <path>` and `Picture <number> (<name>) <path>`. The path must end with `pasted/<file>`.
- A closed code block stays as written. Another address or path stays as text.
- A box with pictures and no words saves the marker `Image:` as a full line. `review_submissions.PICTURE_MARKER` finds it.
  The marker never shows. While it has no picture line, the page shows "Picture". The word `Image:` in a sentence stays.
- A filed question without words has the title "Question about a picture". A New item without words has the title "Picture",
  after its type if the title has one, for example "Enhancement: Picture".
- The saved log entry links a later picture to its question by ID. `the_list.shown_questions` adds the picture lines to the words
  for display on Studio and Review. Mockups reads them from `question_pictures` in the picture record.
  Studio reads the same record for a filed Mockups question. The saved words, the filed exchange and the signed revision
  of a change card do not contain these lines. The Log shows such a line with its question, not a second time.
- A Review question without a List item does not show a picture that arrives after its words. The owner gets the picture path.
- When the server does not have the file of a picture line, the page shows "Picture not found".
- "Needs me" and "For you" use it for the words of a question.
- Mockups uses it for questions, answers and unconfirmed feedback. Studio uses it for item text, the latest status, questions, answers,
  the Log and the notes of an action that was not applied. A Studio row of unsent words shows "Picture" in place of the image lines.
- Review uses it for questions, answers, follow-ups and the Log.
- A Waiting reason, a Review log line and an older follow-up can keep the image path in the middle of a line.
  `render_joined_words` shows these.
- The Waiting reason in a Review row and in the heading of its card shows only the words. The Log of the card shows the picture.

### Ten rules for Studio saves

1. **Store first.** In `serve.py`, check the address, origin, request size and credentials before admission.
   `send_hold.Holds` syncs the request file and folder before HTTP 202. The action handler checks the words and item later.
2. **Apply once.** Use the same ID and body on retry. `Holds.request_key` separates different words that share an ID.
   The server orders related actions by due time. A List stop delays application of List actions.
3. **Keep the words when the action no longer fits.** `unapplied_saves.keep` records the button, words and reason.
   `finish` sends the producer a message. An old Go cannot approve a changed ask.
4. **Recover from the receipt.** Keep the request during application. Add each action to `save_receipts.check` and the receipt table below.
   Finish only the missing steps. A confirmed send stays confirmed if the result write fails.
5. **Keep the page token.** Reuse the private token across starts.
   On `stale_token`, `save_outbox.py` renews the token for the same draft and recipient.
   If the recipient left, the dialog handles the selection.
6. **Keep the browser copy.** Store the request before the first POST. Resume the POST, result read or confirmation after a reload.
   Keep each pending picture until its own reply arrives. The time limit stops only the tries.
7. **Send pictures separately.** File the words first. Use the original hold and picture number for each upload and retry.
   `picture_saves.py` reports an unreadable file by name.
8. **Keep long text.** Disable the button for a blank required field. New item shortens the title and keeps the full words.
9. **Retry an outage.** The outbox retains the request and reports `console-save-failed` to the outer console.
   A failed request write gives HTTP 503 with `console_down`. This event alone displays no outage view and sends no alert.
10. **Record the result.** Use `save_log.record` for the server transitions. Send the browser delay with confirmation.
    Keep the words and token out of the log.

Run the ten failure cases with `scripts/review_links/save_proof.py` from the checkout root.

```sh
systemd-run --user --scope --collect -q -p MemoryMax=8G -- \
  ./scripts/lib/py scripts/list_copy/list_copy.py run -- \
  /sealed/code/scripts/lib/py /sealed/code/scripts/review_links/save_proof.py
```

The proof uses the console and message outbox of a fresh sealed copy.
The copy includes only showrunner documents. The proof sets the copied List producer’s document path to the report directory so Studio offers that producer.
It kills the console during application and before a retry. It changes the saved result time for the late read.
Each line counts the complete texts on the item. Case 9 gives two counts because the same ID carries two different texts.
The proof exits with zero only when all ten cases pass. The address check stays active.

### Undo after Send

The following actions wait so the user can undo them.

1. Review items hold all answers, Later, and Validate.
2. The Studio holds Tell, Ask question, both Park choices, Unpark, Mark read, and Close.
3. Mockups holds Approved, Send Feedback, and Ask question.
4. New item holds every type, including Scheduled, on each console page.
5. The change browser holds each answer and the question Skip action.

The browser marks the send with `X-Undo-Hold: 1` and sets `X-Undo-Request` to a new request ID.
If the browser loses the response, a retry of the same action uses the same request ID.
The browser retries without a time limit.
The server uses this ID for the hold. A repeated POST returns the same hold and the remaining Undo time.
The server saves the body, with the Content-Type, Origin, Host and Accept headers, in `<root>/.review-link-holds/<id>.json`.
Only the owner can read the folder and its files. The server answers 202 with `X-Send-Hold: held`.
The 202 body gives the hold ID and the remaining Undo time in `seconds`.
The server allows a one-second grace period for late Undo requests.
After a visible Undo window, the browser waits for the remaining grace period before it reads the result.
The page sets the countdown start time to the time it shows the toast. A busy page could otherwise start the countdown at an older frame time, so the countdown ends before its Undo time.
If the reply gives zero Undo time, the browser reads the result at once and allows for any remaining grace in the deadline.
Each read has its own timeout.
A result read waits at most half of `page_request_timeout_seconds` (and at most 25 s) on the server, then answers `X-Send-Hold: pending`.
If the server cannot read the page timeout, it waits up to 0.25 s for the result.
Each pending answer gives the next read a new timeout.
A delivery that takes longer than the request timeout still returns its result, and the page clears the sent words (List 924).
The server stores the request immediately. It waits for the Undo time to end before it applies the action.
When `undo_seconds` is zero, the server stores the request and applies it immediately.
Go and No use the same store.
If a stored List, Go or No request has an ID and needs a retry, the server returns the result or the hold.
The page follows the hold until it gets the result.
A request with no ID ends with its reply. The server does not repeat it, because its next press is a new save.
In a List stop (`docs/as-built/list-stop.md`), the server also saves a List POST that has no Undo hold, with no Undo time.
It answers 202 with the hold ID and the reason "The server saved your action. It applies when the List is released."
Each held request stays pending until the release, also after a server restart, and then applies one time.
A page read that stops at the 300 s limit does not cancel the request.
In a List stop, the New item command reads until the result is final.
With no List stop, the command does not wait for a held save. It ends after `page_request_timeout_seconds` and says that the server has the item and repeats the save.
The text also tells the caller to run the same command again later to read the List number.
The command gives that text only when the server gave a hold for this request.
If the server gives no answer, the command says that the result is not known and that a second run is safe.
The command keeps its draft in both cases. A second run sends the same request ID, so it files the item only one time.
When the server finds the filed item at a repeat, its result also gives the List number, the owner and the producer.
New item shows the receipt after the save even when Undo is off.
The receipt preserves line breaks and fades for three seconds per line.
A successful Scheduled send keeps the dialog closed and refreshes the List.
Only an attachment warning or a missing List row requires a click after a save.

The toast says `Sent to <name>.` and shows an **Undo** button and a bar.
If the page has no receiver name, the toast says "Sending."
For an action that saves without a message, the toast says "Saved."
Later, Validate, Park, Unpark, Mark read, Close, and Skip also use "Saved."
The existing sender delivers any notice after the hold ends.
The toast reads the receiver name from the send control or the selected recipient.
The control uses the same name in its visible or accessible label.
For **Tell**, the toast uses the signed producer.
For **Ask question**, the List form signs the receiver ID and the name on the button.
A retry uses the button name from its signed form.
List Ask and Review refuse stale routes and keep the words for the current card.
A fresh List Ask can send the same words to a new receiver.
The previous question stays open with its original receiver.
A Review Question revision includes the owner name, the answer relay, and its name.
Review checks the legacy Question route under the owner lock and uses it for delivery.
For a Mockups answer with a linked List item, the toast names the owner and the producer who receive the words.
A Studio change form stays valid when only the owner or the producer of its item changes.
For **Does not work**, Review sends the words to the owner and the producer of the item at the time of the save.
If the names differ from the names on the button, the receipt shows the current names.
Mockups checks all pending recipients at release.
For a new linked answer, Mockups checks the producer under the List lock before it saves the answer.
A retry uses the producer saved with the answer.
The Retry button and toast name the recipients who still need the words.
The removed-picture success notice names the recipients of that send.
If the recipient set changes during the hold, Mockups keeps the words and refreshes the form.
If a draft can recover an earlier filing, the toast says "Sending."
The toast appears at the bottom right of the top window.
It sits 24 px from the bottom and right edges.
At 560 px or less, the right gutter is 16 px.
At 640 px or less, the stack is at most 280 px wide.
Stacked toasts share the right edge. Long names wrap.
The stack scrolls when it reaches the space reserved for the frozen header and a full card button.
The stack keeps room for a full toast and its Undo button within the viewport.
The page adds bottom scroll space and scroll padding from the top of the stack to the bottom of the page frame.
A linked Review card reduces its height by the same amount.
The card body scrolls when it has enough space between the header and footer.
The full card scrolls when the body cannot fit between them.
The server releases an accepted hold when its timer expires, even after a reload.
The page removes the scroll space from frames that close or when no toast is visible.
The toast uses the console colors.
The toast moves to the top open modal dialog, or to the page, so no dialog covers it or makes it inert.
The toast stays clear for the first half of the time and then fades out. The bar becomes shorter over the full time.
Mockups, Review, and List usually hide the item while the Undo toast is available.
The page frame keeps this visibility in memory for the view that sent the request.
Studio reads the current Review card when it refreshes an open Review window.
A Studio row stays in its place during the Tell Undo time, except in Answered.
Escape closes an open Studio row when focus is in the row. Menus and dialogs handle their own Escape keys.
A Response follow-up in a List dialog stays open until the Undo toast appears.
The Review save response uses the Boolean `words_saved` to confirm that it saved the submitted words.
A confirmed send clears only the draft that it sent.
Review and the List keep newer words in the card or in a copy beside a notice.
For a held send, **Undo** posts `/send-hold/<id>/undo`. The server replaces the saved request with an undone mark and answers 200.
A repeated Undo, after a lost answer, also gets 200.
The page then shows "Undone. Edit and send again." and keeps the draft.
**Undo** restores the item. If the item is still open, **Undo** focuses its editable draft field.
A failed send restores the item and its draft with the failure message.
Review and Studio keep a card with unsent words visible through refreshes, searches, and filter changes.
If another session closes the item, its row stays until the user sends or deletes the words.
An open row then says who closed the item and when. **Tell** can send the words. **Ask question** is disabled.
If the page cannot show the closed card yet, the old card stays and says only "This item is closed."
The closed card shows at once and takes each picture that is not saved.
An open card of an open item shows a new detail at once and keeps the words, the caret and each picture in its message box that is not saved.
A collapsed card also shows its new detail at once. The upload continues, and the card takes the picture when it has a message box again.
A card and its dialog show the same draft. The dialog shows only the saved pictures of the card. **Tell** in the dialog also takes the pictures that the card uploads.
The user can collapse the row and open it again to edit the words.
After a reload, the form follows the original request ID until the outbox receives the result.
While the server has not saved the words, the form shows them read-only with the reason.
A confirmed save clears only the submitted draft. A refusal keeps the words and shows the reason.
The duty holder receives the alert. The card omits the alert text.
If the action no longer applies, the server keeps the words on the item.
This includes a **Later** note that reaches the server after its deadline.
Once the server saves a Response, the page clears the submitted words and closes the card.
The server repeats an unconfirmed owner message with the same delivery key until the sender confirms delivery.
A second answer to a question with a saved answer gives no error.
The same words give the saved result. Other words stay on the List item and go to the asker with the saved answer.
The message says if the later words are an answer, feedback or a question. The closed question stays closed.
The server does this check on each save of a question. The check reads the staff once and one List row, about 0.07 s of CPU time.
If the List fails during this check, the server repeats the save.
Review files an answer on the List after it releases the save lock. The next try files an answer that the List missed.
The filing reads only the List rows that name the question, its linked row and its reserved row.
Review and Studio send the “Save failed” alert to the current `save-faults` duty holder.
A server on a copy of the List keeps the fault and sends no message, because the copy can hold real addresses.
Its save fault alerts are off, and it keeps each delivery alert, so it does not try them again. The journal gets one line for each program.
`session_send.send_words` refuses each send when `SHOWRUNNER_STATE_DIR` names a folder other than the normal one. A test run has its own guard.
The server tries the first alert immediately.
It includes the page, time, a safe card ID and its action when available, and a fixed reason.
The alert asks the holder to look for an open List item before making one.
The server creates and closes no List item. The alert omits the draft words.
A secret scan alert gives the file, line, and rule ID. It omits the secret.
The save report shows “Save failed at <time>; sent to <holder>” in the user's time zone.
The report names the holder who received the alert. A duty change does not change the name on that report.
With no holder, the server logs the duty command and asks the console owner to assign the duty.
The page reports the missing holder.
Review saves, Studio saves, and source loads each have one key. File names, times, and IDs do not change the key.
The server saves each pending alert before it sends the message outside the state lock.
The Alert recovery thread retries pending alerts after a restart and without another failure report.
After each unsuccessful send, the server waits `unrouted_alert_retry_seconds` from `review_links.conf` before it retries.
The server keeps the time of the last unsuccessful send across restarts.
Each message has a send key made from the page, the fault, and the message step. send.py sends each key once.
A send that passes its time limit has no known result. The page shows the alert as pending.
The retry uses the same key, so a late delivery and the retry give one copy.
When alert 79 is off, the server discards the alert. It sends no copy when the switch returns to on.
The first delivered alert starts the repeat interval.
`save_fault.repeat_minutes` in `review_links.conf` sets this interval. The default is 1440 minutes.
A failed attempt does not start the interval.
Each key normally allows three messages in that interval.

1. The first message reports the failure.
2. The next successful save and delivery on that page, or recovery of all sources, sends one “works again” message.
3. If the fault returns, the server sends “fails again” and “Do not make a second List item.”

If the save succeeds before the server sends “fails again”, the server cancels that message.
If the fault works again before its first message is delivered, the server sends one line with the failure time and the recovery time.
The next failure is then a new first failure.
If the save succeeds during delivery of “fails again”, the server confirms recovery with one more “works again” message.
The server then sends no further messages for that key until the interval ends.
The page keeps the name of the recipient who received the alert.
After the interval, another failure starts a new interval on delivery.
For a continuing fault, the alert counts further failures since the previous alert.
If delivery fails after a save, Review sends the failure alert after it replies to the browser.
The draft stays visible. The browser retries pending reports while the server records the alert.
Each pending report has its own timer. The retry delay starts at two seconds and doubles to a limit of 16 seconds.
An HTTP error or a network error keeps the report pending.
A lost reply or an expired held result shows that the save outcome is unknown.
The server keeps one record for each save. Review and the List use it to check the save outcome.
The server refuses the action if it cannot persist the pending attempt before the save.
Before it admits a hold, the server records the hold ID in the pending attempt.
Browser attempts for the same hold refer to the same record.
If the connection fails during replay, the request stays on disk.
Review reports the request as pending until the server confirms the result.
A result from an older server can report an interrupted send without a request body.
The server reads this result without another send. Review reports the outcome as unknown.
A page refresh or reconnect can check a pending report before its timer expires.
A report ends when the server confirms the outcome and there is no pending alert.
A confirmed hold refusal retires the hold ID. The next send uses a new ID, even when the words match.
The server records whether it saved the words and records the delivery ID before it sends the message.
For Response feedback, it records the delivery ID and retry target before it saves the feedback.
The server continues delivery if the attempt record write fails after the native save.
The server updates the record with the delivery result. The Undo result uses that record to report the outcome.
An attempt in progress stays pending. A refused attempt shows the refusal and the alert status.
An interrupted write stays pending if the server cannot confirm the save.
For Response feedback and follow-up questions, the hold stays pending if delivery fails, even after an HTTP 200 reply.
The server repeats only the message with the same delivery ID.
Recovery checks the delivery receipt and clears the page alert when it confirms delivery.
If the server has no record of the attempt, Review reports the connection error.
The server does not accept a late request for an attempt it reported missing. A retry sends a new attempt.
A saved attempt clears its entry when the outcome confirms that the server saved the words and reports no delivery failure.
A recovered delivery failure keeps the draft and its retry action.
**Got it** retries the saved feedback delivery, even after the closed Response leaves the index.
The retry uses the original delivery ID. It clears the draft after delivery succeeds.
Newer edits stay in the draft.
The List keeps pending attempts when a linked card closes. A List refresh can check them with the card closed.
Review reports refusals from the Undo checks and keeps the submitted words in the draft.
Confirmed Undo keeps the draft.
The New item dialog and the linked Review card reopen with the draft.
You can open a new draft or another linked card while a send waits.
The List keeps a separate recovery slot for each unresolved draft in the browser tab.
If the browser cannot read the reply, it keeps the draft and retries without a warning.
If a confirmed save has unavailable detail, the List shows the refresh error.
A successful List refresh clears the error.
A change browser answer goes back in the list with an **Open it** button.
**Undo** restores the Review or List row in the current sort order.
Undo after Unpark restores the row to Parked.
Unpark keeps a linked row visible during Undo and preserves its link.
Undo returns to a skipped question if the user stays at the next question.
The page tracks the request from the first POST until the server confirms the result or Undo.
The action POST uses `keepalive` for bodies of 64 KiB or less. Larger bodies use a regular POST.
After a failed `keepalive` POST, the page retries without `keepalive` with the same request ID.
The first `keepalive` POST can end after its page closes.
When the console page or the card frame closes, the page removes the toast and posts `/send-hold/<id>/send`.
The server sends the request at once. If the release arrives first, the server records it until the POST arrives.
A failed Undo leaves release on close active.

When the grace period ends, the server sends the saved request to its own bound address.
The normal handler then saves and sends, as for a send that does not wait.
If delivery fails after a confirmed save, the toast shows the delivery failure. The action stays saved.
An Undo after release gets 409.
The toast waits for the result, then shows `Too late to undo. Sent to <name>.`, the save text, or the failure.
The browser retries an Undo once if it loses the connection.
A failed Undo says "Undo failed. The send can still leave."
The toast still reads the result and shows any delivery failure.
The page reads `GET /send-hold/<id>`, with the same Tailscale and origin checks as the New item options.
The server answers 202 with `X-Send-Hold: pending` until the send ends.
The reply has `save_failed` while the last try did not save the action. It has no `save_failed` while only a delivery waits.
The reply has `save_applied` when the server applied the save and only its delivery waits. After a server start, the next try sets it again.
The header `X-Save-Fault` of this reply, and of each JSON error reply of 500 or more, names the cause. It never has the text of the error or a path.
It then gives the saved response, so each page shows its normal result.
The outbox stores each request in localStorage under `console-save:<id>` before the first POST.
All callers with the same ID share the entry and the promise of its reply.
The outbox sends requests in each slot in order, including after a reload.
With `replace:true`, a new request replaces an unsent request in the same slot.
The saves of the item form of one List item share a group. **Top** and **Clear top** are in the group.
A **Top** press while the form sends another save is not in the group. Tags, links and text edits are not in the group.
A newer save looks for older saves of its group that have no final reply.
These can be saves of another tab, saves of the page before a reload, or failed saves of the same window.
Before the newer save leaves, the outbox sends each older save that has no hold.
For an older save that has a hold, the outbox first posts `/send-hold/<id>/send`.
This post ends the Undo time of the older save. A later press on that Undo shows `Too late to undo.` and the save text.
A 409 answer means that the server did not end the Undo time. The older save already runs or ended, or its hold file is damaged. After a failed read of the hold file, the older save can also wait without a timer. The outbox then sends the complete older save.
The server repeats no save that it knows. In place of a damaged file, it writes the complete save and applies it before the newer save.
This repair does not reach a damaged file on the Mac after a restart of the Mac server. natedev then answers the post, and the newer save can apply first.
A save whose Undo belongs to the same window keeps its Undo time.
A save that the same window sends and that did not fail is already on its way. The newer save does not wait for it or send it again.
This is also true for a save of another tab or of an earlier page that this window already sends again.
If that older save fails after the newer save left, it arrives after the newer save. The next paragraph gives the result.

Each save names the older presses of its browser that have no final reply, in the header `X-Save-Older`. The Mac passes this header on.
These are all such presses, not only the saves of the group. The browser sets the list at the press, so the server compares no clock times.
When the server applies a press of the table below, it keeps the press and this list in the hold file of the press.
The hold file names the action, the item, the scope, the producer of a top priority, the tag, and whether **Top** starts work.
If an older press of the list arrives later, `press_order.py` compares the things that the two presses set. This stays true after a server restart.

| Press | Sets |
| --- | --- |
| **Park**, **Unpark**, and the buttons that remove or start a schedule | Parking and schedule of the item |
| Save a schedule | Parking, schedule, work state and queue place of the item |
| **Work on now**, **Add to queue**, and the queue buttons | Work state and queue place of the item |
| **Close** | All of these, and the end of the item |
| **Top**, **Clear top** | Top priority of the producer. A **Top** that starts work also sets the work state of its item. |
| Add or remove a tag | This tag of the item |

| The newer press sets | Older press |
| --- | --- |
| Nothing that the older press sets | It applies. |
| All that the older press sets | It does not apply. There is no notice and no note. |
| Only a part of it | It does not apply. It gets the `not-applied` note and message. |

For example, a late **Work on now** applies after **Unpark**, and a late **Close** gets a note after **Park**.
A late **Close**, also of one run, gets a note after **Top** of the same item, and a late work or queue press gets one after the schedule is removed.
**Clear top** replaces only presses of its own item. A late **Top** of another item applies.
A press for this run only does not cover an older press for more runs. The older press gets the note.
A replaced press with words, or with the instruction of a schedule, always gets the note and message.
A press that is not in the table applies as if it were not late, for example words, links and text edits.
This rule does not include each action that changes an item. For example, it does not include **Later** on a Review card (its park time), the choice of a mockup, and the order of the links.
When the server refuses the newer press, or an Undo ends it, the older press applies.
The server keeps this list as long as the hold file, `save.result_keep_days` after the confirmation.
Two disk faults are outside this rule, and the older press can then apply last:
- The server cannot read the hold file of the newer press at a restart, and the older press arrives before the next read.
- The first write of the newer press fails, and its repeat runs at the same time as the older press.

If the hold file of a save is incomplete or a read of it fails, the server answers 503. This is a failure.
If the server answers an older save with a failure, the newer save tries it again after 1, 2 and 5 seconds.
If the older save then fails again, the newer save leaves.
If the server gives no answer to an older save, the outbox reads `/console/health`.
If that answer is OK, the server runs. The try then counts as a failure, and the newer save leaves after the fourth failure.
If there is no OK answer, the server is down. The try does not count. The newer save waits and tries the older save again with the usual delays.
The Mac answers this read itself. If natedev is silent for longer than the delay below, a page of the Mac can send the newer save first.
Each older save and each health read has the limit `page_request_timeout_seconds`, now 15 seconds.
While the server runs, one silent older save thus delays a newer save by about 68 seconds: four tries of 15 seconds and 8 seconds of delays.
With slow health answers, this delay is at most 128 seconds. Each more older save that answers slowly can add 60 seconds.
After an outage, the delays between the tries can be longer.
The page shows the result of a newer press at once. Only the request waits.
The page uses `onStored` to check storage before it clears the words.
The entry contains the request ID, path, query, headers, body, item, button and first press time.
Its `unsavedReason` is `save_failed` after a pending reply with `save_failed`.
It is `server_error` after an error reply (500 or more) with a JSON body.
It is `no_answer` after a time-out, an error from a proxy or two dropped connections in sequence. A reload drops one connection, so one drop does not count.
A save that waits for an older save of its group gets `server_error` while the server runs, and `no_answer` while the server is down.
Its `fault` is the name from `X-Save-Fault`, `no_answer`, `no_network` or `older_save`. Without a name, it is `other`.
If an older save loses its connection, the newer save gets `no_answer`.
When a pending reply says that the server applied the save, the entry gets `reached`. No later fault gives it a reason.
If the server loses the press, the outbox removes `reached` and sends the press again.
If the window closes before that, the entry keeps its reason.
If the server saved a Go but cannot read it back, the result stays pending without `save_failed`.
The next normal reply removes the reason. Each change sends `console-save-changed`, so each window of the browser shows the same state.
The `hold` of an entry shows that the server has the press. The outbox removes it if the server lost the press.
The browser retries after 1, 2, 5 and 10 seconds, then every 15 seconds.
It also retries when the browser comes online, restores the page or shows it again.
When a window closes, it writes `leftAt` to its entries. A visible window of the console then continues the retries.
A window that ends without `pagehide`, for example after a crash, writes nothing. The retries continue when a console window becomes visible or loads.
The Accounts page and each List item press use `keepRefusal`.
After a successful write, the outbox keeps the refusal or unconfirmed reply under `console-refused:<id>` until a page takes it.
In a full browser store, the outbox removes the press before it tries again.
If the reason is too long, the outbox tries to store the words and the short reason `LONG_REFUSAL`.
For a Tell or an Ask with typed words, `KEPT_WORDS` adds that the words are still in the box.
The picture marker `Image:` and picture paths do not count as words. Ordinary text such as “Image: use the wide layout.” counts as words.
The outer console resumes the entries when a frame closes or the console reloads.
A stored hold ID resumes the result read. A completed read resumes confirmation.
While a delivery waits, the outbox reads the result after 250 ms, then after 500 ms, then each second.
The browser removes the entry after Undo or after confirmation and any picture uploads.
An entry with pictures that no open page can take back stays in the browser, for example after a refusal and a reload.
When storage fails, the page sends at once and keeps the words in the box until the final reply.
The agent question box on the List, the Review and Mockups answer boxes and the Kill dialog disable their buttons and make the words read-only.
The AWS page does the same for the wanted vCPU amounts.
The New item dialog disables all fields.
These boxes, except the vCPU fields, show "Sending your words. Keep this page open."
The List item composer shows this line only for a Tell or an Ask with typed words.
An Ask closes the item at the press. If you open it again before the reply, the composer shows the line.
A question card in a List item shows the line only for a typed answer that differs from the selected choice.
A picture alone shows no line. A separate Studio question page shows no line.
Go, Approve, choices in `[data-go-form]` and the rows at the top of Needs me leave at the press without a line.
When the page reports a failure, the reason replaces the line. The first lost connection gives no report.
The final reply or Undo removes the line from each copy. A refusal restores the words and buttons and shows its reason.
A save that the browser stores shows no line.
In Review and Mockups, the text goes away when you press Undo, before the reply.
A Mockups card leaves when the server accepts the send, so it shows the text only until then.
`heldFetch` shows and removes the text in the element that the box names as `closedStatus`.
Review and Mockups use `[data-save-wait]`. The Kill dialog uses `#kill-closed`. The New item dialog uses its saved line.
The List tracks each unstored request and updates `[data-save-wait]` in each copy, including copies that open during the wait.
The text stands between the box and its buttons. It is small and grey, but in the New item dialog it has the style of the saved line. `page_frame.SAVE_WAIT` and `page_frame.ANSWER_HELP_STYLE` give the line and its style to the Review, Mockups and List pages. Mockups and the agent question box show an error after the buttons, not in this line.
`[data-save-state]`, above the form of a Review card, shows the reason of a refusal and the Undo result.
Cancel, Escape and "Close without saving" do nothing during the wait.
During a New item Retry, Close and Cancel still work.
After a refusal, the box is open again with the same words.
After a lost connection, the outbox sends the same request again with the same request ID.
The box stays closed until the server replies, and the outage page names the press.
The wanted vCPU amounts do not use the outbox. After a lost connection, their fields open at once with the same amounts.
The Kill dialog stores its words for each run in the `sessionStorage` of the browser tab.
The next Kill dialog of that run shows typed words, and the words of a Kill that was refused, undone or has no reply.
This is also true after a reload. The dialog of another run does not show them.
An accepted Kill removes its sent words. Other stored words stay until the tab closes.
A returned picture goes back only to the dialog of its own run. When the box holds another run, the picture waits for the next dialog of its run.
A reload removes a waiting picture.
A 202 or a server error keeps the entry. Only a marked result ends a result read.
The page receives the final reply while the outbox confirms it in the background.
Confirmation ends on success or a 404 with a hold outcome.
The outer window receives the first failure time and any `console_down` code in the `console-save-failed` event.

Settings, Alerts and Accounts settings use zero delay. The time zone and Undo time keep their own Undo controls.
On the Accounts page, **Save** of a group's next move and **Clear** of ended moves also use zero delay.
A **Now** move of a group, **Stop move**, **Move back** and a move retry also use zero delay. The server does each of them one time.
A repeat of an action that still runs gets a 202 reply with `X-Send-Hold: held`. The page then reads the result of the first run.
A failure of these four actions is final. The server answers 409 with the reason and does not try again.
These four actions have no place in the order of the group's saves, so a long **Stop move** delays no other save.
Each attempt of **Stop move** has the time limit in `data-stop-timeout-seconds`.
**Now** moves in the profile window and login reads keep their own commands.
Pause and Resume use zero delay after the operator check. The page reads progress from the pending hold.
Recovery checks the affected staff tree before it starts the command again.
A List stop does not delay these settings or commands.
The server checks the address, page token and size before it stores a held request.
The server checks the signature of a List action, a Go or a No before it stores the request.
A repeat of this stored request applies after the secret file changes. It proves the store with the replay proof.
The first run of a stored request that does not wait for an earlier save also uses the result of this check.
If the server cannot read the signature key, it stores the request without this mark and checks the signature in each repeat.
The server applies the action only if the signature is correct.
If the check of a repeat fails, the request stays open in `.review-link-holds/<hold ID>.json` with its words, and the producer gets the alert.
It syncs the file and its folder before it answers 202.
`Holds._lock` guards only the memory. No sync or file write runs with this lock, so a slow write stops no page read.
`Holds._turn` keeps the changes of one hold in order: first write, early release, claim, Undo, result, alert and confirmation.
On the live server, the changes of other holds do not wait for this turn. The List fixture server has one store lock for all turns.
A later change of the same hold waits until the write ends. The hourly cleanup skips a hold that is active or has a turn.
A second request with the same ID waits for the first write and gets the same hold.
During the first write, the server does not list the send as a waiting press, and a result read answers pending.
The Mac answers this read itself and does not ask natedev. It also keeps an early release of the same press.
A picture delete or a Sequence unlink that joins an active hold takes the turn of that hold.
If an Undo ends the hold first, the later press gets its own hold.
A result read of a joined request waits for the join write only for its normal wait time. Then it answers pending.
A later send of the same order group does not apply before a send whose first write still runs.
The server stops only when no hold has a turn.
In `serve.py`, `admission_lock` and the lock of `ReviewSaveAttempts` still admit one stored POST at a time.
If the request write fails, the server answers 503 with the code `console_down`.
The server keeps the first request if another request uses the same ID with different words.
It derives the second ID from the first ID, the path and the request body.
For New item, `send_hold.draft_identity` excludes the token. The server also accepts a matching full body digest from an older hold.
Fields that the server adds for replay do not change the digest.
The List form keeps the signed prefix and gets a retry suffix.
A Review attempt or a New item draft gets a separate ID.
A repeat with the same body uses the same ID.

1. In `pending`, the file holds the path, headers, body, request ID and due time.
   Early release updates the due time on disk. If that write fails, the server still starts the send.
   Undo can replace the request with an `undone` mark.
2. In `applying`, the file keeps these fields. The handler checks the text and the item at this step.
3. In `released`, the file holds the response. For a form of a moved record, the result waits until the server clears the save fault, for at most 5 seconds after the reply. A failed result write leaves the request on disk. The page can read the result from memory.
4. In `confirmed`, the file keeps the request digest, confirmation time, any picture receipts and the state of their alert. If the reply proved the save, the file also keeps its short facts. A repeat starts no new action.

On restart, the server checks each `applying` request against its receipt before it applies later requests in the same group.
List requests and other requests have separate groups. A List stop delays only List actions.
A complete receipt supplies the result. A partial receipt lets the handler finish the missing steps with the same ID.
The handler uses the signed request ID when the form supplies one.
For an action that needs 32 hexadecimal digits, the server adds leading zeros to the 24-digit hold ID.
The server applies requests in due time order for each item, picture, owner queue, producer priority and setting.
The server retries failed reads and List admission. It reports incomplete requests on stderr and keeps their files.
A failed attempt usually delays later requests for the same item or shared value.
The server retries after `save.retry_seconds` in `config/review_links.conf` (5 seconds).
An approval keeps its place until it returns a pending reply.
Between attempts, it then lets later requests for the same item or shared value proceed.
A later approval can replace the open press. The server runs only one save at a time for each shared value.
The server stores new requests during shutdown. The next process applies them.

A read keeps the result. A page can confirm receipt with `POST /send-hold/<id>/confirm`.
Confirmation removes an applied result from disk or memory and cancels any retry of the result write.
Confirmation keeps a refusal. Another tab then reads the same refusal and returns the words to the editor.
The server writes the browser delay once before it records confirmation.
A repeated confirmation returns 200. Each successful confirmation gives the time limit for the picture tries in `keep_seconds`.
A final read has `X-Send-Hold-Outcome: result`.
After confirmation of an applied result, a read returns 404 and a repeated POST returns 200. Both give the outcome `confirmed`.
If the file has the facts of the reply, both also have `reply`. It has the state, `words_saved` and the delivery state with its key, but no words.
For a Review save, the server adds the fields from the record of the save.
The delivery state can be old. For a pending delivery, the page uses the key to read the present result. It shows no success before the delivery.
The facts of a press that did not apply include its reason. The reason can name an earlier answer choice. The page shows it, and the save log does not have it.
A reply with status 202, the state `pending`, `send_failure`, `words_receipt: false` or lost words gives no facts. An old confirmation mark also has none.
Another tab uses its stored reply, or `reply`. Without them, the page says “The server did not confirm the save.” and keeps the words. It does not send the action again.
After `save.result_keep_days` (30 days), the sweep replaces an unread applied result with a confirmation mark. It removes a refusal after two such periods.
The sweep removes a confirmation mark or an Undo mark after 30 days from its creation.
The sweep keeps each file that the server cannot read, and a refusal beside such a file.
The file can be the only copy of a press, so only a POST with the same request ID replaces it. That POST has the complete press.
The action possibly ran before the damage, so the server checks its receipt first and gives no Undo time for that POST.
Only for such a POST, the server reads the save log for the request ID. The log then decides what the server does:

- Stored: the receipt check uses the first stored time. If it finds no receipt, the action runs.
- Applied or kept, or confirmed with no result line: the action does not run again.
  If the check finds no receipt or only a refusal, the server writes a confirmation mark. It copies the facts of the reply from the log line.
  An old line, a `kept by rule 3` line and a missing result line have no facts, so they do not prove that the words are saved.
- Undone: the server writes an Undo mark, and the action does not run.
- Refused, no line, or a line for a different item or action: the receipt check uses the time of the new POST. If it finds no receipt, the action runs.

If the server cannot read the log, the POST gets HTTP 503 and the damaged file stays. The browser tries again.
If a page closes before its POST arrives, its early release writes a `closing` mark only when no file is there.
The producer gets one alert for a damaged file. See “Receipts for held saves”.

### Pictures after the words

The browser sends the picture count in `X-Save-Pictures` with the words.
A picture that the server refuses stays in the browser. The outbox sends it again. A later save does not wait for it.
These tries use the same waits as the words. They stop `save.result_keep_days` (30 days) after the press, and the picture stays in the browser.
A page that loads after that time starts no try. The page shows no notice.
If a picture is still missing after `save.receipt_alert_minutes` (60 minutes), the server sends one alert. The time starts when the server applies the save.
After a refusal, the open page takes its pictures back. If that page is closed, the browser keeps them and does not send them.
The server files the words and starts delivery before any picture arrives.
The hold keeps the count, destination, results by picture number and alert state after the browser confirms the words.
The same sweep removes missing picture entries and completed receipts with the hold.

The browser can send each file to `POST /console/save-picture` with the query fields `hold`, `number` and `name`. Picture numbers start at 1.
The server checks the type, byte limits and contents. It adds a valid picture to the original item or message.
A late picture keeps the filing digest. Older forms can still send images with the words.
The producer gets a separate line with the file name and path or the reason the server could not read the picture.
A repeat returns the first result. The browser can retry a lost response or a temporary failure.

### Save log and recovery

`change_page.deliver_with_outcome` keeps a confirmed send successful if the server cannot write its delivery result.
A message that the sender keeps for later still needs confirmation.
`ReviewSaveAttempts` uses the saved delivery intent and result to clear a stale failure during recovery.

During the first Review build, `ReviewSnapshotCache.for_page` can raise `ReviewStarting`.
A data request then gets HTTP 503 with `starting`. A document waits for the build through `ReviewSnapshotCache.get`.
`readReviewPage` retries with a fresh timeout. A failed build keeps its error until publication succeeds.

The server records the UTC time, request ID, item, action, state and delay in seconds in `<root>/.review-link-save-log.jsonl`.
When the item or question changes, the server keeps the words and the button name in a `not-applied` message.
The message uses the request ID. It goes to the producer and leaves the item state and the current ask unchanged.
The server keeps one note per request in `<root>/.review-link-unapplied/`. The item shows the newest note and each text of an unsent Go.
The page gets its reply when the item has the words. The List timer sends an unconfirmed message again. The message does not delay a later save of the item.
A failed `not-applied` message causes one alert and shows the missing name until that message arrives.
The server start puts each pending message of a Review row into the retry worker, so the message needs no second restart.
When the Review record is gone, the message keeps the key of its first send. Without a first send, the server saves a delivery record that the start can repeat.
Only a confirmed message or a message that the sender keeps durably is complete. An unknown result stays pending.
The next answer to the changed ask removes its note. The words stay in the item.
When the server has no record of a Go but its folder exists, an open page sends the words of that Go with `delivery-mode=lost`.
The server keeps them in the same note and sends the same `not-applied` message. The words never count as a Go.
The note says `The server lost its record.` and replaces the green Go line of that ask. The server refuses the request when the record exists or the Go has no words. After a refusal, the page reads the state once more. If the Go is still lost, the page returns the words with the reason of the server and sends them no more.
The note leaves the page after a later Go gets an answer.
When the team started the Go before the loss, the producer gets the words and the item shows no note.
The same words of one Go make one message. After a failed send, the page sends them again at each refresh, also when the card of that item is closed. It stops when the server has the words or refuses them.
The browser keeps the words of a Go in `localStorage` under `studio-go-words/` from the press. A page reload or a closed tab does not lose them.
Each ask, answer and text has its own record, so other words for the same ask do not replace the first words.
The words leave the browser only when the server has these same words with the same answer, or when the empty words field of the open card shows them.
At a refresh, one `POST /console/list-go-words` sends each kept Go with its words and its answer. The server compares them with the Go record, the `not-applied` notes and messages, and the stored sends. A page without such words sends no request.

| State | Meaning | What the page does |
| --- | --- | --- |
| `delivered` | The server has these words, and no delivery is open. | Removes the words and their notice. |
| `waiting` | The server has these words. The sender has not confirmed delivery. | Keeps the words and shows the retry button. |
| `stored` | The server holds the Go and applies it later, for example during a List stop, or a send of the Go still runs. | Shows “Saved. Delivery is pending.” without a retry button. |
| `lost` | The server has no record of this Go. | Sends the words with `delivery-mode=lost`. |
| `other` | The saved Go has no words, other words or another answer. | Shows “Not sent: Your words are not in the saved Go.” |
| `unsaved` | The server has no save of this Go. | Shows “Not sent: The Go could not be saved. Try again.” |
| `unknown` | The server cannot read a record, or its form secret changed and the token of the words is no longer valid. | Keeps the words and reads again at the next refresh. |

The page shows `other` and `unsaved` after two reads, because another tab can still send the Go. The notice goes away when a later read finds the Go.
During a List stop, the tab that sent the Go waits for the reply. It shows no state of these words until the stop ends.
The same answer says for each kept Go if its item is closed and if it has a words field. A closed item has no words field. An item that waits for an answer can also have none. The page uses the loaded card only when the server says that the item has no field. When the server cannot read the item, the staff or a linked change, it says that the item has a words field. The words then stay with nate. The server writes the error to its log, but not for a removed item.
For these items, the page sends the words of `other` and `unsaved` with `delivery-mode=unsent`. The server reads the state again and refuses words that it has.
The server keeps the words in a note and sends one `not-applied` message to the producer. The words never count as a Go or an answer.
The note says that the words are not in the saved Go, or that the server did not save the Go. Each unsent text has its own note. The note has no time, because the server does not know the time of the press.
The browser then forgets the words. If the send fails, the notice shows all unsent words of the ask, and the page sends them again after the next read. After a refusal, it sends them again only after a page load.
An open item keeps its words with nate, also when the page has no row or an old row of it. Without a row, the notice above the list shows the words. A card body from before the item opened again does not count. An item that the server cannot read counts as `unknown`.
When the server says that the item has a words field and the page has an old card, the words stay with nate. The notice shows them until the new card loads and its field takes them. The notice then keeps only the reason. A newer notice of the same ask stays.
Each read decides again where the words go. When an item opens again after a failed send, its words return to the field.
A removed item cannot take a note, so its words stay in the browser and in the notice.
When the page has no words of a lost Go, the card shows the same note without words at its next load. A missing folder is no loss.
The message to the producer says that the server lost the record, that the ask stays closed and that a new ask is necessary.
A lost answer or approval stays in the item. The producer gets the words, and the item shows no note.
A status or retry request for a lost Go gets `words_delivery: lost` and ends. The page then sends the words with `delivery-mode=lost` and shows a failed send.
A `producer-assignment`, `owner-assignment`, `scheduled-assignment` or `start-assignment` message stays in the item until its delivery.
The List shows no log entry for it. The server start sends it again with its own words.

The log states are `stored`, `applied`, `refused`, `kept by rule 3`, `undone` and `confirmed`.
The confirmation POST has an empty body. It carries `X-Undo-Request`, `X-Save-Pressed-Ms` and `X-Save-Delay-Ms`.
The browser uses Unix milliseconds for the first press. It measures the delay through the final result read.
Only the first confirmation of a released hold records `pressed_ms` and the browser delay in `delay_seconds`.
The server accepts a confirmation for a missing hold without a log entry.
A 4xx response records `refused`. The log excludes the words and the page token.
An `applied` line has the short facts of the reply in `reply` if they prove the save.
If the server cannot write the Undo mark, Undo answers 503 and the send still leaves.
The live server keeps the request token of its pages in `.review-link-page-token` in its private store, with mode `0600`.
The token stays the same after a restart, so an open page can save and a held New item can leave.
If the file is not valid, the server makes a new token. The journal shows the fault, but not the token.
A page with an old token then gets the stale token answer.
The New item window loads the new token and sends again, with a new Undo time.
Studio checks the signed keeper, item and request before it accepts an Undo hold.
Review checks the family route when it saves a form, including a send after Undo or a List stop.
After a move, Studio saves nate’s words, the button name and the old link as one message on the item.
It sends the message to the owner. It keeps the state, marks, owner and queue position, even for a closed item.
For a closed record without an item, New item files a task with the List owner.
The reply includes `studio_url`. The save notice links to **List item <number>**.
A second send with the same request ID returns the same result. Startup recovery sends any pending message.
The move map identifies the item. The server also accepts the original submission key.
A request ID identifies one save across retries and restarts.
The server keeps the old question file intact.

| Writer | Record with an item | Record without an item |
| --- | --- | --- |
| Review or the old browser | Save one message for the owner. | File one task with the List owner. |
| Screenshot | Attach the image to the registered submission. For history alone, send the saved image path. | File a task with the saved image path. |
| Reply proof | Keep the saved hash of an old wait under the original identity. A new wait has no proof. | Use the same proof store. |
| For you **Close item** | Save the button and link. Keep the open or closed state. | File a task with the button and link. |
| `close_questions` | Close eligible open registrations. Skip old files. | The old record reads as closed. |
| `close_refusal_questions` | Close open registrations. Skip old files. | The old record reads as closed. |
| `save_studio_refusal_end` | Update the open registration with the close. | No Studio item can start this close. |
| Staff withdrawal | Save the withdrawal with the List close. | No List item can start this close. |
| Delivery recovery | Resume the saved delivery. Send an unclaimed message to the item owner. | Resume the saved delivery or file a task for the unclaimed message. |
| `move_question_history` | Save the history on the item. | Skip the record. |

New staff questions, refusals and page questions use List paths.
The outstanding list reserves a source name before it allocates the List path.

After the move, the plan identifies each old change, including hana/A1 through A9 and hana/D1 through D4.
If the plan file is missing after the move, the server keeps the form in the hold log and retries the save.
A new request from an old form follows the current `reviews` link, even when the plan has no item for the key.
If several items hold the link, the server prefers an item outside Closed, then the latest opening, then the highest number.
Without a current link, the server uses the item in the plan.
A withdrawn row without a planned item stays in the table for reading only.
Without a current link or a planned item, the server files a Question with the words, button and link.
The receipt check and the save share one List scan.
After a transfer, a retry returns the link to the item that holds the original request.
The server completes a pending delivery once and skips a message it already sent.

At release, the server uses the hold ID to commit the saved Studio request.
The release uses the token check from hold admission.
It still checks the current item state and action requirements.
Studio refreshes a form that uses an expired key and keeps its draft.
The `.review-link-` prefix keeps the folder private: a GET of a saved request gets 404.
An undo needs the console host and origin, as other POST requests do.

### Sweep

`sweep_snapshots(root: Path, now: float, *, stopping) -> int` deletes expired snapshot folders and returns the number deleted.
`ReviewLinksServer.start_snapshot_sweep` runs it in the `Snapshot sweep` thread, so the page answers during a sweep.
The first sweep starts after the port is open. On natedev, it is the start job after the check of the List index (`start_order.py`).
The Mac checks no List index, so its first sweep does not wait.
It waits at most 15 seconds for its turn. A server close during this wait runs no sweep.
A later sweep does not wait. The next one starts after each `snapshot_sweep_seconds` interval.
That interval starts at one hour.
One sweep runs at a time. If a sweep still runs when the next one is due, the server waits for the next interval.
When the server closes, the sweep stops before it checks the next folder. No sweep starts after the close.
The close waits for the sweep, and for all other workers together, at most `page_request_timeout_seconds`.
A code restart ends the sweep with the process image. A folder that is only partly deleted expires again after its retention time.
The accept loop still expires Review receipts, page captures and send holds itself.

The sweep skips `change-images/` at any age. It deletes no change picture.

Run `scripts/lib/py scripts/review_links/images.py unclaimed` to list old pictures that no source names.
The command only reads and takes no lock. A save can name a picture after the scan.
Before removal, read all sources again under `change_review.image_reference_lock`.
Keep the lock and remove only pictures that still have no name.

The command counts real picture folders with names that match `image_store.IDENTITY`.
It skips symlinks. It prints the count of unclaimed folders older than `change_image_unclaimed_days` and the total count.
It prints the counts even for zero matches. Then it prints each full path in name order.

The command checks these sources in order, even when no picture qualifies.

1. It reads each `Change-Review:` line in local commits outside `refs/remotes/origin/main`, including commits in linked worktrees.
2. It reads the text of each file in `.change-publication/` under the review root.
3. It reads the saved text of each open or closed List item, including its changes.
4. It reads pending and reviewed rows with or without an Item.
   It checks each list in the review folder and each list that a showrunner's production document on this machine names.

The command reads each local checkout from `build_targets.repositories` and the `main_checkout.` keys in `build_folders`.
It makes no fetch. It cannot see a commit that exists only on another machine.
A missing plan folder means no saved plans. The command skips a plan that disappears before the read.
It skips a named list without a file if the list folder exists.

It returns 1 with one line on stderr and nothing on stdout for these errors.

- The picture folder is missing, is a symlink or cannot be read.
- The command cannot read a candidate folder. It skips a folder that disappears during the read.
- A checkout or its `refs/remotes/origin/main` is missing. Git fails or exceeds its time limit.
- The command cannot read the plan folder or a saved plan.
- The List root is missing, the scan finds no item or the command cannot read an item.
- The review folder is missing or contains no review list.
- A review list is not a regular file, cannot be read or is in a missing folder.
- The command cannot read the staff record or a production document.
- A local live or wrapped production document is missing or is not a file.

- `snapshot_retention_seconds` sets the expiration age and starts at seven days.
  Each publish resets the folder modification time.
  The sweep deletes expired folders at its next run.
  A stopped server sweeps at its next start.
- The sweep keeps the fixed `console/` folder and the `images/` folder at any age.
- At the root, the sweep checks `is_symlink()` before `is_dir()`, so it never follows a symlink. It skips symlinks and entries that are not folders, for example `.index.json`, `.index.lock` and temporary files.
- A root folder is a flat snapshot when its name is six lowercase letters or digits and it holds no subfolder and no symlink. The sweep deletes a flat snapshot as one folder.
- Any other root folder is a session folder of the older `<session>/<UTC stamp>-<label>-<unique suffix>/` layout. The sweep checks each child folder on its own, skips child symlinks and never deletes the session folder.
- An `OSError` on the root listing, on an entry check or on a delete prints `review-links sweep: <path>: <error>` to stderr, and the sweep goes on to the next entry. A folder that is gone before its delete is skipped with no line. Any other fault ends that sweep with one `review-links sweep:` line, and the next sweep runs at its time.
- The sweep does not take the index lock and does not change the index. The next publish drops the entries of deleted folders.

### Services

Both machines import `/etc/nixos/modules/common/review-links.nix`. It defines the job `nate.jobs.review-links` with `keepAlive = true` and the script `exec "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/review_links/serve.py"`. The job runs the script from the `~/.claude` checkout, not from a Nix store copy, with the user's `PATH`, which has `python3` and `tailscale`. The backends `/etc/nixos/modules/linux/nate-backend.nix` (systemd) and `/etc/nixos/modules/darwin/nate-backend.nix` (launchd) turn the job into the service on each machine. The services set no `REVIEW_LINKS_ROOT` and no `REVIEW_LINKS_HOST`.

- natedev: the systemd user unit `review-links`. The backend sets `Type=simple`, `Restart=always` and `WantedBy=default.target`. `modules/linux/review-links.nix` adds `RestartSec=10s`, `StartLimitIntervalSec=0` and the firewall line `networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ 8765 ];`. Logs go to the user journal.
- Mac: the launchd user agent `org.nixos.review-links`. The backend makes `launchd.user.agents.review-links` with `KeepAlive = true` and `RunAtLoad = true`. It sets no `Label`, so the nix-darwin prefix `org.nixos` names the agent. There is no darwin-only module. The default launchd `ThrottleInterval` of 10 s is the restart gap. stdout and stderr go to `~/Library/Logs/nate-jobs/review-links.log`.

## Invariants

- Ordinary snapshot content changes only when the same file set is published again without `--new`. Change pages read the change review records at request time. Their publisher writes only a private manifest and placeholder into the snapshot folder; the sweep deletes whole folders.
- A new ID never takes an existing folder. The exclusive `mkdir` refuses a taken ID.
- Each output and the index change by one `os.replace` of a complete temporary file in the same folder. A reader gets the old bytes or the new bytes, never part of a file.
- Every index read, ID pick, snapshot write, cleanup and index write happens under the one `flock` on `<root>/.index.lock`.
- A refused request writes nothing. The input checks and the host lookup run before the publisher creates the root or takes the lock. The one exception is the 10-tries ID refusal: it can leave the root and `.index.lock`, but no snapshot and no index change.
- New snapshot folders hold only regular files. The flat-or-legacy test of the sweep depends on this.
- `atomic_file` names temporary files `.<target>.<pid>.<random>.tmp`. Its `temporary_target` function identifies these names. The server hides every atomic temporary file, including temporary files for public outputs. The publisher refuses snapshot inputs with these names, index names, or the `.review-link-` prefix. For example, `.draft.txt.123.456.tmp` is a reserved snapshot input name.
- The server binds only the IPv4 address from `tailscale ip -4`. `--port` changes only the port. The server exits 1 when that address is gone or changes, and it never serves on an old address.
- The server serves regular files under the resolved root and the selected rows of published change pages, and never lists a folder. It never serves index files, page manifests or unfinished writes, including names in a different letter case.
- One failed sweep entry never stops the server or the sweep of other entries. The sweep never follows a symlink.
- The configured sweep deletes expired snapshots.
  A session end deletes nothing.
- The skill gives a link only after `curl` on the same machine returns `200`, and only for the review-links service, never for a hand-run server.
- Pages and messages show no I, C, Q, P or E number (List 2304). A change with a List item shows the item as `#2290`. A change with no item shows no number. The change details show `item: #2290` and the Needs me Item field shows `#2290`. Commands in messages keep the row and question ids, so an agent can act on them.

## Gotchas

- **Test port.** The publisher uses `server_port`.
  A server with another `--port` is not at the printed link.
- **Mac case-insensitive filesystem.** The publisher compares output names after `str.casefold`, which is full Unicode case folding. `Report.txt` and `report.txt` collide. `Straße.txt` and `STRASSE.txt` collide. `Review.md`, with its `Review.html`, collides with `review.HTML`. This stops one output from overwriting another on the Mac.
- **Private filenames.** `private_name` uses case folding before it checks names. It blocks index names, the `.review-link-` prefix, and atomic temporary names. The server checks names before and after it resolves symlinks. These checks hide page manifests and unfinished writes on both machines.
- **Symlink aliases.** The key uses the resolved path and the published name. A symlink with a different name gets its own ID and its own copy, and the original link stays. A path through a symlinked folder to a file with the same name reuses the ID.
- **The legacy `manual/` folder.** `manual` is six lowercase letters, so it matches the ID pattern. A new snapshot never holds a subfolder or a symlink. So a six-character folder that holds one is a legacy session, and the sweep checks its children one by one. A `manual/` that holds only a symlink keeps it. Empty legacy session folders stay.
- **Links between Markdown files.** A `.md` output goes out as `text/plain`, so a link to `other.md` opens the raw text. Link to `other.html` for the rendered page.
- **Raw HTML.** GitHub renders raw HTML such as `<details>`, and this page shows it as text. Keep a draft for GitHub in plain Markdown, so it looks the same in both places.
- **PDF and other binary files** go out as `text/plain; charset=utf-8` with `nosniff`, so the browser shows them as text.
- **`--new`.** Later runs without `--new` refresh the new folder. The old folder keeps its content until the sweep deletes it, and no run can refresh it again.
- **Atomic per file, not per bundle.** During a refresh of several files, a reader can see one new file next to one old file.
- **A bad index stops all publishing.** If `.index.json` is not valid JSON or is not a JSON object, every run exits 2 until someone repairs or removes the file.
- **`REVIEW_LINKS_ROOT` in a session.** A session that sets it publishes to a folder that the service does not serve, and its links return 404. The `curl` check finds this.
- **Code changes restart the server.** The next scheduled code check detects changes to loaded modules under the checkout and replaces the server process.
  Other publisher changes take effect at the next publisher run.
  These changes need no rebuild.
- **Sweep and refresh at the same moment.** The sweep of snapshot folders takes no lock. A refresh of the folder that the sweep deletes at that moment can fail, or can print a link that returns 404. The `curl` check finds this, and a second run gets a new ID.

## Why

- **An IPv4 literal, not a MagicDNS name.** On natedev, `/etc/hosts` maps the short name `natedev` to local addresses, for example `127.0.0.2`, where the server does not listen. So a `curl` check or a browser on natedev fails with that name. A bare `natedev` URL also failed in the user's browser on the Mac, although the Mac resolver returned the Tailscale address of natedev. The literal is the address that the server binds.
- **A short URL.** The URL must not wrap in a terminal. The target is 60 characters. The IPv4 address of each machine has 13 characters, so a 20-character file name gives 53 characters, and a test checks the limit. The full name `natedev.tail21e383.ts.net` gives 65 characters. Percent-encoding makes names longer: a space becomes `%20`, and each non-ASCII letter becomes 6 or more characters.
- **Plain HTTP on the tailnet, no `tailscale serve`.** The server binds only the Tailscale address, so only tailnet devices can reach it. One user service per machine needs no change to the Tailscale configuration. HTTPS, `tailscale serve` and access from outside the tailnet are out of scope.
- **`marked` in the browser.** natedev has no `pandoc` and no Python `markdown` module, so the publisher does not render Markdown itself. The escaped `<pre>` keeps the page readable with no network.
- **Snapshots and change pages.** Ordinary files are copied into the served root and stay after their publishing session ends. Change pages instead show only the review rows authorized by their private manifests. Both expire through the configured sweep.
- **Refresh in place.** A second run on the same file set updates the same link, so the user refreshes the page that is already open to see an edit. `--new` keeps the old content when a separate link is necessary.
- **Exit 1 on an address change.** A socket stays bound to one address, and only a new process can bind a new address. Exit 1 makes the service manager start the server again on the current address.
- **`StartLimitIntervalSec=0` and `RestartSec=10s`.** When Tailscale is down at login, the server exits 1 at once. A user unit cannot order itself after the system's `tailscaled.service`, so the restart every 10 s is the wait. The systemd defaults, a 100 ms restart delay and a limit of five starts in ten seconds, would stop the unit for good before the tailnet returns.
- **The firewall line.** Port 8765 on the Tailscale address of natedev answered the Mac with no firewall rule for it. The active `firewall-start` script trusts only `lo`, so the probable path is the `ts-input` chain of tailscaled. Nobody has read that chain, because it needs root (`iptables -S ts-input`). The rule states the intent and keeps the port open if that chain changes.
- **The script from `~/.claude`.** Script updates reach both machines with no rebuild.
- **The symlink check comes first in the sweep.** A legacy session can hold only links to targets that the sweep cannot read. The sweep checks for a link first, so it does not follow the link or fail on it.

## Service checks

natedev:

```sh
systemctl --user status review-links
journalctl --user -u review-links -n 30
systemctl --user restart review-links
```

The journal shows the line `review-links: serving <root> on <address>:8765`, then the `review-links start:` line with the start times, and one access line per request. It shows a `review-links sweep:` line for each entry that the sweep skips on an error, and a `review-links: tailscale address ...` line before each exit on an address loss.

Mac (from natedev, put each command in `ssh mac '...'`; the single quotes make `$(id -u)` run on the Mac):

```sh
launchctl print gui/$(id -u)/org.nixos.review-links
launchctl kickstart -k gui/$(id -u)/org.nixos.review-links
tail -n 30 ~/Library/Logs/nate-jobs/review-links.log
```

Before you give a link, fetch it on the machine that printed it:

```sh
curl -s -o /dev/null -w '%{http_code}' '<URL>'
```

Give the link only if the result is `200`. To see the page title too, run `curl -s '<URL>' | grep -o '<title>[^<]*</title>'`. To check from the other machine, run the same `curl` there, for example from natedev: `ssh mac "curl -s -o /dev/null -w '%{http_code}' '<URL>'"`. If a link fails, compare the URL host with `tailscale ip -4` (on the Mac, `tailscale --socket=/var/run/tailscaled.socket ip -4`), and check that the service is active.


## Configuration

### Code changes

`ReviewLinksServer.service_actions` checks loaded checkout modules through `loaded_module_stamps`.
`code_check_seconds` in `config/review_links.conf` sets the interval, initially five seconds.
Each stamp holds `st_mtime_ns` and `st_size`.
An unreadable file, a file modified at or after process start, or a changed stamp raises `CodeChanged`.
The server prints the changed path, closes its socket, and calls `os.execv(sys.executable, sys.orig_argv)`.
The replacement keeps the pid and environment.
A failed replacement exits for the service manager to restart.
An active verdict delivery postpones the code check without replacing the saved stamps.
The next check can therefore detect the same change.
No merge-time restart command is needed.
The verdict code in `change_review`, `feature_log` and `atomic_file` is loaded into the server, so a change to it also replaces the server process.

### Settings

The scripts read `config/review_links.conf` through `scripts/lib/conf.py` when each operation starts.
`server_port` selects the server port and the port in published URLs.
`tailscale_timeout_seconds` limits address commands.
`snapshot_retention_seconds` controls snapshot age.
`snapshot_sweep_seconds` and `tailscale_check_seconds` control the server checks.
`snapshot_allocation_tries` limits folder allocation attempts.
`delivery_tries` limits relay attempts in `send.py`. Review makes one call per recipient.
For each delivery key and recipient, `send_once` records the first failure in the shared limit record (List 1124).
The process skips repeated failures for that pair until a send to that recipient is confirmed.
A restart clears the process memory, so the next failure can add another line.
Use `limit_stops.py --since` to read the record.
The server records each failed scheduled notice separately. A queued notice is not a failure. A kept notice is a failure. A notice uses the urgent route, so KEPT means that it did not pass the review hold (List 680).
The server tries each alert even if an earlier alert fails.
`feedback_rows` sets the textarea height from 1 to 20 rows and starts at 5.
`undo_seconds` sets how long a send waits for Undo, from 0 to 60 seconds, and starts at 10. Zero turns Undo off. Each send reads it.
Each picture delete reads `undo_seconds.remove`. It accepts 1 to 60 seconds and starts at 5.
`undo_seconds_slider_min` and `undo_seconds_slider_max` set the Settings slider range, from 1 to 60 seconds; they start at 1 and 10.
The minimum must be below the maximum. Otherwise Settings shows an error, and each send uses `undo_seconds`.
A saved time outside the range also uses `undo_seconds`. `undo_seconds_choices` has no reader.
`review_words_rows` sets the height of the Review page **Your words** box from 1 to 20 rows and starts at 4.
The List and Review pages read the parking settings at each render.
`later_soon_minutes` is 1 to 1440 minutes and starts at 60.
`later_morning` is an HH:MM time from 00:00 to 23:59 in the user zone. It starts at 09:00.
`later_week_day` is a full English weekday name with an initial capital. It starts at Monday.
`later_week_time` uses the same format as `later_morning` and starts at 09:00.
`park_time_step_minutes` is 1 to 60 minutes and starts at 15.
The duty in `unrouted_alert_recipient` selects the recipient of routing alerts, except for a producer with no current session.
The duty holder takes changes with a missing production document if the holder is a showrunner.
Otherwise, the showrunner in `console.conf` under `owner.default` takes those changes.
This owner rule applies to routed changes when the list has no staff showrunner or its production document is gone.
An unknown producer id, a producer with no current session or a broken parent chain keeps the change unrouted.
If the list has no document, the unrouted change takes only the root showrunner's document.
If no document is available for the change or the root showrunner, the page shows the unavailable message.
`unrouted_alert_retry_seconds` controls repeated alerts.

The routing scripts read `config/change_review.conf` when they need a folder.
`lists_directory` selects the default change review folder.
`review_links_directory` selects the default delivery folder.
`CHANGE_REVIEW_DIR` overrides the reader folder for tests.
Each publication uses one delivery root for the HTML and its manifest.
Each router resolves the configured alert folder once, when an unsaved unrouted row needs it.
The status line watches `change_review.conf` and `review_links.conf` so folder and root showrunner changes invalidate its counts.
The alert guard uses only the configured folder.
`REVIEW_LINKS_ROOT` overrides the delivery folder.
The page, the footer and `/next` use these same folder readers.

`placement_disk.file` and `jack_panel.file` in `config/console.conf` name the POC files.
A `~` at the start of the path expands to the home folder.
`studio_avatar_root` in `config/review_links.conf` names the Studio picture folder; see [The Studio page](#the-studio-page).
It must be an absolute path or start with `~`.


Legacy Changes and Questions forms and the Mockups page share one motion helper.
The page reads `card_fade_out_ms` and `card_fade_in_ms` when it renders.
A different Changes or Questions card uses both durations, with a 4 px upward move during the fade in.
A new switch completes the active switch first.
The first load and an update that keeps the same card do not fade.
A new card above the viewport scrolls into view smoothly.
Image links scroll smoothly to their image, then reveal it with a fade in and a 4 px upward move.
Other image cards stay visible.
An image fades out before removal. The cards below close the gap over the fade in duration.
Reduced motion disables fades and uses instant scrolling.

Question items and change rows show a Lucide copy button inside the top right of each code block.
Both Changes views recognize fenced code blocks and lines that contain only one backtick span.
This applies to How to check, Proof, Question, Feedback, and Answer.
The shared renderer emits each code block with its button.
Plain text uses `<p>` blocks without a box or a copy button.
The paragraph style preserves line breaks, including a two-line check without code.
The renderer removes blank lines at each text part's edges.
Code blocks and paragraphs use the same 16px margin.
Inline code keeps its current style.
The button copies the code text without the button or its label.
The button shows a check for two seconds after success. Its label stays the same.
A second click starts the two seconds again.
A failed copy keeps the copy icon and shows “Copy failed” for two seconds.
The shared script uses the clipboard API when available.
Plain HTTP pages use a temporary textarea and `execCommand('copy')` when the clipboard API is absent.
The fallback restores focus and the previous selection.
One document listener also handles code blocks from page updates.

### Builds queue moves

The Builds page requests a token, `highlight_seconds`, `undo_seconds`, `reply_seconds` and `repeat_seconds` with `GET /console/builds/queue-move`.
The page requests these values when it opens and when the operator lifts a row.
A drop uses the latest reply and sends the move immediately.
For a positive Undo time, `heldFetch.showSaved` adds the move to the shared stack of fading messages.
The **Undo** button calls the move handler with the original move ID.
Other callers can supply a hold ID for the shared button to send to `/send-hold/<hold>/undo`.
When the message expires, the move stays in effect.
The token request, Move requests and Undo requests use the shared `builds_operator(peer)` check.
The check uses the TCP peer and rejects tagged nodes.
The `operator_login` setting in `config/review_links.conf` names the operator.
Its value is a Tailscale login name, or `local-node-owner` for the owner of the untagged local Tailscale node.
The setting starts at `local-node-owner`.
An empty value refuses each of these requests with HTTP 403.
The console also checks the Tailscale address and Host.
The JSON POST requires the same Origin and a console token.
The console limits the request size and time with `build_queue.conf`.

A drop and an Undo each send a request ID, a wait ID, and an order revision.
A drop also sends a head destination or a neighbor and side.
An Undo sends the original move ID in addition to the common fields.
The admission service restores the anchor it saved for that move.
The console and the admission socket reject fields outside the request type.
The admission service commits the move on its loop and replays the reply for a repeated request ID.
Only the open page holds a move that waits for an answer. The page and the server do not store it.
After a 5xx reply, no reply or an incomplete reply, the page sends the same request again after `frame_retry_seconds`.
The page stops a request that has no reply after `page_request_timeout_seconds`.
Both settings are in `config/review_links.conf`.
While a move waits, `queue-status` shows "The queue could not confirm the move."
The answer removes that line, and a refusal shows its reason. A page does not reload for a new version before each move has its answer.
A closed or loaded page sends no old move, and a server restart repeats none.
The server refuses a stored move of an older version with HTTP 409.
The console returns HTTP 409 with the current order when it detects a conflict.

## Old investigation forms after release

The record key and the submission key select the same item in the approved map.
An old form in Undo keeps its request ID. The server checks the original attempt before it sends item feedback.
The item stores the words as `moved-form` feedback.
A pending notice gives `Partly`. A sent notice gives `Done`.
The first message uses the submission request ID. A late picture uses `screenshot/<request>`.
If a stored investigation has no item, the server files a task with the words.

## Receipts for held saves

The server stores each save before it runs the handler.
If a temporary fault interrupts a stored save, these routes return HTTP 202 with `X-Send-Hold: held`.

- The List, Studio List actions and Go
- Mockups and both New item paths
- Kill on Builds
- Settings at `/console/tune`

The server supplies an ID when the browser omits it.
The page follows the hold until it gets the result.
The server checks the receipt before each retry and completes only the missing steps.
Review cards keep their direct replies.
A request that starts or discards a page picture is not a save, so the page gets its error at once.
A queue refusal returns HTTP 400. A stale move returns HTTP 409.
Kill checks the original handle against the current run before it stops the process.

The server scans for interrupted New item messages at startup.
After that, the retry timer gets a marker only when its claim fails.
It keeps the marker until the claim saves, and then the claim path until delivery ends.
A retry uses the saved claim if the marker has gone.
The server reports each error for a file once and continues to retry the file.

All senders share the receipt watch for a server root.
Each pass also reads the watch files that another process wrote.
A tracked Review stores its held recipients and time in `review_dispatch`.
Each other held Review or change message has a separate file for its attempt.
A recipient that is paused at the send, or whose group ended, has a watch too.
The watch checks staff receipts without sending the message again.
A hold leaves the page result and the immediate alerts for failed recipients unchanged.
If the write of a watch file fails for a Studio message, its held recipient gets no immediate alert.
The server reports the failed write and keeps the message for a retry.
A notice that a List item holds, a Go included, has no receipt watch. The sender and the List timer give its alert.

After `save.receipt_alert_minutes` (60 minutes), the server alerts the item producer once.
For a held Review or change message, it first reads the sender record of the same key, one time for each pass.
If a session already got the alert of the sender for a recipient, the server leaves that recipient out.
An alert of the sender that waits in a queue, a group or a pause does not count.
If no recipient remains, the watch gets the mark of a completed alert and sends nothing.
A pause or an unreadable record proves no alert, so the server sends its own.
Linked change feedback uses the producer of the linked List item.
If the producer has no route, the server uses the holder of `unrouted_alert_recipient`.
The server never sends this alert to nate.
Before the first try, the server saves the alert key and recipient.
It uses both for each retry until the sender confirms the alert or the staff receipt arrives.
If the send fails finally, the next route is the holder of `unrouted_alert_recipient`.
If that holder is the failed recipient or is absent, the time limit starts again.

Each open save uses the same time limit, which starts when the server stores the save.
Saves that must keep their order give one alert, for the oldest open save.
A save that waited behind another starts its time limit when it becomes the oldest.
The limit is `save.failed_alert_minutes` (5 minutes) when the server fails to apply the save.
It starts at the first failed try. A reply that only waits for a delivery ends it.
That alert names the item with its title, the button and the count of the later saves that wait behind the save.
Each save gives one alert, so the later limit gives no second alert.
The alert goes to the producer of the item.
A save without an item goes to the holder of `unrouted_alert_recipient`.
Kill and settings are such saves.
An applied save with a missing picture also uses `save.receipt_alert_minutes`. The limit starts when the server applies the save.
That alert names the item and gives the count of the pictures that arrived.
It goes to the producer of the item, the recorded recipient of a Kill or the owner of a Mockups image.
With no known owner, it goes to the holder of `unrouted_alert_recipient`.
A damaged press file also uses `save.receipt_alert_minutes`. The limit starts at the last write of the file.
The server finds the item, the action and the last state of the request in `.review-link-save-log.jsonl`.
That alert gives these three values, the time of the file and its full path.
It asks the producer to apply the press for nate if the item does not have it. The browser can send the press again.
It goes to the producer of the item. With no known item, it goes to the holder of `unrouted_alert_recipient`.
Only the natedev server gives this alert.
A file with incomplete fields is also damaged. A temporary read fault is not.
`.review-link-holds-damaged.json` beside the hold folder keeps the state of these alerts, so a restart and the sweep do not remove it.
The server removes the state of a file that is gone or readable. It never writes to the damaged file for an alert.
A first message of a New item whose claim fails also uses this limit.
After the first message of a New item fails, that message gives the alert and its save gives none.
Before that failure, the save gives its own alert.
An open save gets no added write before its alert, except the time of its first failed try.
A restart keeps that time. The end of a List stop starts each limit again.
The hold keeps the alert key across a restart. The server continues to retry the save.

`scripts/review_links/save_receipts.check(path, headers, body, request_id)` reads the stored request and the published records.
Pass the decoded body bytes and the Undo ID.
The browser can use a different ID for the action.
The check returns `Done` with the HTTP status and JSON fields, `NotDone` without proof, or `Partly` with the missing step.
The check sends no message.

| Page and action | Record and key | Later step |
| --- | --- | --- |
| Review and Studio, `answer` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. A List conversation stores `review/<attempt>`. | Check the question delivery or the feedback for the answer intent. |
| Review and Studio, `question` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. A List conversation stores `review/<attempt>`. | Check the question delivery or the feedback for the answer intent. |
| Review and Studio, `feedback` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `approve` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `decline` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `validate` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `works` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `not works` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `read` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. The Response log records the feedback after the reservation. | Check the native delivery result if the attempt lacks confirmation. |
| Review and Studio, `later` | `ReviewSaveAttempts` uses the attempt header or `failure_attempt`. Studio stores `park` feedback under the form request when the user adds words. | Check the owner message even after the attempt succeeds. |
| Review and Studio, `done` | `ActionStore` stores the status under the card key. | None |
| Both New item paths, `question` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `proposal` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `investigation` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `bug` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `task` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `enhancement` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| Both New item paths, `feature` | The draft index or request folder holds the receipt. The native record identifies the submission. | Check the filing receipt, `first-message.json`, the owner message and the assignee copy. |
| New item, `scheduled` | The draft receipt identifies the List item. The item stores the draft ID. | Read confirmations from the local receipt. Check the assignee feedback under the draft ID. |
| List and Studio, `tell` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `remove` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `park` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `unpark` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `read` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `unpause` | The log stores `PageFeedback.request` or `PageRequest.request`. Unpark can store `UnparkNoChangeReceipt`. | Check owner feedback and any separate words. |
| List and Studio, `question` | The log stores `QuestionRequestReceipt`. The conversation can also store the request. | Check the delivery of the open question. |
| List and Studio, `works` | The item log stores the action and `PageRequest.request`. | Check the words. |
| List and Studio, `not works` | The item stores `PageFeedback` under the request ID. | Check the repair message. |
| List and Studio, `schedule` | A `park` request stores the operation in its JSON words. | Check any separate words. |
| List and Studio, `unschedule` | A `park` request stores the operation in its JSON words. | Check any separate words. |
| List and Studio, `start-now` | A `park` request stores the operation in its JSON words. | Check any separate words. |
| List and Studio, `top` | The producer stores the top item. Priority feedback identifies a request with words. | Check the priority save and delivery of the words. |
| List and Studio, `retry-words` | The feedback uses the request with the suffix `-words` or the original notice with `carries_action_words`. | Check delivery and return the priority request and outcome for priority words. |
| List and Studio, `clear-top` | The producer stores the top item and revision. | None |
| List and Studio, `edit-title` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `edit-description` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `link-item` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `unlink-item` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `undo-unlink-item` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `link-order` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `start-delay` | The item log stores the action and `PageRequest.request`. | None |
| List and Studio, `sequence-add` | The added item stores the request for After. The anchor in the selected step stores it for Related. | None |
| List and Studio, `sequence-unlink` | Each item whose links change stores the request in its log. | None |
| List and Studio, `work-item-bug` | The item stores its new type. | None |
| List and Studio, `work-item-enhancement` | The item stores its new type. | None |
| List and Studio, `work-item-investigation` | The item stores its new type and the matching tag. | None |
| List and Studio, `work-item-proposal` | The item stores its new type and the matching tag. | None |
| List and Studio, `work-item-efficiency` | The item stores the Proposal type and the efficiency tag. | None |
| List and Studio, `work-item-task` | The item stores the Task type and an `action-words` notice under the request ID. | Check the assignee message. |
| List and Studio, `add-tag` | The item stores the tag. | None |
| List and Studio, `remove-tag` | The log source stores a hash of the request and tag. | None |
| List and Studio, `delete-picture` | The picture folder stores the removal marker under the picture ID. | None |
| Mockups, `delete` | The picture folder stores the removal marker under the picture ID. | None |
| Studio, `queue-move` | The List transaction writes the order before the action and request ID in the item log. | None |
| Studio, `queue-top` | The List transaction writes the order before the action and request ID in the item log. | None |
| Studio, `queue-bottom` | The List transaction writes the order before the action and request ID in the item log. | None |
| Studio, `queue-start` | The item changes to Working before the log stores `PageFeedback.request` for an assigned owner. | Complete the feedback and owner message without a second start. |
| Studio, `Delivered seen` | The console stores the displayed keys in the Delivered scope. | None |
| Go, `Go` | The ask stores the Go ID. The ledger stores the ask ID, item key and words. | Check each recipient, unconfirmed words and any next step feedback. |
| Go, `status` | The ask stores the Go ID. The ledger stores the ask ID, item key and words. | Check each recipient, unconfirmed words and any next step feedback. |
| Go, `retry` | The ask stores the Go ID. The ledger stores the ask ID, item key and words. | Check each recipient, unconfirmed words and any next step feedback. |
| Go, `No` | The ask stores `GoClosedNo`. | Check the team receipt for the delivery key with the suffix `-no`. |
| Builds, Kill | The stop file for the run reference holds the result with the offered kill number plus one. | `KillActions.resume` completes the stop and its notice. |
| Change browser, verdict | The change row holds the verdict and words. | Delivery recovery sends any pending message. |
| Change browser, validation, question or feedback | The delivery record for the change row holds the request and words. | Delivery recovery completes the message. |
| Change browser, answer, follow-up or Skip | The question delivery record holds the saved action and message. | Delivery recovery completes the message. |
| Builds, `QueueMoveRequest` | The admission ledger in `state.json` stores the reply under `queue-move:<request_id>`. | None |
| Builds, `QueueUndoRequest` | The admission ledger in `state.json` stores the reply under `queue-move:<request_id>`. | None |
| Mockups, `approved` | The answer store uses the draft key and round or the retry key. | Check for missing recipients and confirmations. |
| Mockups, `feedback` | The answer store uses the draft key and round or the retry key. | Check for missing recipients and confirmations. |
| Mockups, `retry` | The answer store uses the draft key and round or the retry key. | Check for missing recipients and confirmations. |
| Mockups, `check` | The answer store uses the draft key and round or the retry key. | Check for missing recipients and confirmations. |
| Mockups, `question` | A linked List question uses the picture key and a hash of `question_request`. Otherwise, match the words of an unanswered question. | Check the question delivery. |
| For you, `Clear` | An action stores its status. A rebuild stores the occurrence receipt. A refusal stores the closed episode. | None |
| Review, save failure | The attempt stores the result. | Read the attempt before reporting a failure. |
| Review, delivery retry | The attempt stores the delivery ID. | Check the original delivery before another send. |
| Settings, theme | The theme file stores the choice. | None |
| Settings, closed items | The Studio switch file stores the choice. | None |
| Settings, Undo time | The time file stores seconds and the previous choice. | Sync the folder and return the remaining Undo time. |
| Settings, time zone | The zone configuration stores the city. | Check the Undo receipt and sync the folder. |
| Alerts, switch | The alert configuration or its own setting stores the switch. | None |
| Alerts, receiver | The staff record names the holder of the duty. | None |
| Accounts, color | The statusline configuration stores the color by key. | None |
| Accounts, credit use | The account configuration lists the accounts that can use credits. | None |
| Accounts, max context | The model registry stores the window for the role. | Return any publication warning for that window. |
| Accounts, clear quota | The quota file stores the account, level and reset time. | None |
| Accounts, set a group's next move | None. A second run writes the same first entry. | Run the action again. |
| Accounts, clear a group's next move | None. A second run removes a later entry. | Answer 409 with the reason. Do not run the action again. |
| Accounts, move a group now | None. A second run starts another move. | Answer 409 with the reason. Do not run the action again. |
| Accounts, stop a group's move | None. A second run can stop a later move. | Answer 409 with the reason. Do not run the action again. |
| Accounts, move back | None. A second run starts another move. | Answer 409 with the reason. Do not run the action again. |
| Accounts, retry a failed move | None. A second run starts another move. | Answer 409 with the reason. Do not run the action again. |
| Accounts, clear ended moves | None. A second run clears the moves that are still in the history. | Run the action again. |
| Org chart, Pause | The staff records show the pause state of each member. | Check the workers and finish any missing stops. |
| Org chart, Resume | The staff records show which members can run. | Finish an incomplete resume. |
| Tune, `Settings` | The live setting stores the value. | None |
| Tune, `Builds` | The live setting stores the value. | None |

Before any later request runs, the present value or the last receipt proves a move, top priority, tag, setting or work item conversion.
A later change can remove that evidence.
The first Start write has the same limit until the feedback write.
The check cannot reconstruct an expired receipt or the original page detail.
A recovered List reply can set `detail_unavailable` so the page can read the item again.

## Console outage page and alert

### Health check

The browser and the watch use `GET /console/health` without a token.
The server replaces `.review-link-holds/health` and syncs the file and its folder.
It returns HTTP 200 with `{"ok": true}` on success.
If the write or sync fails, it returns HTTP 503 with `{"code": "console_down"}`.
The check runs independently of page builds, saves and List stops.

### Outage page

A tab that already has the console can show the outage page without the server.
A new tab shows the browser error page if it cannot reach the server.
A slow page request starts a health check.
A pending save or a List stop alone does not show the outage page.

The browser counts consecutive health failures from the first refused connection, broken connection or `console_down` reply.
For a connected request without an answer, the browser waits `console_down.no_answer_seconds` (60 seconds) before it starts the count.
It keeps that request open and starts another check.
After `console_down.after_seconds` (10 seconds) of failures, the outage page covers the console.
Any HTTP 200 health reply clears the count, even if it arrives late.
A slow server or a short restart can thus finish without an outage page.

The page shows the outage time. `data-cause` on the dialog selects the rest of the text. The last health result or a network event of the browser sets it.

| `data-cause` | Fact | Text |
| --- | --- | --- |
| `console_down` | The health check answers HTTP 503 with `console_down`. | The console is down, and builds repairs it. |
| `no_network` | No answer arrives, and `navigator.onLine` is false. | This device cannot reach the console, because it has no network. The Repair and Ask rows are hidden. |
| `no_answer` | No answer arrives, and the device has a network. | This device cannot reach the console. If the console is down, builds repairs it. |

The text changes while the page is open when the network state or the health result changes.
A change to or from `console_down` on an open page starts the outage time again at that moment. A change between `no_network` and `no_answer` keeps it.
A 5xx health reply without the code `console_down` clears the count before the outage page opens. It changes nothing on an open outage page.
For `console_down` and `no_answer`, the page adds `console_down.ask_minutes` (15 minutes) to the outage time to show when to ask builds in Herdr.
The page shows the button, item and time of the last press without a final reply, and whether it includes words.
The last press comes from the browser store. A press that the browser cannot store comes from the open page, and a reload loses it.
The browser checks health every `frame_retry_seconds` (2 seconds) during the outage.
After HTTP 200, it sends the stored entries and restores the page with its boxes and scroll position.

### Outage alert

Every 15 seconds, the notifier starts `console_watch.py` on the console machine if the previous watch has stopped.
The watch allows two seconds to connect.
It requests `/console/health` and waits up to `console_down.no_answer_seconds` (60 seconds) for an answer.
If the read times out, the watch sends the alert immediately. The outage starts when the read starts.
HTTP 200 clears the outage without a message, even after a slow answer.
HTTP 404 also clears it because an older server has no health check.
HTTP 503 with `code=console_down` means that the disk refuses writes.
The watch treats other failures as no answer.

The watch saves the first failure time and delivery state in `$XDG_RUNTIME_DIR/alerts/console-down`.
The user runtime folder uses memory so a full disk does not block the watch.
The default runtime folder is `/run/user/<uid>`.
For refused or broken connections and disk errors, the watch waits `console_down.alert_after_seconds` (30 seconds) from the first failure.
Alert 81 sends one urgent message to the holder of the duty in `console_down.alert_recipient` (`build-queue-alerts`, held by builds).
The message gives the first failure time in the user zone, the cause and the state of the console service.
The watch retries on each tick until the sender delivers or keeps the message.
Each outage has one message key, so the sender accepts its alert one time.
The Alerts page switch controls this alert.
If the watch cannot save the first failure time, it prints the error and sends the alert immediately, one time each UTC day.
If it cannot save the receipt, it prints the error. The message key prevents a second copy.

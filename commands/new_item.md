---
description: File a New item for a producer, showrunner or unit, and name its producer. /new_item with no arguments shows the usage.
argument-hint: "<type> <assignee> <description> [extra, such as a time]"
---

# New item

**Arguments**: $ARGUMENTS

The CLI is `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/review_links/new_item.py"`. Run it with the sandbox off.

If you filed an item in error and it is still New, run `~/.claude/scripts/lib/py ~/.claude/scripts/production/investigation.py remove --owner <recipient staff ID> --id I<n>`.

The model can refuse a draft once and show feedback. Repeat the command with the same or revised words.
Keep the same type, assignee, and session for the edit.
The fixed text rules apply on each call. The command keeps the requester's words. It uses the first line as the title for the model and includes that line once.
A Bug, Enhancement or Feature skips the text check and the title limit. The requester's words are its description.
Use `enhancement` to change an existing thing. Use `feature` for a new thing.
The command still checks the type, assignee, and required words.

If Send loses its reply, reopen New item in the same tab. Select Retry to recover the submitted item.

## Title

A Bug, Enhancement or Feature has no title line. Its List title uses the first line of the requester's words. It ends at a full word within 120 characters.
For a Bug or Enhancement, the producer then writes a short summary title that starts with "Fix:".
For the other types, the producer then writes a short summary title in plain words.
For the other types, a title states the work to do. Put results and details in the status.
Use the first line for the title. The default limit is 200 characters.
For a Scheduled item, use the instruction as the title.

## Steps

1. With no arguments, run the CLI with no arguments. It shows the usage and exits 5. Show its output as is and stop.
2. Split the arguments into the type, the assignee, the description and the extra. Keep the requester's words as written.
   A Bug, Enhancement or Feature that nate asks for needs a mockup first. Keep the words "no mockup" if nate uses them.
   For `scheduled`, put the instruction, `Start`, and optional `Repeat` in the description.
   For other types, put the final time or order in the extra.
3. Run the CLI with each part as a separate quoted argument.
   `<CLI> <type> <assignee> "<description>" ["<extra>"]`
   Add `--for-nate` when you relay nate's request. File your own request with your current session.
   For `scheduled`, first run with `--preview`. On success, show the start and repeat. Then run without `--preview` to save.
   On failure, show the error and stop.
   Use nate's zone unless the start includes an IANA zone or a UTC offset.
   For a time that occurs twice, give the offset and the zone. Use a form like 01:30-08:00[America/Los_Angeles].
   Use the current year if the start omits the year.
   `/new_item scheduled natedev Check the account predictions. Start Mon Nov 30 09:00. Repeat every 2 weeks on Monday and Thursday.`
4. On exit 0 for `scheduled`, show the filing receipt and any notice warning. Then stop.
   For other types, send nate the filing receipt. With an extra, add one line that says how you read it. Then do step 8.
   The receipt shows the List number or the title.
   “No List row was filed” means Review saved the item without a List row.
   A second run files a second item. Do not run the CLI again.
5. Exit 3: the output asks which producer. Nothing is filed. Send nate the output as is and wait for his answer. Save it with his exact words:
   `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/producer_map.py" set <assignee> <producer> --user-words "<nate's answer>"`
   Add `--unit-only` when nate says "<producer> for <unit> only". Send nate the "Saved:" line, then do step 3 again. On a nonzero exit, show nate the error line and stop.
6. Exit 4: the output asks about the name. Nothing is filed. Send nate the output as is. On "yes", do step 3 again with the name that the output guessed. Else use the name he gives.
7. On a model refusal, show nate the feedback. If he gives revised words, run the CLI with those words.
   On another exit 1 or 2, show nate the error and stop.
8. If the result line says "this session", do the work now.
   Otherwise, return to the open point in plain words only if nate is present.
   While nate waits, let the List carry the result.

The owner receives the private reply command through Review delivery. Keep it in the owner session.

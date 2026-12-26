---
description: File a New item for a producer, showrunner or unit, and name its producer. /new_item with no arguments shows the usage.
argument-hint: "<type> <assignee> <description> [extra, such as a time]"
---

# New item

**Arguments**: $ARGUMENTS

The CLI is `"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/review_links/new_item.py"`. Run it with the sandbox off.

If you filed an item in error and it is still New, run `~/.claude/scripts/lib/py ~/.claude/scripts/production/investigation.py remove --owner <recipient staff ID> --id I<n>`.

The command keeps nate's words as the description. It skips the title limit and the text check for his words.
This applies to `--for-nate`, a call without a session, and words that the session identifies as nate's.
A Bug, Enhancement or Feature skips both checks for every caller.
For other types, the command checks the session's own words. The default title limit is 200 characters.
The model can refuse one draft per item. The same refusal includes any title or fixed text findings.
Keep the same type, assignee and session for the edit.
The command still checks the type, assignee, and required words.

If Send loses its reply, reopen New item in the same tab. Select Retry to recover the submitted item.

## Type

- Bug: functionality is broken or degraded past the defined limits.
- Enhancement: an improvement of existing functionality.
- Proposal: work that is not minor, such as a really new feature. This includes such work that you find while you do a long plan.
- Investigation: a study. Find out and report.
- Question: nate or an agent asks it. It needs an answer.
- Task: work with no mockup. It starts when it is ready and ends with a proof.
- Feature: an old type that nate can ask for. For a really new feature, an agent files a Proposal.

## Title

The List makes a title from the first line with words.
The title limit is 100 characters for a Question and 120 for other types.
If the line exceeds the limit, the List ends the title at a full word and adds an ellipsis.
If no word fits, the List cuts the first word. The limit includes the ellipsis.
For a Scheduled item, the List uses the instruction and keeps the full instruction in the run.
If nate chose a showrunner or a unit as the assignee, that assignee writes a short summary title. If not, the producer writes it. A Bug or Enhancement title starts with "Fix:".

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
7. If the model refuses your own words, revise them and repeat the command.
   On another exit 1 or 2, show nate the error and stop.
8. If the result line says "this session", do the work now. Found work is an exception: nate starts it.
   Otherwise, return to the open point in plain words only if nate is present.
   While nate waits, let the List carry the result.

Review delivery sends the answer command to the owner of the record, or to the first agent of the route if the owner is not on it. Each agent of the route can run it.

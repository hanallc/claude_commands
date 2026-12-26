---
description: Design a document.
argument-hint: '<document> [focus]'
---

Start a designer job for one document. It uses the saved profile of the designer role.
The designer can write the document. The document can be a new file.
Read `~/.claude/docs/direct/ad_hoc_design_roles.md` for the options, the access rules and the way to recover a result.

1. Take the document path from `$ARGUMENTS`. The other text is the focus. If there is no path, ask for one and stop.
2. Run this command from the checkout with `dangerouslyDisableSandbox: true`. Omit `--focus` when there is no focus.

   ```sh
   ~/.claude/scripts/direct/assign.sh --role designer --document "<document>" --focus "<focus>"
   ```

3. Tell the caller that the job started, then end the turn. Do not poll. A notice arrives when the job ends.
4. Run the command that the notice gives. Show the reply and the path of the document.

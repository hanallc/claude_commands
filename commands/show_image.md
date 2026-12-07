---
description: Show an image to the user on the console Mockups page.
argument-hint: "<image path> <title> | <before path> <after path> <title> | <image path> <name>... <title>"
---

# Show image

Use this when the user must look at an image: before and after shots of a page change, a screen defect, or a chart.
Register the image on the console Mockups page and give the user the image's own link.
A file path alone is not something the user can view.

An image for the user's review is one dark mode shot at desktop width.
Send a light mode or phone width shot only when the user asks for it.
Check the light mode and phone width yourself when the change needs them.

## Steps

1. Write a short, single-line title that says what the image shows.
   Add one `--look-for` for each point the user needs to check.
   File the before and after shots of a change as one pair.
   File the shots of a workflow as one sequence, in order.
2. Set `staff_id` to the `id` in your staff row.
   `~/.claude/scripts/lib/py ~/.claude/scripts/production/staff.py get <your worktree path>` prints the row.
3. Register the image, pair or sequence.
   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py register \
     --before before.png --after after.png --title "Review filter layout" \
     --look-for "The owner filter is below State." --owner "$staff_id" --change sdlc/C12
   ```
   - Use `--image PATH` for a single image.
   - Add `--two-halves` when one file contains two halves other than a before and after pair.
   - For a sequence, give `--image PATH --name "NAME"` for each image, in order. The user moves between them with the arrow keys.
   - The command checks the title and look-for points before it copies the image.
   - On a narrow window, a pair shows the before image above the after image.
   - Use `--list-item L<n>` to link the picture to a List item.
   - The command searches the current and old List folders.
   - A linked answer updates the item and goes to its producer and the picture owner.
   - An answer from an open card can still reach the recipients after the owner deletes the picture.
   - Use `--change` for a change review row. Use `--phase` for phase work.
   - The command accepts `.png`, `.jpg`, `.jpeg`, `.gif` and `.webp` files.
   - It copies the images, so you can delete the source files after it prints `registered`.
4. Give the user the `Image link:` that the command prints for each image, pair or sequence. Write it as the full URL in plain text, never as a Markdown link or a wikilink.
   It opens the Mockups page at that image.
   In a notice to a showrunner, give the same links and the image ids.

The page shows the oldest image first, and a new image goes to the end.
The user answers on an image, pair or sequence with **Approved** or **Send Feedback**, and both can carry feedback.
**Send Feedback** means the image is not approved; the first line of its message ends with `your image is not approved. The feedback follows.`
The answer arrives as a message that starts `From the user (via the Mockups page):`.
For a linked item, the server saves the answer in the List log and sends it to the producer too.
Act on it as on the user's words.
**Send Feedback** asks for a new picture unless the feedback asks you to skip it.
If other words imply a change, change the mockup and send the new picture with your answer.
Send text alone only when nothing changes.
Send the new picture the same way as the first one; for a List item, it goes to the item's producer first.
Put the link of the new picture in the answer text.
Answer **Ask question** with `~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py answer --id <image> --question Q<n> --text "<answer>"`; keep the image for the user.
The same rule applies: a question that implies a change gets the new picture with the answer.
An answer that makes a new List item adds `--new-item L<n>`; an answer that says new item without it is refused.
To remove your own image, run `~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py delete --id <id>`.
The command creates the empty `removed_from_mockups` file in the picture folder.
The command keeps the picture files. Links in items still open the picture.

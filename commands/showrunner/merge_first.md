---
description: Merge first for one checkpoint.
argument-hint: "<label>"
---

# Merge first

Use this order only when nate gives one checkpoint priority.
The merge unit respects holds and tests the checkpoint before the push.

1. Check the label and commit with `land_queue.py list`.
2. Copy nate's exact words, tab and time into the command.
3. Run the command once from your session.

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/land_queue.py merge-first "<label>" --words "<exact words>" --tab "<tab>" --at "<time>"
   ```

4. Check the words, tab, time and session on the row or open claim with `land_queue.py list`.
5. Report the change, order, tip and test result to nate.
6. Include the failed step, log and next action if the tests fail or cannot start.

The order stays with the change when its unit replaces the commit with `add --replace`.
A bypass goes before a Merge first change. The Merge first change then continues with its order.
The order ends when the change itself fails. The unit, its showrunner and the producer get a notice.
A new order then needs new words from nate.

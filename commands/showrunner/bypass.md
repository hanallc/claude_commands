---
description: Bypass for one checkpoint.
argument-hint: "<label>"
---

# Bypass

Use this order only when nate says the work stoppage cannot wait for tests.
Holds do not stop a bypass. The merge unit starts the full tests after the push.
A take-back needs its own bypass order from nate.

1. Check the label and commit with `land_queue.py list`.
2. Copy nate's exact words, tab and time into the command.
3. Run the command once from your session.

   ```sh
   ~/.claude/scripts/lib/py ~/.claude/scripts/production/land_queue.py bypass "<label>" --words "<exact words>" --tab "<tab>" --at "<time>"
   ```

4. Check the words, tab, time and session on the row or open claim with `land_queue.py list`.
5. Report the change, order, tip and test result to nate.
6. Include the failed step, log and next action if the tests fail or cannot start.

The order is for one exact commit. A replaced commit needs new words from nate.
A bypass stops a running Merge first change that does not push yet. That change keeps its order.
A machine fault keeps the order. The order ends when the change itself fails, and the owners get a notice.

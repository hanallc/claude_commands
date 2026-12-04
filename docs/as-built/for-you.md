# For you actions

The action store holds steps that only the user can perform now.
Questions and changes remain ordinary Review items.
The console navigation shows **For you** when the open count is positive.

`UserAction` is the typed record in `scripts/for_you/action.py`.
Each action uses `~/.local/state/for-you/actions/<uuid>.json` on the console host.
`FOR_YOU_ACTIONS_DIR` selects a fixture folder.
One lock covers deduplication and each atomic file replacement.
Done and withdrawn records remain on disk.

File an action with the following command:

```sh
scripts/lib/py -m scripts.for_you.action add \
  --title "Restore GitHub access" --command github-warmup \
  --machine natedev --cwd /home/natepiano --requested-by sdlc \
  --reason "The login requires your browser." --waits "The release check" \
  --concerns admin-console --dedupe-key github-access
```

The filer prints the action key and its Review URL.
The URL selects `type=for-you`, `show=open`, and `item=<key>`.
The filer never executes the stored command.
A repeated requester and dedupe key reuse the open action key.
A changed request from the same stored requester updates the action.

Read all retained records with `scripts/lib/py -m scripts.for_you.action list --json`.
Withdraw an action with the following command:

```sh
scripts/lib/py -m scripts.for_you.action withdraw \
  --id action/<uuid> --requested-by sdlc --reason "The request is obsolete."
```

Withdrawal checks the supplied requester against the stored requester.
This local command uses the same trust boundary as other local filers.
`ActionStore.mark_done(key, evidence=...)` records manual completion.
The later signed page route must authorize the user before it calls this method.
The CLI provides no completion command.

`scripts/review_links/for_you.py` returns a `ForYouSnapshot` with typed `ForYouRow` values.
It groups rebuild needs into one row per machine.
Each rebuild card lists its open requests under Why.
Each request shows its reason, requester and time.
An old time without a UTC offset uses UTC.
An old request with no reason shows `No reason given`.
The card uses the oldest open request for its age.
When only the comparison calls for a rebuild, the card has no request age.
The card reports an unknown running revision when neither embedded metadata nor an active switch confirms it.
The requests stay open until the background refresh or the clear command confirms completion.
Completed requests appear on Rebuild details in order of completion, newest first.
Staff names replace known staff IDs for display.
`rebuild.cwd.natedev` and `rebuild.cwd.mac` supply each target machine's rebuild working directory.
The reader preserves `~/` for expansion on the target machine.
`rebuild.repo` remains the evaluation repository.
The reader creates no second rebuild store.

A stale comparison or failed machine probe cannot prove completion.
The cache records each machine's probe outcome, last running path, and last evaluated path.
A cache without the per-machine fields adds no rebuilds and becomes due for refresh.
Each evaluated path includes its revision.
An older revision's path gives an unknown comparison and preserves any saved rebuild need.
The card says `The running revision is unknown.` when it cannot identify the running revision.
`UnavailableSource` identifies each failed source.
`KnownOpenCount` counts each open machine row and each open agent action once.
`UnavailableOpenCount` has no count.
If the action store read fails and there is no saved action count, the server returns `available: false` and omits the count.


The shell reads `/console/for-you.json` through the shared reader.
The desktop rail and phone navigation show the open count beside the For you icon.
The entry opens the For you page.
The For you page shows each open card.
Copy writes the command to the clipboard and leaves the action open.

The shell uses `page_refresh_seconds` for timed reads.
It pauses the timer while the tab is hidden.
It reads when the tab becomes visible or the window gains focus.
A same-origin page frame can send `for-you-completed` after completion.
The shell accepts that message from its page frames.
If a read is in progress, the shell reads again when it ends.
A refresh preserves focused commands and text selections.

Before the first count, the badge shows no number.
An unknown comparison leaves each readable request and usable comparison in the count.
A transport failure keeps the latest complete count and marks it stale.
A confirmed zero hides the For you entry.
An open For you page shows **Nothing needs you now.**

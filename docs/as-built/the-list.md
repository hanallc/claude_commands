# The List

The List tracks work that needs more than one action.
Each item has a number, owner, producer, and state.

Bug, Enhancement, Investigation, Change, and Validation use one report workflow.
The report type names the work in the List details.
The details keep the user's words and the source evidence.
The item shows when it entered its current state.

Studio reuses each producer's availability check for `list.producer_availability_seconds`.
A session change requires a new check.
Ask checks live availability before it saves a new question.
It uses the producer when available and the List keeper otherwise.
Ask a follow-up uses the same route and names its recipient on the button.
An open follow-up puts the item under Producer answering.

The producer starts work in Working.
After testing, the producer sets Repaired and records one line on how to check the result.
Needs me shows those instructions with **Works** and **Not fixed**.
**Works** sets Delivered and writes the fixed Done status.
How is the repair instruction. When is the time the item became Repaired. Proof is the time nate pressed Works.
**Not fixed** sets Working and sends the user's words to the owner and producer.

Review files a Change when the user sends feedback or returns the change to a team.
**Ask showrunner to check** files a Validation with the showrunner as owner.
The native record keeps the reply and the source log.
Standalone change review links file the same reports.
Review files a **Does not work** report before it saves the verdict.
Review files on the item that holds the review key.
A close of an Efficiency or Proposal report item records `declined` in its source record while the record is open.
A new owner of an open Efficiency or Proposal report item records it as approved.
The List saves the item first; a failed record write prints a warning and keeps the item as saved.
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
The saved Item can be Closed.
The item in the `Item` cell records the user's verdict words in its log.
An item with a report for another source keeps that report.
A report for the same row stays on its original item.
When a join moves a change row, it updates the review key used for its reports and verdicts.
It also updates the keys in each "Linked reviews" and "Unlinked reviews" log event.
Plain log notes keep their old text.
Each report keeps its original evidence key in storage.
If a join drops a duplicate row, it uses the holder of the retained row's original key.
If the retained row's original key has no holder, the joined row has no holder.
The retained row keeps its own `Item` cell.
The join skips unreadable List records with no known link to the joined rows.
If an unreadable item names any joined row in its review links, the join stops before it saves any changes.
The add request ID follows the row through a join.
The `unlink` command can remove the review key from the item in the `Item` cell.
The backfill reports proposed item links without writing files.
If the verdict save fails, the next attempt updates the report with the new verdict words.
A failed validation shows the validator's words under **Validation result** on the item with the Validation report.
The item with the report shows its reply regardless of the review link location.

`investigation.py file` files an Investigation on the List.
The command prints the native ID for the answer command.
An interrupted command with the same words resumes the filing until it prints the ID.

Run `the_list.py move-review-waits` from the Morty session to move open Waiting and Validating Review records.
The command retains the native record and adds `moved to List item <n>` to its log.
A repeat run uses the saved List number for an interrupted move.
The command checks the current state while it holds the source lock.
Native replies appear with the List report and stay out of Review counts and `/next`.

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

- `the_list.py ask <item> --kind go --target <staff id> --what <step> --why <reason> --team <staff id> --stops <line> [--command <line>]` opens a Go request.
  The List keeper, the item producer, or the named team that owns the item can open it.
  The CLI reads the List keeper from `page.list.owner`.
  The existing Go command form without the three new flags still works for producers.
- The existing Go button calls `give_go` to save the grant. Approval uses the existing Approved button.
- `undo_go` reopens the request with the current grant ID during the first 10 seconds.
  Undo clears the grant ID. A check of that ID then fails.
- `go_check.py <go id>` verifies the target and uses the grant once.
  For new Go grants, the server saves `running` in the List before it returns `go ok`.
  A request with team details starts after the 10-second Undo period.
  Older ledger entries keep their existing one-use check.
- `the_list.py go-result <item> <ask> --state done|refused --result <line>` saves a running request's result.
  The team or the target can save the result. The List records the time in `result_at`.
- `the_list.py go-close-in-tab <item> <ask>` records the Go that nate gave in the team tab.
  The team or the target can close an open request.
- `close_go_no` records a No on an open request.
- `the_list.py withdraw-ask <item> --ask <ask> --reason <line>` keeps the existing withdrawal path.

A picture answer closes a matching Go request with team details.
Approval saves `closed_in_tab`. Other answers save `closed_no`.
Older asks and approval asks keep the picture answer's reference.

The List calls `go_notice.changed` after each saved Go state change.
The key is `<item>/<ask>`, such as `L12/A1`.
The List holds the item lock during the call to keep notice order.
The hook has no delivery implementation yet.
Its contract calls for a notice on `open` and retirement on `given`, `closed_in_tab`, `closed_no`, and `withdrawn`.

# The List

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

## Commands and callers

- `the_list.py ask <item> --kind go --target <staff id> --what <step> --why <reason> --team <staff id> --stops <line> [--command <line>]` opens a Go request.
  The List keeper, the item producer, or the named team that owns the item can open it.
  The existing Go command form without the three new flags still works for producers.
- The existing Go button calls `give_go` to save the grant. Approval uses the existing Approved button.
- The Undo handler can call `undo_go` with the current grant ID during the first 10 seconds.
  Undo clears the grant ID. A check of that ID then fails.
- `go_check.py <go id>` verifies the target and uses the grant once.
  For new Go grants, the server saves `running` in the List before it returns `go ok`.
  A request with team details starts after the 10-second Undo period.
  Older ledger entries keep their existing one-use check.
- `the_list.py go-result <item> <ask> --state done|refused --result <line>` saves a running request's result.
  The team or the target can save the result. The List records the time in `result_at`.
- `the_list.py go-close-in-tab <item> <ask>` records the Go that nate gave in the team tab.
  The team or the target can close an open request.
- The No handler can call `close_go_no` to close an open request.
- `the_list.py withdraw-ask <item> --ask <ask> --reason <line>` keeps the existing withdrawal path.

The List calls `go_notice.changed` after each saved Go state change. The key is `<item>/<ask>`, such as `L12/A1`.
The List holds the item lock during the call to keep notice order.
The notice sends on `open` and retires on `given`, `closed_in_tab`, `closed_no`, and `withdrawn`.
The hook has no delivery implementation yet.

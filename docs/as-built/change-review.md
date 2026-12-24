# Change review at merge

The `source` route gives each new change a C number in the Markdown change list.
The `moved` route uses the L number of the item that the change serves.
If no item applies, the List creates a Task.
With the new model, a live change starts as Delivered with the check instructions.
Before the push, the Task starts in Working at Proving.
The ready scan sets it to Delivered when the merge reaches main and the Task still waits at Proving.
The report holds the change text.
The item keeps the merge, check steps, picture, production, producer and live time in `record_details`.
On the `moved` route, `show --row L7` opens the last change that the List saved on item L7.
The full key selects one report when an item has several changes.

`gate.py` and `merge_checkpoint.py` check each incoming non-merge commit.
The check applies to every subject.
A commit can omit its `Change-Review:` line if every changed file is Markdown or matches a test path.
Test paths include `test_*.py`, `*_test_support.py`, and `*.fixture`.
They also include files in `fixtures`, `test_fixtures`, and `testdata` directories.
A Rust file (`*.rs`) in a `tests` directory, at any depth, is also a test path.
The gate checks the format of every supplied line.
Use `Change-Review: none — <reason>` for a commit with no visible result.
The refusal names each commit and its error.

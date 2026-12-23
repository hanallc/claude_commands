# Change review at merge

`gate.py` and `merge_checkpoint.py` check each incoming non-merge commit.
The check applies to every subject.
A commit can omit its `Change-Review:` line if every changed file is Markdown or matches a test path.
Test paths include `test_*.py`, `*_test_support.py`, and `*.fixture`.
They also include files in `fixtures`, `test_fixtures`, and `testdata` directories.
A Rust file (`*.rs`) in a `tests` directory, at any depth, is also a test path.
The gate checks the format of every supplied line.
Use `Change-Review: none — <reason>` for a commit with no visible result.
The refusal names each commit and its error.

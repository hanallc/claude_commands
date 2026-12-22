# List 1111 — Require Nate's approval for new public names

`land_main.py` checks fast-forwards to `hanallc/hana` main under the main push lock.
It checks the range after the ancestry check and before checkout installation or push.
The push requires the main tip that the check used.

1. Find the paths that differ between the two tips with one `git diff-tree` call.
2. Read the manifests and candidate library files in two Git batches.
3. Compare the plain `pub` declarations in the changed library files at both tips.
4. Check each added name by crate, kind, name, and parent for a field or method.
5. Accept a removal and addition with the same key as a move.
6. Accept an added type ending in `Error` when it replaces a removed public type in that crate.

The check includes `pub use`, `pub mod`, and test-build declarations in library source.
It excludes restricted visibility, binary targets, test targets, examples, benches, and build scripts.
It reads source and skips macro output, enum variants, changed signatures, new trait impls, and trait methods.

Put each name in a Studio Approval ask's What.
Use backticks around `crate kind name`.
Use `crate kind Parent::name` for a field or method.
Nate's Studio Go saves a `GoGiven` on that List item.
Known limit: a session that holds the Studio page token can submit a Go as Nate.
A rebase or signature change keeps approval for the same key.
A `pub use` can use an approval for a declaration of the same name and a different kind in the same crate.
The check reads the List only for new names that still need approval.

The start file holds the five prior approvals.
Review of the start file is the guard for changes to the start approvals.
Remove the file and its code path after the approved names reach main.

The gate lists the crate, file, and declaration for each name that still needs approval.
The stop message directs the caller to ask the item's producer to open an Approval ask that names each item.
Measure a typical 50-commit check on a numbered Hana copy and a List read with an approved ask.
The target for a typical check is under 0.1 seconds.

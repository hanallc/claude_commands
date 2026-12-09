# Disks sizes

Disks reads the version 2 cargo-tonnage report from `tonnage_file` in
`config/disks.conf`. The default is `/run/cargo-tonnage/sizes.json`.
Review Links writes capacity and the cleanup floor to `disks.json`. It
refreshes the file when its age reaches `cache_seconds`. The `drives` setting
selects the mount points for capacity.

Each root shows its path and walk state. An error shows the cause from the report.
Each tracked folder shows its size and sample age. An unread sample shows
“not measured yet”. A measured zero shows its age. During a walk, Review Links
keeps the last complete sizes and sample times for that root. If Review Links
has never read a complete report for the root, it shows its samples as unread.

The Sessions card uses each session's exact path in the report. A session
without a sample shows a dash.

Measure now requests `cargo-tonnage rewalk --root <path>` for each reported root.
The page also requests a walk when the report age exceeds `cache_seconds`.
It checks the report until each requested root finishes or the wait limit expires.
When present, a root's `attempt_id` identifies its last completed attempt.
The producer must change that ID after each success or failure. Use null before
the first attempt completes. Older reports identify a completed walk by a state
change, a new error, or a new `walked_at` value.

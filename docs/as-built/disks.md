# Disks sizes

Disks reads the version 2 cargo-tonnage report from `tonnage_file` in
`config/disks.conf`. The default is `/run/cargo-tonnage/sizes.json`.
The page reads drive capacity and the cleanup floor from `disks.json`.

Each root shows its path and walk state. An error shows the cause from the report.
Each tracked folder shows its size and sample age. An unread sample shows
“not measured yet”. A measured zero shows its age. During a walk, the page
uses the last sizes and sample times that the service reports.

The Sessions card uses each session's exact path in the report. A session
without a sample shows a dash.

Measure now requests `cargo-tonnage rewalk --root <path>` for each reported root.
The page also requests a walk when the report age exceeds `cache_seconds`.
It checks the report until each requested root finishes or the wait limit expires.

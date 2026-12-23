# Disks sizes

A host expects a version 2 cargo-tonnage report only when it has a `tonnage_file` setting in `config/disks.conf`.
Only natedev has this setting. It reads `/run/cargo-tonnage/sizes.json`.
When Disks cannot read a current report, `size_report_state` gives one of three states.

- `no_setting` means the host has no report path. Disks shows capacity only.
- `not_on_yet` means the report and service record are absent and systemd cannot find the service.
  Disks clears the alert, shows a neutral card, and hides Measure now.
- `fault` covers all other missing, unreadable, invalid, or stale reports.
  Disks shows the repair steps and keeps one alert open until a fresh valid report arrives or the state changes.

Both `not_on_yet` and `fault` show the last complete sizes when available.
Only a missing report starts the service check.
The report folder name gives the service name and the folder under `/var/lib`.
After the first good report, the person who installs the service writes `/var/lib/cargo-tonnage/service-turned-on` by hand.
Disks checks this record first. Only a “no such file” result permits the next check.
Disks runs `systemctl show -p LoadState --value cargo-tonnage.service` with a two-second timeout.
Only exit status zero and the exact output `not-found` permit `not_on_yet`.
An existing record or any check error gives `fault`.

Review Links writes capacity and the cleanup floor to `disks.json`. It
refreshes the file when its age reaches `cache_seconds`. The `drives` setting
selects the mount points for capacity.

Each root shows its path. A ready root has no state line.
During a walk, the page says that the service measures folder sizes.
If a measure fails, the page says whether it shows older sizes.
It shows the cause if the report gives one.
Each tracked folder shows its size and sample age. An unread sample shows
“not measured yet”. A measured zero shows its age. During a walk, Review Links
keeps the last complete sizes and sample times for that root.
Review Links saves these samples in a private file so they survive a restart.
If Review Links has no complete samples for the root, it shows the walking samples as unread.
A root in error state shows the folders in the current report.

The Sessions card uses each session's exact path in the report. A session
without a sample shows a dash.

Measure now requests `cargo-tonnage rewalk --root <path>` for each reported root.
The page also requests a walk when the report age exceeds `cache_seconds`.
It checks the report until each requested root finishes or the wait limit expires.
The report must follow the server's baseline report.
For reports in the same second, the page compares their file modification times in nanoseconds.
Each root's `attempt_id` is an unsigned 64-bit integer.
cargo-tonnage starts at 1 on each service run and increases the ID when a walk starts.
A failed walk keeps its ID. A refusal before a walk starts keeps the previous ID.
A finished walk with a higher ID completes the request.
A request that joins an active walk completes when that walk finishes with the same ID.
A finished walk with a lower ID completes the request when the report time increases after a service restart.
Disks uses `folders` for sizes and ignores each root's `refusals` and `folder_samples`.
Older reports identify a completed walk by a state change, a new error, or a new `walked_at` value.
If a newer report repeats the same terminal state without an attempt ID, the page cannot confirm whether the walk finished.
When the wait limit expires with only these roots pending, the page says it could not confirm the result.

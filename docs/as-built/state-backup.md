# AWS cost history backup

The backup copies AWS history from natedev to the Mac. It selects files with the include and exclude patterns in `config/state_backup.conf`.

An exclude pattern takes priority. The tool skips non-regular files, symlinks, and temporary files from the shared atomic writer.

The exclude list omits known files that hold presigned URLs.

The tool checks the selected files for AWS credentials, presigned URL fields, and private key headers. A match stops the backup before it sends data.

## Commands

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup.py run
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup.py status
```

The Mac refuses symlinks in the archive path. It verifies the SHA-256 and publishes the checksum before the archive. The tool keeps earlier archives.

The tool saves the time, archive name, file hashes, and destination in `~/.local/state/state-backup/last.json`. It uses `XDG_STATE_HOME` when set.

The next run prints `unchanged` if the file paths, hashes, and destination are the same. The `status` command prints the saved time, archive name, and file count.

A failed run sends an alert with the key `state-backup:aws`. A successful run retires the alert if the failed run saved the pending alert marker.

## Settings

Edit `~/.claude/config/state_backup.conf` on natedev.

| Key | Purpose |
| --- | --- |
| `source.folder` | Local folder that holds AWS history. |
| `include.patterns` | Space-separated patterns for paths relative to the source. A `/**` suffix includes all files under a folder. |
| `exclude.patterns` | Space-separated patterns for paths to omit, including logs, locks, and presigned URL files. |
| `interval_minutes` | Minutes between timer starts. |
| `mac.folder` | Archive folder on the Mac. A leading `~/` uses the Mac account's home folder. |

The backup uses the `mac` target in `config/build_targets.conf`. It reads the SSH host and connection timeout from that target's settings file, `config/mac_test.conf`.

## Restore to scratch

1. Copy one `aws-state-*.tar.gz` archive and its adjacent `.sha256` file to the same local folder.
2. Choose an empty or absent scratch folder outside the backup source.
3. Run the restore command with the actual archive name and scratch folder.
4. Inspect the restored files in the scratch folder.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup.py \
  restore ./aws-state-20261120T230000000000Z.tar.gz --into ./aws-history-check
```

The tool checks the archive SHA-256 before it extracts files. It refuses absolute paths, parent traversal, links, and special files.

## Test-role peer backup

Run the peer commands from the member host. Use the unit's recorded work order and the four continuing test staff IDs.

The Mac stores peer archives under `~/backups/<source-alias>/test-role-state`. The tool reads the workstation aliases from `config/machines.conf`. Each source has its own revision sequence.

```sh
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup_peer.py peer-export \
  --run "$run" --member "$producer" --member "$showrunner" --member "$director" \
  --member "$worker" --work-order "$work_order"
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup_peer.py peer-copy
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup_peer.py peer-status
~/.claude/scripts/lib/py ~/.claude/scripts/backup/state_backup_peer.py peer-restore \
  "$archive" --into "$destination_run" --completion-id "$completion_id"
```

`peer-copy` retries the queued revisions in order. `peer-status` reports the verified revision and lag. `peer-restore` restores the selected assignment into an existing test run.

Pass `--operation` to `peer-export` to stage one revision under the admitted switch claim. Pass the same ID to `peer-restore` to select that operation. Workers of one test unit can export under their own claims. Their director does not need a claim. A managed export includes the saved catch-up context. An unfenced export skips transcript reads.

Managed export reads claims, run files, and transcripts on the member host. It stages the revision on that host. Separate locks protect staging and copying.

The staff authority writes the owner fences and publishes owners. When the member host owns the staff record, it takes row locks for these writes. On a peer, the staff API sends conditional writes to the authority without holding the local row locks.

Call `preflight_for_switch` with the selected staff IDs before the first fence or stop. Preflight checks the selection, the source run, and the saved assignments. It checks peer reachability when the recorded launch host differs from the source host. Preflight writes no files and takes no claim.

After all selected members stop, call `state_backup_peer.export_for_switch` with the operation ID and staff IDs. Both checks return immediately for a selection of only live roles or unknown IDs. They refuse a selection that mixes test roles with live roles or unknown IDs. They also refuse a test worker whose unit director is a live role. Start the destinations after the export succeeds. The export reads work orders from the recorder passes. An operation with no open run exports only the member files.

Run both switch entries on the member host for a same-host switch. The export stages the revision locally and returns without contacting the backup peer. A retry reuses the staged revision. A later peer export or `peer-copy` sends the queued revisions in order. A known cross-host export still copies the revision before it returns.

The switch can use `state_backup_peer.restore_for_switch` after it records `DESTINATION_PROVED`. The entry takes the member's staff ID, the new native ID, the encoded `NativeOwnerStart`, and the proved account home. It returns immediately for live roles or unknown member IDs.

For a test role, the entry checks the admitted claim and the switch journal. It compares the source host in the journal with the proved destination host. On the same host, restore checks the local archive's SHA-256 checksum and predecessor chain. For a cross-host switch, it uses the peer's verified revision list. It fetches the archive from the peer if necessary.

The test unit's open run must match the saved run ID. A same-host switch can import into that unit's original open run. All other restores require a separate destination outside the source run. The restore imports assignments, work orders, and phase mappings. It preserves accepted deliveries.

A member-only revision restores delivery evidence without opening a recorder run. For a switch export or a worker-only revision, `restore_for_switch` publishes each owner after it proves that member's destination. Managed `peer-restore` proves all members before it publishes any owner. The restore checks a Mac process over the same SSH route as the archive. The backup lock serializes import and publication. The restore rechecks the claim generations under the shared claim lock before publication. A published member with a finished claim counts as restored. A completed rollback leaves the original owner active and allows the other members to restore. A failed check raises `BackupRefused` and leaves the affected destination fenced.

## NixOS user service and timer

Save this module next to a copy of `state_backup.conf` in the NixOS configuration. Use the same interval value as the live configuration.

Rebuild the NixOS configuration after you change the interval. The service reads the live backup settings on each run.

```nix
{ lib, pkgs, ... }:
let
  settings = builtins.readFile ./state_backup.conf;
  intervalLines = builtins.filter (match: match != null) (
    map (builtins.match "[[:space:]]*interval_minutes[[:space:]]*=[[:space:]]*([1-9][0-9]*)[[:space:]]*")
      (lib.splitString "\n" settings)
  );
  intervalMinutes =
    assert builtins.length intervalLines == 1;
    builtins.head (builtins.head intervalLines);
in {
  systemd.user.services.state-backup = {
    description = "Copy AWS cost history to the Mac";
    path = [ pkgs.bash pkgs.coreutils pkgs.openssh pkgs.python313 ];
    serviceConfig = {
      Type = "oneshot";
      UMask = "0077";
      ExecStart = "%h/.claude/scripts/lib/py %h/.claude/scripts/backup/state_backup.py run";
    };
  };

  systemd.user.timers.state-backup = {
    description = "Copy AWS cost history at the configured interval";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnStartupSec = "${intervalMinutes}m";
      OnUnitActiveSec = "${intervalMinutes}m";
      Unit = "state-backup.service";
    };
  };
}
```

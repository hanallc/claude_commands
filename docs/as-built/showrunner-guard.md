# Showrunner write guard

The guard protects the main checkouts of enrolled showrunners from direct tool writes.
It permits the production's live document, LOG, notes folder, and approved client files.
It checks each destination in a tool call.
The guard also refuses built-in Claude `Agent` calls for enrolled showrunners.
Use a read-only review worker for reviews.
Use the serving merge unit to publish changes.

| Client | Registration | Tools |
| --- | --- | --- |
| Claude | `settings.json` calls the PreToolUse and PostToolUse tables in `scripts/hooks/hook_dispatch.py`. | `Bash\|Edit\|Write\|NotebookEdit\|MultiEdit\|Agent` |
| Codex | `scripts/hooks/codex_hooks.py` installs and checks the trusted PreToolUse and PostToolUse commands. | `Bash\|apply_patch` |

Both PreToolUse entries use the policy in `scripts/hooks/showrunner_guard.py`.
The policy runs after the hook establishes enrollment and finds a protected target.
The two fronts refuse a policy timeout, error, or invalid result for that call.
They report an unknown identity or target.
The Claude dispatcher also checks the scope after a PreToolUse child fault and applies the same rule.
It uses the configured policy timeout for this check.
The Mac skips the guard and its staff lookup because no showrunner is enrolled there.
On the staff host, both clients use the 5 s hook I/O allowance to check the local staff record and the showrunner's document.
A confirmed unenrolled session skips the full staff snapshot.
Claude also skips the guard child and its capture files.
Codex reads the staff file once for enrollment and again when protected checkout discovery starts.
Its enrollment check uses the production resolver to read the document.
Both phases use one deadline.
`scripts/hooks/showrunner_guard_deadline.py` installs and restores the alarm handler.
If discovery reaches the deadline, the guard applies policy to the roots it found.
A denial takes precedence over an unknown target.
An enrollment timeout sends PreToolUse to the guard fault rule and produces a report from PostToolUse.

`production_lifecycle.py move-files --production <name>` uses the lifecycle move approval.
Only the named executor can use the approval for the two recorded destinations during its open window.
The executor can use `--reverse` for cargo-liner with the same approval and destinations after the window closes.

The PreToolUse hook saves one snapshot per session when the staff state folder and both call IDs are available.
PostToolUse compares the protected paths, index entries, and branch state when both IDs match.
It reports partial coverage if another call overwrites the snapshot or the comparison exceeds its budget.
It records observed writes in `~/.local/state/showrunner/<staff-id>/guard-writes.log`.
`config/showrunner_write_guard.conf` supplies the policy and report budgets.

## Restore the sdlc binding and pane entry after a resume failure

Use the staff ID and the old document path saved in the sdlc launch record.
Run the command from `~/.claude` with the current live document path.
The command restores the binding only if the current binding matches the expected values.

```sh
scripts/lib/py scripts/production/staff.py set-doc "<sdlc-staff-id>" \
    --machine "<machine>" --path "<old-doc>" --state live \
    --expected-machine "<machine>" --expected-path "<live-doc>" --expected-state live
```

Use the backup at `~/.local/state/showrunner/<sdlc-staff-id>/item154/launch.json`.
Save the staff row in its `staff` field and the raw pane entry in its `pane` field before the move.
Restore that pane entry in the same Herdr session before you retry the resume.

```sh
scripts/lib/py -c '
import json
import sys
from pathlib import Path
from scripts.agents import pane_record
from scripts.herdr import pane_launch
from scripts.lib import atomic_file

backup = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
entry = backup["pane"]
path = pane_record.record_path(sys.argv[2])
with pane_launch.locked(path):
    entries = pane_launch.read_entries(path)
    entries[entry["pane_id"]] = entry
    atomic_file.write_text_atomic(path, json.dumps(entries, indent=2, sort_keys=True) + "\n")
' "<launch.json>" "<Herdr session>"
```

## Record the installation

Devtools records `<pre-guard-revision>` from `git -C "$HOME/.claude" rev-parse HEAD` before the merge.

1. After the merge, install and check both Codex hooks for each account home.

   ```sh
   cd "$HOME/.claude"
   codex_home='<absolute CODEX_HOME path>'
   CODEX_HOME="$codex_home" scripts/lib/py scripts/hooks/codex_hooks.py install
   CODEX_HOME="$codex_home" scripts/lib/py scripts/hooks/codex_hooks.py check
   ```

2. After the guard proof passes, record the guard revision and active registrations.

   ```sh
   cd "$HOME/.claude"
   scripts/lib/py scripts/hooks/showrunner_guard.py record-ready
   ```

## Temporary recovery from a regular terminal

1. Invalidate the guard proof.

   ```sh
   printf '%s\n' '{}' > "$HOME/.local/state/showrunner/guard-ready.json"
   ```

2. Save unrelated local edits to the two Claude files.

   ```sh
   recovery_dir=$(mktemp -d)
   git -C "$HOME/.claude" diff --binary -- settings.json scripts/hooks/hook_dispatch.py > "$recovery_dir/worktree.patch"
   git -C "$HOME/.claude" diff --cached --binary -- settings.json scripts/hooks/hook_dispatch.py > "$recovery_dir/index.patch"
   printf '%s\n' "$recovery_dir"
   ```

3. Restore the Claude files from the revision that devtools recorded before the merge.

   ```sh
   pre_guard_revision='<pre-guard-revision>'
   git -C "$HOME/.claude" restore --source="$pre_guard_revision" -- settings.json scripts/hooks/hook_dispatch.py
   ```

4. Remove the Codex guard entries for each account home.
   Set `codex_home` to the path of the account home each time.
   The command preserves the other hooks and their trust.

   ```sh
   cd "$HOME/.claude"
   codex_home='<absolute CODEX_HOME path>'
   CODEX_HOME="$codex_home" scripts/lib/py scripts/hooks/codex_hooks.py remove-showrunner-guard
   ```

5. Reload each affected client.
   For a managed session, use the following commands with its session name.

   ```sh
   session='<session name>'
   agents stop "$session"
   agents resume "$session" --why "item 154: temporary guard recovery"
   ```

## Land the revert

1. Have natemerge prepare the matching guard revert against the current tip.
   Preserve later unrelated changes.
   Use the recorded revisions to identify the guard changes.

   ```sh
   guard_revision='<guard-revision>'
   git -C "$HOME/.claude" diff "$pre_guard_revision" "$guard_revision" -- settings.json scripts/hooks/hook_dispatch.py scripts/hooks/codex_hooks.py
   ```

2. Stop the affected clients before local promotion.

   ```sh
   agents stop "$session"
   ```

3. Restore the two Claude files in the index and the working tree from `HEAD`.

   ```sh
   git -C "$HOME/.claude" restore --source=HEAD --staged --worktree -- settings.json scripts/hooks/hook_dispatch.py
   ```

4. Have natemerge land the prepared revert.
   Use the actual unit and phase values in the prepared batch.
   The batch row has this form.

   ```text
   <unit> <phase> <prepared-revert-sha> --started <timestamp> --review-trial <review-trial> --delivers <summary>
   ```

   If the guard blocks natemerge, land the same prepared batch from a regular terminal.

   ```sh
   "$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/merge_checkpoint.py" --production sdlc --batch "<revert-batch>"
   ```

5. Check that the active branch is `main` and the status is empty.

   ```sh
   git -C "$HOME/.claude" branch --show-current
   git -C "$HOME/.claude" status --porcelain
   ```

6. Reload the clients after the clean main check.

   ```sh
   agents resume "$session" --why "item 154: guard revert landed"
   ```

7. Reapply the saved local edits after the clean main check.
   Apply the index patch first to restore its staged and working copies.
   Apply the working tree patch second to restore the unstaged edits.
   Review conflicts before applying either patch if its check fails.

   ```sh
   (
       set -e
       if test -s "$recovery_dir/index.patch"; then
           git -C "$HOME/.claude" apply --check --index "$recovery_dir/index.patch"
           git -C "$HOME/.claude" apply --index "$recovery_dir/index.patch"
       fi
       if test -s "$recovery_dir/worktree.patch"; then
           git -C "$HOME/.claude" apply --check "$recovery_dir/worktree.patch"
           git -C "$HOME/.claude" apply "$recovery_dir/worktree.patch"
       fi
   )
   ```

Keep new production creation paused until devtools completes the guard proof again.

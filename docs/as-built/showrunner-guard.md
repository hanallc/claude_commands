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
Clients outside the staff host skip the guard when the machine configuration identifies the staff host.
If the machine configuration is unreadable, the guard uses the full staff authority check.
Both clients use `hook_io_overhead_seconds` to bound the enrollment and discovery reads.
The local check reads the schema and scans the rows for a showrunner with the current session ID.
It can prove that a session is unenrolled without importing `staff.py`.
Claude also checks whether a matching showrunner's live document declares a merge checkout.
The full staff check runs when the quick check cannot decide.
Claude also skips the guard child and its capture files.
Codex retains one staff file read for enrollment and makes a fresh read when protected checkout discovery starts.
Its enrollment check uses the production resolver to read the document.
Both phases use one deadline.
`scripts/hooks/showrunner_guard_deadline.py` reads the enrollment fields and controls the read deadline.
If discovery reaches the deadline, the guard applies policy to the roots it found.
A denial takes precedence over an unknown target.
An enrollment timeout sends PreToolUse to the guard fault rule and produces a report from PostToolUse.

`production_lifecycle.py move-files --production <name>` uses the lifecycle move approval.
The guard and lifecycle use the same approval check.
Only the named executor can use the approval for the two recorded destinations during its open window.
The executor can use `--reverse` for cargo-liner with the same approval and destinations after the window closes.

The PreToolUse hook saves one snapshot per session when the staff state folder and both call IDs are available.
PostToolUse compares the protected paths, index entries, and branch state when both IDs match.
It reports partial coverage if another call overwrites the snapshot or the comparison exceeds its budget.
It records observed writes in `~/.local/state/showrunner/<staff-id>/guard-writes.log`.
`config/showrunner_write_guard.conf` supplies the policy budget, the report budget, and the hook I/O allowance.

## Restore the sdlc binding and pane entry after a resume failure

Run the restore from `~/.claude`.
Use the saved `launch.json`, the current live document path, and the Herdr session name.
The command checks the current binding before it restores the saved binding and pane entry.
Retry the resume after the restore.

```sh
scripts/lib/py scripts/hooks/showrunner_guard.py restore-sdlc "<launch.json>" "<live-doc>" "<Herdr session>"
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

Run the command from `~/.claude` in a regular terminal.
Supply each affected managed session name.
Use `--check` to print the actions without applying them.

```sh
scripts/lib/py -B scripts/hooks/showrunner_guard.py recover <session> ...
```

The command finds the revision before the guard registration and lists the Codex account homes.
It invalidates the proof and saves the staged and unstaged Claude edits to separate patches.
It restores the Claude files from that revision and removes the Codex guard entries.
It then stops and resumes each named session.
Set `pre_guard_revision` and `recovery_dir` to the printed values before the revert.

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

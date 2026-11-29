# Item 154, draft 11 findings

Source: review9.md (Fable review 9). Worker pass d53399b7, 03:02 EST Nov 20.


**M1 — Repaired.** Draft 10 lines 26 and 49 and the new reader row after line 64 cover validation and both execution routes. The command skips confirmation for cleanup and selects a sole candidate automatically. The valid confirmation route bypasses `cleanup`. The shell can then remove the origin ref, worktree, and local ref. Run the `/worktree_delete` fixture through validation and both execution routes. Verify refusal with and without a valid confirmation nonce. Compare the worktree and both ref tips before and after. Code and fixture references follow.

- `commands/worktree_delete.md:14`, `:15`, `:27`
- `scripts/worktree/worktrees.py:273`
- `scripts/worktree_delete/worktree_delete_validation.sh:48`
- `scripts/worktree_delete/perform_deletion.sh:27`, `:31`, `:33`, `:107`, `:124`, `:151`
- `scripts/worktree_delete/test_perform_deletion_rerun.py:17`

- **Low 1 — Repaired.** Step 2.1 and the reader table cover the wrap retire loop. Verify that wrap uses the merge unit’s staging record and preserves integration and both refs. `scripts/production/production_lifecycle.py:648`, `:655`, `:659`.
- **Low 2 — Repaired.** Keep `Merge branch` in the live document. Read the live `## Units` table after pointer publication. Verify former unit evidence, branch page exclusion, and checkpoint ref retention. `scripts/production/production_doc.py:107`, `scripts/review_links/branch_page.py:188`, `:316`, `:346`, `:501`, `scripts/production/merge_checkpoint.py:467`, `:512`.
- **Low 3 — Repaired.** Refuse a folder that is or contains a protected integration worktree. Run the tool against a fixture worktree root. Verify refusal before rescue or removal. `scripts/lint/gate_folders_delete.py:156`, `:181`, `:235`, `scripts/lint/test_gate_folders_delete.py:108`.
- **Low 4 — Repaired.** Name the demotion switch in step 2.1 and the reader table. Verify the switch in child integration. Compare main’s branch, tip, and index. `scripts/production/demote_showrunner.py:317`, `scripts/production/test_demote_showrunner.py:611`.
- **Low 5 — Repaired.** Devtools provisions the Mac repository when a new production registers. Verify the first push for a new staff ID. `/etc/nixos/modules/darwin/git.nix:23`, `scripts/production/log_backup.py:57`.
- **Low 6 — Repaired.** Document the overlap limit of one snapshot per session. Overlap two calls and verify partial coverage for the overwritten snapshot. `scripts/production/showrunners.py:363`, `scripts/hooks/hook_dispatch.py:97`, `:106`, `scripts/hooks/codex_hooks.py:86`.
- **Low 7 — Repaired.** Skip writes when the staff state folder is absent. Verify that both hooks leave it absent, including PostToolUse after a wrap. `scripts/production/tidy_wrapped.py:48`, `:260`, `scripts/production/showrunners.py:363`.
- **Low 8 — Repaired.** Devtools runs the proposed `showrunner_guard.py record-ready`. Approval 4 covers both pauses. Verify refusal before proof and after recovery, then acceptance after proof. `scripts/hooks/hook_dispatch.py:97`, `scripts/hooks/codex_hooks.py:86`, `scripts/production/production_lifecycle.py:206`, `scripts/production/add_showrunner.py:259`, `scripts/production/promote_showrunner.py:328`, `scripts/style/add_style.py:209`.
- **Low 9 — Repaired.** Name `mkdir` and `cp -a` for the legacy copy. Verify the copied bytes. Record the exact batch command and verify terminal landing with natemerge blocked. `scripts/production/log_backup.py:28`, `:63`, `scripts/production/merge_checkpoint.py:2101`, `:2157`, `:2165`, `docs/plans/sdlc-production.md:14`.

## Summary

Repaired 1 Medium and 9 Low findings in the plan. Rejected 0. Open 0.

Changed draft 10 lines 1, 26, 27, 33, 49, 64, 78, 79, 80, and 170. Inserted two reader rows after line 64.

Checked the cited code at the local `origin/main`. The fixture checks and recovery rehearsal remain rollout work.

DONE d53399b7-75ab-4186-950a-187ca8a34083

## sdlc notes

1. The diff against draft 10 changes only lines 1, 26, 27, 33, 49, 64, 78-80 and 170. Two reader rows are new after line 64.
2. The diff adds no removal step. Each new protection is a refusal.
3. sdlc checked the new anchors at origin/main 6890b9f44: worktrees.py:273, perform_deletion.sh:27 and :33, worktree_delete_validation.sh:48, demote_showrunner.py:317, gate_folders_delete.py:181, production_lifecycle.py:655.
4. Approval 5 still says "Submit draft 10 for Fable review". The pass kept it word for word. bob decides if it changes to draft 11.

## Review 10 (final)

Fable review 10: 0 High, 0 Medium, 4 Low; 10 of 10 points really repaired. The review rounds end. bob gave four last edits at 03:10 EST Nov 20 with no new review:

1. Approval 2 names `showrunner_guard.py record-ready`. The step 1 agreement names the `guard-ready.json` format.
2. Approval 5 no longer names a draft review. The Fable review rule is below the step table.
3. Approval 4 states that an overlapping call gets a partial coverage report.
4. Step 2.1 states the resolver error refusal, the confirmation file after a refusal, and the check before `gate_folders_delete.py:173`.

#!/usr/bin/env bash
# Send the deletion preview identifier to the worktree command.

# A Codex session has no TMPDIR of its own, so the previews are in the state folder.
# perform_deletion.sh changes the working folder, so a relative state folder does not count.
WT_CONFIRM_DIR="${XDG_STATE_HOME:-}"
[[ "$WT_CONFIRM_DIR" == /* ]] || WT_CONFIRM_DIR="$HOME/.local/state"
WT_CONFIRM_DIR+="/worktree-delete"
WT_CONFIRM_TTL_SECONDS=600

wt_command() {
    "$SCRIPT_DIR/../lib/py" "$SCRIPT_DIR/../worktree/worktrees.py" "$@"
}

#!/usr/bin/env bash
# Make this repo's git clean filters work on whatever machine it is sitting on.
# Idempotent, quiet when everything is already in place, and safe to run from a
# hook. SessionStart runs it, so a fresh clone repairs itself on first launch.
#
# Why it has to exist: a clean filter is two halves in two places. .gitattributes
# names the driver and is committed, so it travels. The driver's definition
# lives in .git/config, which is never cloned. A clone with the name but no
# definition does NOT error -- git treats a missing driver as a plain
# pass-through, and filter.<name>.required does not cover it (that only applies
# to a defined filter that fails). The filters would simply be absent, and the
# churn they exist to hide would start landing in commits with nothing to say
# why. Nothing inside git can fix that: any config pointing git at a committed
# filter definition is itself a local config change, so the bootstrap has to
# come from outside the repo.
#
# Three things are needed, and all three are per-machine:
#   1. the filter drivers, in .git/config (and no retired one)
#   2. the launchd watcher, which keeps `git status` quiet after each write
#      and snapshots settings.json's local-only keys for the smudge to restore
#   3. a restore and a guarded clean that saves local values before the index refresh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# shellcheck source=/dev/null
source "$SCRIPT_DIR/git_filters_table.sh"
# shellcheck source=/dev/null
source "$SCRIPT_DIR/settings_local_keys.sh"

if ! git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    echo "ensure_git_filters: $REPO_ROOT is not a git repository; skipping." >&2
    exit 0
fi

# ── 1. filter drivers ──
installed=()
for entry in "${GIT_FILTERS[@]}"; do
    git_filters_parse "$entry"
    name="$GF_NAME"

    # Both halves are checked: a machine configured before the settings.json
    # smudge existed has the right clean and a stale `cat` smudge.
    current_clean="$(git -C "$REPO_ROOT" config --local --get "filter.$name.clean" 2>/dev/null || true)"
    current_smudge="$(git -C "$REPO_ROOT" config --local --get "filter.$name.smudge" 2>/dev/null || true)"
    current_required="$(git -C "$REPO_ROOT" config --local --get "filter.$name.required" 2>/dev/null || true)"
    [[ "$current_clean" == "$GF_CLEAN" && "$current_smudge" == "$GF_SMUDGE" && "$current_required" == true ]] && continue

    if git -C "$REPO_ROOT" config --local "filter.$name.clean" "$GF_CLEAN" 2>/dev/null &&
        git -C "$REPO_ROOT" config --local "filter.$name.smudge" "$GF_SMUDGE" 2>/dev/null &&
        git -C "$REPO_ROOT" config --local "filter.$name.required" true 2>/dev/null; then
        installed+=("$name")
    else
        # Worth saying out loud: an unwritable .git/config is exactly the state
        # this script exists to catch, and staying quiet about it would repeat
        # the failure it is here to prevent.
        echo "ensure_git_filters: could not configure filter.$name in $REPO_ROOT." >&2
    fi
done

# A driver the repo no longer uses goes, and its path's index entry is made to
# see the file as it is (git_filters_table.sh says why).
git_filters_retire "$REPO_ROOT"

# ── 2. launchd watcher ──
# The plist is generated rather than symlinked from a committed copy: it has to
# carry absolute paths, and a committed one would hard-code the home directory
# of the machine it was written on -- the exact assumption a new machine breaks.
ensure_watcher() {
    command -v launchctl >/dev/null 2>&1 || return 0

    # Only the shared config home gets a watcher. The label is a single
    # system-wide name, so any other copy of this repo -- a clone, a backup, a
    # worktree -- would otherwise point the one watcher at itself and silently
    # stop refreshing the directory that is actually in use. Filters still work
    # in such a copy; only the `git status` cosmetics lag, which is the right
    # trade for a checkout nothing is reading config from.
    local live_dir
    live_dir="$(cd "$HOME/.claude" 2>/dev/null && pwd)" || return 0
    [[ "$REPO_ROOT" == "$live_dir" ]] || return 0

    # nix-darwin owns this watcher now (modules/darwin/claude-git-filters.nix
    # loads it as org.nixos.claude-git-filters). While that agent is loaded the
    # legacy plist must stay gone: recreating it here re-registers a second
    # copy on every session start, which is what kept undoing the Stage 4
    # step 9a removal.
    if launchctl print "gui/$(id -u)/org.nixos.claude-git-filters" >/dev/null 2>&1; then
        return 0
    fi

    local dst="$HOME/Library/LaunchAgents/$GIT_FILTERS_LABEL.plist"
    # The Nix job writes to the same file. launchd makes the file, but not its folder.
    local log="$HOME/Library/Logs/nate-jobs/claude-git-filters.log"
    local watch_paths="" entry desired
    for entry in "${GIT_FILTERS[@]}"; do
        git_filters_parse "$entry"
        watch_paths+="        <string>$REPO_ROOT/$GF_PATH</string>"$'\n'
    done

    desired="$(
        cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$GIT_FILTERS_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$SCRIPT_DIR/refresh_filtered_index.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>WatchPaths</key>
    <array>
$watch_paths    </array>
    <key>ThrottleInterval</key>
    <integer>1</integer>
    <key>StandardOutPath</key>
    <string>/dev/null</string>
    <key>StandardErrorPath</key>
    <string>$log</string>
</dict>
</plist>
PLIST
    )"

    mkdir -p "$HOME/Library/LaunchAgents" "${log%/*}" || return 0

    # Reload only when the plist content or the loaded state actually changed;
    # a bootout/bootstrap cycle on every session start would be pure noise.
    if [[ -f "$dst" && ! -L "$dst" ]] && [[ "$(cat "$dst" 2>/dev/null)" == "$desired" ]] &&
        launchctl print "gui/$(id -u)/$GIT_FILTERS_LABEL" >/dev/null 2>&1; then
        return 0
    fi

    # Two sessions can start at the same time, so each run has its own new file.
    local new="$dst.$$"
    # The new job file takes its place only after the old job is unloaded.
    # A failure or a stop before that keeps the difference that makes the next run try again.
    printf '%s\n' "$desired" > "$new" || return 0
    if ! launchctl bootout "gui/$(id -u)/$GIT_FILTERS_LABEL" >/dev/null 2>&1 &&
        launchctl print "gui/$(id -u)/$GIT_FILTERS_LABEL" >/dev/null 2>&1; then
        rm -f "$new"
        return 0
    fi
    mv -f "$new" "$dst" || return 0
    launchctl bootstrap "gui/$(id -u)" "$dst" >/dev/null 2>&1 || true
    echo "ensure_git_filters: (re)loaded the $GIT_FILTERS_LABEL watcher"
}

ensure_watcher

# ── 3. catch up on anything that changed while the above was missing ──
# Restore missing local values before the guarded clean saves them.
settings_local_keys_restore
if ! git_filters_refresh_all "$REPO_ROOT"; then
    echo "ensure_git_filters: clean failed; index refresh stopped." >&2
    exit 1
fi
settings_local_keys_notices deliver

if ((${#installed[@]} > 0)); then
    echo "ensure_git_filters: installed ${installed[*]} in $REPO_ROOT"
fi

exit 0

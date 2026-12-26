#!/usr/bin/env bash

set -uo pipefail

# Every python3 here goes through the repo shim, which picks an interpreter
# by VERSION rather than by path. These scripts used to pin "$PY" --
# Apple 3.9 on the Mac, nonexistent on NixOS. The pin was never load-bearing:
# the tests in tests/ import typing.override and cannot run under 3.9 at all.
PY="${BASH_SOURCE[0]%/*}/../lib/py"
SNAPSHOT_TOOL="$HOME/.claude/scripts/prioritize/snapshot.py"
RENUMBER_TOOL="$HOME/.claude/scripts/prioritize/renumber.py"
WRITER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/writer_lock.py"
RUNNER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/runner_lock.py"
SIGNATURE_TOOL="$HOME/.claude/scripts/prioritize/watch_signature.py"
TRIM_LOG_TOOL="$HOME/.claude/scripts/lib/trim_log.py"
ISSUES_DIR="$HOME/rust/hanadocs/issues"
GOALS_FILE="$HOME/rust/hanadocs/prioritization goals.md"
# The vault as a git checkout, for the index refresh after a re-rank. See
# refresh_vault_git_index below for why that is this script's business.
VAULT_DIR="$HOME/rust/hanadocs"
VAULT_FILTER_NAME="hanadocs-strip-generated"
# Vault-relative, because git resolves a pathspec against its own working
# directory and every git call below runs with -C "$VAULT_DIR".
VAULT_ISSUES_PATHSPEC="issues"
# The cache root is chosen per platform, not by XDG alone. XDG_CACHE_HOME is
# normally UNSET -- the spec says fall back to ~/.cache -- so a plain
# "${XDG_CACHE_HOME:-$HOME/Library/Caches}" reproduces the macOS layout on
# Linux rather than only on the Mac. It did: the first run on NixOS created
# ~/Library/Caches, a directory nothing else on the box has any reason to own.
# Darwin still gets Library/Caches so the Mac's existing snapshot keeps being
# found; orphaning it would force a needless full re-score.
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/$([ "$(uname -s)" = Darwin ] && echo Library/Caches || echo .cache)}/hanadocs-prioritize"
SUCCESS_SNAPSHOT="$CACHE_DIR/semantic-inputs.json"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/hanadocs-prioritize"
RUNNER_LOCK_FILE="$STATE_DIR/runner.lock"
PENDING_FILE="$STATE_DIR/pending"
EVENT_LOG="$STATE_DIR/events.log"
LAST_STATUS_FILE="$STATE_DIR/last-status"
DEBOUNCE_SECONDS="0.25"
RUNNER_BUSY_EXIT=75
POLL_SECONDS="0.5"
ERROR_RETRY_SECONDS="5"
CONCURRENT_RETRY_SECONDS="0.25"
CONCURRENT_CHANGE_EXIT=3

CANDIDATE_FILE=""
POST_RUN_FILE=""

umask 077
if ! mkdir -p "$STATE_DIR" "$CACHE_DIR"; then
    printf 'hanadocs prioritize watcher: could not create runtime directories\n' >&2
    exit 2
fi

timestamp() {
    date '+%Y-%m-%dT%H:%M:%S%z'
}

log() {
    printf '[%s] pid=%s %s\n' "$(timestamp)" "$$" "$*" >> "$EVENT_LOG"
}

write_status() {
    local state="$1"
    local result="$2"
    local detail="$3"
    local temporary

    temporary="$(mktemp "$STATE_DIR/.last-status.XXXXXX")" || return 1
    printf '%s %s result=%s detail=%s\n' \
        "$state" "$(timestamp)" "$result" "$detail" > "$temporary"
    mv -f "$temporary" "$LAST_STATUS_FILE"
}

mark_pending() {
    touch "$PENDING_FILE"
}

discard_temporary_snapshots() {
    [[ -n "$CANDIDATE_FILE" ]] && rm -f "$CANDIDATE_FILE"
    [[ -n "$POST_RUN_FILE" ]] && rm -f "$POST_RUN_FILE"
    CANDIDATE_FILE=""
    POST_RUN_FILE=""
}

settled_state_is_current() {
    local check_status
    local settle_snapshot
    local snapshot_status

    if [[ ! -f "$SUCCESS_SNAPSHOT" ]]; then
        return 1
    fi
    settle_snapshot="$(mktemp "$CACHE_DIR/.semantic-inputs.settle.XXXXXX")" || {
        log "error: could not create settle snapshot"
        return 2
    }

    "$PY" "$SNAPSHOT_TOOL" --output "$settle_snapshot" >> "$EVENT_LOG" 2>&1
    snapshot_status=$?
    if (( snapshot_status != 0 )); then
        rm -f "$settle_snapshot"
        log "error: settle semantic snapshot failed exit=$snapshot_status"
        return 2
    fi
    if ! cmp -s "$settle_snapshot" "$SUCCESS_SNAPSHOT"; then
        rm -f "$settle_snapshot"
        return 1
    fi
    rm -f "$settle_snapshot"

    "$PY" "$RENUMBER_TOOL" --check >> "$EVENT_LOG" 2>&1
    check_status=$?
    if (( check_status == 0 )); then
        return 0
    fi
    if (( check_status == 1 )); then
        return 1
    fi
    log "error: settle rank check failed exit=$check_status"
    return 2
}

list_stale_vault_paths() (
    local vault=$1 issues=$2 state_dir=$3 index snapshot

    index=$(git -C "$vault" rev-parse --path-format=absolute --git-path index) || return 1
    [[ -e "$index" ]] || return 0
    snapshot=$(mktemp "$state_dir/.vault-index.XXXXXX") || return 1
    trap 'rm -f -- "$snapshot"' EXIT
    cp -- "$index" "$snapshot" || return 1

    # Git uses the index timestamp to decide when to check content despite matching stat data.
    # A zero timestamp on this copy disables that check and its clean filter.
    TZ=UTC0 touch -t 197001010000 "$snapshot" || return 1
    GIT_INDEX_FILE="$snapshot" git -C "$vault" diff-files --no-renames --name-only -z -- "$issues"
)

refresh_stale_vault_paths() (
    local vault=$1 issues=$2 state_dir=$3 temp_dir path pathspec stale_count=0

    temp_dir=$(mktemp -d "$state_dir/.vault-refresh.XXXXXX") || return 1
    trap 'rm -rf -- "$temp_dir"' EXIT
    trap 'exit 1' HUP INT TERM
    pathspec="$temp_dir/pathspec"

    list_stale_vault_paths "$vault" "$issues" "$state_dir" > "$temp_dir/stale" || return 1
    while IFS= read -r -d '' path; do
        [[ -n "$path" ]] || return 1
        printf ':(literal)%s\0' "$path" || return 1
        stale_count=$(( stale_count + 1 ))
    done < "$temp_dir/stale" > "$pathspec" || return 1
    [[ -z "$path" ]] || return 1
    if (( stale_count == 0 )); then
        printf '0 0\n'
        return 0
    fi
    cp -- "$pathspec" "$temp_dir/stale_pathspec" || return 1

    # Git diff takes pathspec arguments. Limit the size of each batch.
    # Read the edits only after all batches succeed.
    xargs -0 -n 64 git --no-optional-locks -C "$vault" diff --no-renames --name-only -z -- \
        < "$pathspec" > "$temp_dir/edited" || return 1
    while IFS= read -r -d '' path; do
        [[ -n "$path" ]] || return 1
        printf ':(exclude,literal)%s\0' "$path" || return 1
    done < "$temp_dir/edited" >> "$pathspec" || return 1
    [[ -z "$path" ]] || return 1

    # A writer can edit a note after the diff reads it, and the add then stages that edit.
    # Record the index entries first, and put back each entry whose content the add changed.
    xargs -0 -n 64 git --no-optional-locks -C "$vault" ls-files --stage -z -- \
        < "$temp_dir/stale_pathspec" > "$temp_dir/before" || return 1
    git -C "$vault" add --renormalize --pathspec-from-file="$pathspec" --pathspec-file-nul >&2 || return 1
    xargs -0 -n 64 git --no-optional-locks -C "$vault" ls-files --stage -z -- \
        < "$temp_dir/stale_pathspec" > "$temp_dir/after" || return 1
    local -A before_entries=()
    local entry restored_count=0
    while IFS= read -r -d '' entry; do
        before_entries[${entry#*$'\t'}]=$entry
    done < "$temp_dir/before" || return 1
    while IFS= read -r -d '' entry; do
        path=${entry#*$'\t'}
        [[ -n "${before_entries[$path]-}" ]] || return 1
        [[ "${before_entries[$path]}" != "$entry" ]] || continue
        printf '%s\0' "${before_entries[$path]}" || return 1
        restored_count=$(( restored_count + 1 ))
    done < "$temp_dir/after" > "$temp_dir/restore" || return 1
    if (( restored_count > 0 )); then
        git -C "$vault" update-index -z --index-info < "$temp_dir/restore" || return 1
    fi
    printf '%s %s\n' "$stale_count" "$restored_count"
)

# The clean filter removes the generated ranking fields from issue notes.
# Ranking writes can leave the index stat data stale and make `git status` report changes.
# `git diff-files` checks for stale entries before the watcher takes the lock.
# The watcher repeats the check under the lock because another writer can update the index.
# `git diff` applies the filter to find real edits among the stale entries.
# `git add --renormalize` updates the remaining entries with the current stat data.
# Literal pathspecs protect filenames that contain glob characters.
refresh_vault_git_index() {
    local configured stale_bytes stale_count restored_count refresh
    local refresh_warning="warning: vault git index refresh failed; status may report ranking churn"

    [[ -d "$VAULT_DIR/.git" ]] || return 0
    command -v git >/dev/null 2>&1 || return 0

    # No filter configured means no filtered paths to reconcile, and every issue
    # note is then legitimately modified. Renormalizing would rewrite the index
    # for all of them on every pass and buy nothing.
    configured="$(git -C "$VAULT_DIR" config --get "filter.$VAULT_FILTER_NAME.clean" 2>/dev/null)"
    if [[ -z "$configured" ]]; then
        log "vault clean filter not configured; skipping index refresh"
        return 0
    fi

    if ! stale_bytes=$(list_stale_vault_paths "$VAULT_DIR" "$VAULT_ISSUES_PATHSPEC" "$STATE_DIR" 2>> "$EVENT_LOG" | wc -c); then
        log "$refresh_warning"
        return 0
    fi
    if (( stale_bytes == 0 )); then
        log "vault git index already current; no refresh needed"
        return 0
    fi

    if refresh=$(
        export -f list_stale_vault_paths refresh_stale_vault_paths
        # Expand the variables in the shell that runs under the lock.
        # shellcheck disable=SC2016
        "$PY" -m scripts.lib.main_push_lock --checkout "$VAULT_DIR" -- \
            bash -c 'refresh_stale_vault_paths "$@"' bash "$VAULT_DIR" "$VAULT_ISSUES_PATHSPEC" "$STATE_DIR" \
            2>> "$EVENT_LOG"
    ) && read -r stale_count restored_count <<< "$refresh"; then
        if (( stale_count == 0 )); then
            log "vault git index already current; no refresh needed"
        else
            log "refreshed vault git index after ranking writes; stale entries=$stale_count"
        fi
        if (( restored_count > 0 )); then
            log "unstaged real edits that arrived during the index refresh=$restored_count"
        fi
    else
        log "$refresh_warning"
    fi
    return 0
}

cleanup() {
    discard_temporary_snapshots
}

trap cleanup EXIT

debounce_events() {
    while true; do
        rm -f "$PENDING_FILE"
        sleep "$DEBOUNCE_SECONDS"
        if [[ ! -e "$PENDING_FILE" ]]; then
            return
        fi
        log "coalescing another filesystem event during debounce"
    done
}

require_runtime() {
    if [[ ! -d "$ISSUES_DIR" ]]; then
        log "error: issues directory missing: $ISSUES_DIR"
        write_status "error" "preflight" "issues-directory-missing" || true
        return 1
    fi
    if [[ ! -f "$GOALS_FILE" ]]; then
        log "error: goals file missing: $GOALS_FILE"
        write_status "error" "preflight" "goals-file-missing" || true
        return 1
    fi
    if [[ ! -f "$SNAPSHOT_TOOL" ]]; then
        log "error: snapshot tool missing: $SNAPSHOT_TOOL"
        write_status "error" "preflight" "snapshot-tool-missing" || true
        return 1
    fi
    if [[ ! -f "$RENUMBER_TOOL" ]]; then
        log "error: renumber tool missing: $RENUMBER_TOOL"
        write_status "error" "preflight" "renumber-tool-missing" || true
        return 1
    fi
    if [[ ! -f "$WRITER_LOCK_TOOL" ]]; then
        log "error: writer lock tool missing: $WRITER_LOCK_TOOL"
        write_status "error" "preflight" "writer-lock-tool-missing" || true
        return 1
    fi
    if [[ ! -f "$RUNNER_LOCK_TOOL" ]]; then
        log "error: runner lock tool missing: $RUNNER_LOCK_TOOL"
        write_status "error" "preflight" "runner-lock-tool-missing" || true
        return 1
    fi
    if [[ ! -f "$SIGNATURE_TOOL" ]]; then
        log "error: watch signature tool missing: $SIGNATURE_TOOL"
        write_status "error" "preflight" "signature-tool-missing" || true
        return 1
    fi
    return 0
}

run_once() {
    local apply_status
    local check_status

    discard_temporary_snapshots
    CANDIDATE_FILE="$(mktemp "$CACHE_DIR/.semantic-inputs.candidate.XXXXXX")" || {
        log "error: could not create candidate snapshot"
        write_status "error" "snapshot" "candidate-create-failed" || true
        return 2
    }

    "$PY" "$SNAPSHOT_TOOL" --output "$CANDIDATE_FILE" >> "$EVENT_LOG" 2>&1
    apply_status=$?
    if (( apply_status != 0 )); then
        log "error: semantic snapshot failed exit=$apply_status"
        write_status "error" "snapshot" "exit-$apply_status" || true
        return "$apply_status"
    fi

    if [[ -f "$SUCCESS_SNAPSHOT" ]] && cmp -s "$CANDIDATE_FILE" "$SUCCESS_SNAPSHOT"; then
        rm -f "$CANDIDATE_FILE"
        CANDIDATE_FILE=""
        "$PY" "$RENUMBER_TOOL" --check >> "$EVENT_LOG" 2>&1
        check_status=$?
        if (( check_status == 0 )); then
            log "semantic inputs and generated ranking state unchanged"
            write_status "ok" "no-op" "semantic-inputs-and-ranking-unchanged" || true
            return 0
        fi
        if (( check_status != 1 )); then
            log "error: unchanged-input rank check failed exit=$check_status"
            write_status "error" "rank-check" "exit-$check_status" || true
            return "$check_status"
        fi

        log "semantic inputs unchanged but generated ranking drifted; repairing"
        "$PY" "$RENUMBER_TOOL" --apply >> "$EVENT_LOG" 2>&1
        apply_status=$?
        if (( apply_status != 0 )); then
            if (( apply_status == CONCURRENT_CHANGE_EXIT )); then
                log "ranking files changed during generated-state repair; retry required"
                write_status "pending" "rerun" "concurrent-change-during-repair" || true
                return "$apply_status"
            fi
            log "error: generated ranking repair failed exit=$apply_status"
            write_status "error" "rank-repair" "exit-$apply_status" || true
            return "$apply_status"
        fi
        "$PY" "$RENUMBER_TOOL" --check >> "$EVENT_LOG" 2>&1
        check_status=$?
        if (( check_status != 0 )); then
            log "error: generated ranking repair validation failed exit=$check_status"
            write_status "error" "rank-repair-check" "exit-$check_status" || true
            return "$check_status"
        fi
        log "repaired generated ranking state without semantic input changes"
        write_status "ok" "repaired" "score-and-rank-canonical" || true
        return 0
    fi

    log "semantic ranking inputs changed; applying score and rank update"
    "$PY" "$RENUMBER_TOOL" --apply >> "$EVENT_LOG" 2>&1
    apply_status=$?
    if (( apply_status != 0 )); then
        if (( apply_status == CONCURRENT_CHANGE_EXIT )); then
            log "ranking files changed during apply; successful snapshot unchanged"
            write_status "pending" "rerun" "concurrent-change-during-apply" || true
            return "$apply_status"
        fi
        log "error: renumber apply failed exit=$apply_status; successful snapshot unchanged"
        write_status "error" "renumber-apply" "exit-$apply_status" || true
        return "$apply_status"
    fi

    "$PY" "$RENUMBER_TOOL" --check >> "$EVENT_LOG" 2>&1
    check_status=$?
    if (( check_status != 0 )); then
        log "error: post-apply validation failed exit=$check_status; successful snapshot unchanged"
        write_status "error" "post-apply-check" "exit-$check_status" || true
        return "$check_status"
    fi

    POST_RUN_FILE="$(mktemp "$CACHE_DIR/.semantic-inputs.post-run.XXXXXX")" || {
        log "error: could not create post-run snapshot"
        write_status "error" "snapshot" "post-run-create-failed" || true
        return 2
    }
    "$PY" "$SNAPSHOT_TOOL" --output "$POST_RUN_FILE" >> "$EVENT_LOG" 2>&1
    apply_status=$?
    if (( apply_status != 0 )); then
        log "error: post-run semantic snapshot failed exit=$apply_status"
        write_status "error" "snapshot" "post-run-exit-$apply_status" || true
        return "$apply_status"
    fi

    if ! cmp -s "$CANDIDATE_FILE" "$POST_RUN_FILE"; then
        log "ranking inputs changed during renumber; scheduling one fresh pass"
        write_status "pending" "rerun" "inputs-changed-during-pass" || true
        mark_pending
        return 0
    fi

    rm -f "$POST_RUN_FILE"
    POST_RUN_FILE=""
    if ! mv -f "$CANDIDATE_FILE" "$SUCCESS_SNAPSHOT"; then
        log "error: could not commit successful semantic snapshot"
        write_status "error" "snapshot-commit" "atomic-move-failed" || true
        return 2
    fi
    CANDIDATE_FILE=""

    log "renumber completed, validated, and committed semantic snapshot"
    write_status "ok" "updated" "score-and-rank-canonical" || true
    return 0
}

run_daemon() {
    local baseline=""
    local observed
    local after
    local confirmed
    local signature_status
    local runner_status
    local settle_status
    local py_direct

    if ! require_runtime; then
        return 2
    fi

    # The shim picks an interpreter by version, and reaching it costs a bash
    # process per call -- which this loop pays twice a second, forever, to
    # re-answer a question whose answer does not move. Measured 2026-09-11 it
    # was the largest single source of short-lived processes on this machine.
    # Resolve once here and call the interpreter directly in the poll below.
    # Anything unexpected falls back to the shim, so a resolution that fails
    # costs the old process count rather than a dead daemon.
    py_direct="$("$PY" -c 'import sys; print(sys.executable)' 2>> "$EVENT_LOG")"
    if [[ -z "$py_direct" || ! -x "$py_direct" ]]; then
        py_direct="$PY"
        log "warning: could not resolve an interpreter directly; polling through the shim"
    fi

    log "persistent signature watcher started"
    while true; do
        observed="$("$py_direct" "$SIGNATURE_TOOL" 2>> "$EVENT_LOG")"
        signature_status=$?
        if (( signature_status != 0 )); then
            log "error: watch signature failed exit=$signature_status; retrying"
            write_status "error" "watch-signature" "exit-$signature_status" || true
            # An interpreter that has gone away -- garbage collected out of the
            # nix store, uninstalled -- would otherwise fail this poll forever.
            # Hand the next pass back to the shim, which re-resolves.
            if [[ "$py_direct" != "$PY" && ! -x "$py_direct" ]]; then
                py_direct="$PY"
                log "interpreter no longer executable; polling through the shim"
            fi
            baseline=""
            sleep "$ERROR_RETRY_SECONDS"
            continue
        fi
        if [[ -n "$baseline" ]] && [[ "$observed" == "$baseline" ]]; then
            sleep "$POLL_SECONDS"
            continue
        fi

        bash "$0"
        runner_status=$?
        if (( runner_status != 0 )); then
            if (( runner_status == CONCURRENT_CHANGE_EXIT )); then
                log "files changed during ranking; coalescing and retrying"
                baseline=""
                sleep "$CONCURRENT_RETRY_SECONDS"
                continue
            fi
            log "error: detected change was not ranked exit=$runner_status; retrying"
            baseline=""
            sleep "$ERROR_RETRY_SECONDS"
            continue
        fi

        after="$("$py_direct" "$SIGNATURE_TOOL" 2>> "$EVENT_LOG")"
        signature_status=$?
        if (( signature_status != 0 )); then
            log "error: post-run watch signature failed exit=$signature_status; retrying"
            baseline=""
            sleep "$ERROR_RETRY_SECONDS"
            continue
        fi
        if [[ "$after" != "$observed" ]]; then
            settled_state_is_current
            settle_status=$?
            confirmed="$("$py_direct" "$SIGNATURE_TOOL" 2>> "$EVENT_LOG")"
            signature_status=$?
            if (( signature_status != 0 )); then
                log "error: settle watch signature failed exit=$signature_status; retrying"
                write_status "error" "watch-signature" "settle-exit-$signature_status" || true
                baseline=""
                sleep "$ERROR_RETRY_SECONDS"
                continue
            fi
            if (( settle_status == 0 )) && [[ "$confirmed" == "$after" ]]; then
                log "ranking writes changed file signatures; semantic inputs and ranks remain canonical"
                baseline="$confirmed"
                sleep "$POLL_SECONDS"
                continue
            fi
            log "watched files changed during ranking or settle verification; starting one fresh pass"
            baseline=""
            continue
        fi
        baseline="$after"
        sleep "$POLL_SECONDS"
    done
}

if [[ "${1:-}" == "--daemon" ]]; then
    if (( $# != 1 )); then
        log "error: invalid daemon watcher invocation"
        exit 2
    fi
    run_daemon
    exit $?
fi

if [[ "${1:-}" != "--locked" ]]; then
    if (( $# != 0 )); then
        log "error: unsupported watcher arguments: $*"
        exit 2
    fi
    if [[ ! -f "$RUNNER_LOCK_TOOL" ]]; then
        log "error: runner lock tool missing: $RUNNER_LOCK_TOOL"
        write_status "error" "preflight" "runner-lock-tool-missing" || true
        exit 2
    fi

    while true; do
        mark_pending
        "$PY" "$RUNNER_LOCK_TOOL" run "$RUNNER_LOCK_FILE" \
            bash "$0" --locked
        runner_status=$?
        if (( runner_status == RUNNER_BUSY_EXIT )); then
            log "watcher already running; marked one pending rerun"
            exit "$RUNNER_BUSY_EXIT"
        fi
        if [[ -e "$PENDING_FILE" ]]; then
            log "filesystem event arrived during runner lock handoff"
            continue
        fi
        exit "$runner_status"
    done
fi

if (( $# != 1 )); then
    log "error: invalid locked watcher invocation"
    exit 2
fi

if ! trim_output="$("$PY" "$TRIM_LOG_TOOL" "$EVENT_LOG" 2>&1)"; then
    trim_output=${trim_output##*$'\n'}
    log "warning: event log trim failed: $trim_output"
fi

if ! require_runtime; then
    exit 2
fi

last_status=0
while true; do
    debounce_events
    run_once
    last_status=$?

    if [[ -e "$PENDING_FILE" ]]; then
        log "pending filesystem event detected; starting one coalesced rerun"
        continue
    fi

    # Once per locked session, after the last pass, rather than inside run_once:
    # a coalesced rerun would otherwise pay for a full index refresh on every
    # pass, and only the final state of the notes is worth reconciling.
    # A previous process can stop after saving its snapshot and before this
    # index-only step. Reconcile live filtered content even on a no-op rerun.
    refresh_vault_git_index

    exit "$last_status"
done

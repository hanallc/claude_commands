#!/usr/bin/env bash
# Wait for the child of a relaunch with no Python process alive during the wait (List 2710).
# relaunch.py replaces itself with this file (exec), so the wait keeps its pid, process group and terminal.
# The file works with Bash 3.2, the Bash of a Mac.
#
# Usage: bash -p relaunch_wait.sh PYTHON RELAUNCH run -- ARGUMENT...
#   -p  ignore BASH_ENV and exported functions. The child still gets both.
#   RELAUNCH_STDERR  the descriptor of the standard error of the terminal.
#   RELAUNCH_FILES   the path of the request and of the hold of this process, without .json and .hold.
# With no request and no hold, this shell ends with the exit status of the child.
# Otherwise it replaces itself with PYTHON RELAUNCH run -- ARGUMENT... and gives
# RELAUNCH_ENDED="<pid>:<exit status of the child>".

# Bash reads a file in parts. One function keeps a change of this file away from a wait that runs.
relaunch_wait() {
    local python=$1 relaunch=$2 status
    shift 4
    # Bash itself says "Killed" and shows the command when a signal ends the child.
    exec 2>/dev/null
    # A window size change must not change LINES and COLUMNS of the environment.
    shopt -u checkwinsize
    shopt -s execfail
    # The child gets the signal state from before this trap.
    trap : INT
    "$python" "$relaunch" start -- "$@" 2>&"$RELAUNCH_STDERR"
    status=$?
    [ -e "$RELAUNCH_FILES.json" ] || [ -e "$RELAUNCH_FILES.hold" ] || exit "$status"
    export RELAUNCH_ENDED="$$:$status"
    exec 2>&"$RELAUNCH_STDERR"
    exec "$python" "$relaunch" run -- "$@"
    exit 1
}
relaunch_wait "$@"

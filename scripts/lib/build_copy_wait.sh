#!/usr/bin/env bash
# Wait for the command of a numbered copy with no Python process alive during the wait (List 2710).
# build_copies.py run replaces itself with this file (exec). The pid stays, so the lease of the copy stays correct.
# This shell keeps each lock descriptor open. The file works with Bash 3.2, the Bash of a Mac.
#
# Usage: bash -p build_copy_wait.sh PYTHON FILE ERRORS -- ARGUMENT...
#   -p      ignore BASH_ENV and exported functions. The command still gets both.
#   FILE    the open descriptor of build_copy_wait.py. A change of the file on disk does not reach a wait that runs.
#   ERRORS  the descriptor of the standard error of the command.
# At the end this shell replaces itself with the finish step, which releases the copy.

# Bash reads a file in parts. One function keeps a change of this file away from a wait that runs.
build_copy_wait() {
    local python=$1 file=$2 errors=$3 stopped="" child status
    local load='import os, sys
file = int(sys.argv.pop(1))
exec(compile(os.pread(file, os.fstat(file).st_size, 0), "build_copy_wait.py", "exec"))'
    shift 4
    # Bash itself says "Killed" and shows the command when a signal ends the child.
    exec 2>/dev/null
    # A window size change must not change LINES and COLUMNS of the environment.
    shopt -u checkwinsize
    shopt -s execfail
    # A trap ends the wait below at once. Bash ignores INT in a background child, and the start step undoes that.
    trap 'stopped=1' INT
    # Without <&0 a background child reads /dev/null.
    "$python" -P -c "$load" "$file" start "$@" <&0 2>&"$errors" &
    child=$!
    [ -n "$stopped" ] || wait "$child"
    status=$?
    [ -z "$stopped" ] || status=130
    # A second Ctrl-C must not stop the release of the copy.
    trap '' INT
    exec 2>&"$errors"
    exec "$python" -P -c "$load" "$file" finish "$status" "$child"
    exit 1
}
build_copy_wait "$@"

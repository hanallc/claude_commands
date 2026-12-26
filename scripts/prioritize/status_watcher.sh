#!/usr/bin/env bash

set -u

LABEL="com.natemccoy.hanadocs-prioritize"
# Every python3 here goes through the repo shim, which picks an interpreter
# by VERSION rather than by path. These scripts used to pin "$PY" --
# Apple 3.9 on the Mac, nonexistent on NixOS. The pin was never load-bearing:
# the tests in tests/ import typing.override and cannot run under 3.9 at all.
PY="${BASH_SOURCE[0]%/*}/../lib/py"
INSTALLED_PLIST="$HOME/Library/LaunchAgents/com.natemccoy.hanadocs-prioritize.plist"
SOURCE_PLIST="$HOME/.claude/scripts/prioritize/com.natemccoy.hanadocs-prioritize.plist"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/hanadocs-prioritize"
LAST_STATUS_FILE="$STATE_DIR/last-status"
EVENT_LOG="$STATE_DIR/events.log"
RUNNER_LOCK_FILE="$STATE_DIR/runner.lock"
RUNNER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/runner_lock.py"
WRITER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/writer_lock.py"
PENDING_FILE="$STATE_DIR/pending"
SUCCESS_SNAPSHOT="${XDG_CACHE_HOME:-$HOME/$([ "$(uname -s)" = Darwin ] && echo Library/Caches || echo .cache)}/hanadocs-prioritize/semantic-inputs.json"
DOMAIN="gui/$(id -u)"

if [[ -L "$INSTALLED_PLIST" ]]; then
    target="$(readlink "$INSTALLED_PLIST")"
    if [[ "$target" == "$SOURCE_PLIST" ]]; then
        echo "plist: installed (managed symlink)"
    else
        echo "plist: unexpected symlink -> $target"
    fi
elif [[ -e "$INSTALLED_PLIST" ]]; then
    echo "plist: installed (unmanaged file)"
else
    echo "plist: not installed"
fi

# launchd on the Mac, systemd on Linux -- same question, different service
# manager. Guarding on the binary rather than on uname keeps this working if
# either machine ever grows the other.
if command -v launchctl >/dev/null 2>&1; then
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
        echo "launchd: loaded"
    else
        echo "launchd: not loaded"
    fi
elif command -v systemctl >/dev/null 2>&1; then
    # `is-active` answers `inactive` for a unit that does not exist as readily as
    # for one that is merely stopped, and exits nonzero in both cases -- so the
    # old `|| echo unknown` fired on top of output that was already there and
    # emitted both words. Ask whether the unit is loaded first, which is what the
    # launchctl branch above asks; `systemctl cat` exits 1 when it is not.
    if systemctl --user cat hanadocs-prioritize.service >/dev/null 2>&1; then
        echo "systemd: $(systemctl --user is-active hanadocs-prioritize.service 2>/dev/null)"
    else
        echo "systemd: not loaded"
    fi
else
    echo "service manager: none recognized"
fi

if [[ -f "$LAST_STATUS_FILE" ]]; then
    echo "last status: $(<"$LAST_STATUS_FILE")"
else
    echo "last status: unavailable"
fi

if [[ -f "$SUCCESS_SNAPSHOT" ]]; then
    echo "snapshot: $SUCCESS_SNAPSHOT"
else
    echo "snapshot: no successful run recorded"
fi

if [[ -f "$RUNNER_LOCK_TOOL" ]]; then
    runner_state="$("$PY" "$RUNNER_LOCK_TOOL" status "$RUNNER_LOCK_FILE" 2>/dev/null)"
    echo "runner lock: $runner_state"
else
    echo "runner lock: status tool missing"
fi
if [[ -f "$WRITER_LOCK_TOOL" ]]; then
    writer_state="$("$PY" "$WRITER_LOCK_TOOL" --status 2>/dev/null)"
    echo "writer lock: $writer_state"
else
    echo "writer lock: status tool missing"
fi
if [[ -e "$PENDING_FILE" ]]; then
    echo "pending rerun: yes"
else
    echo "pending rerun: no"
fi

if [[ -f "$EVENT_LOG" ]]; then
    echo
    echo "Recent events:"
    tail -n 20 "$EVENT_LOG"
else
    echo "events: no watcher log yet"
fi

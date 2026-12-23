#!/usr/bin/env bash
# Build Hana in an item 143 test copy at the commit to promote.
# Start Hana on a test port, wait for BRP, then shut it down through BRP.
# Exit 0 only when every step passes.
#
# Usage: smoke_launch.sh [--scene <saved scene>] <test-copy> <sha> <log> [port]
#
# The app starts with XDG_CONFIG_HOME and HOME at a scratch directory, the way
# units launch Hana for screenshots, so it never reads or writes the user's
# live scene, keymap or window state. That also avoids the persisted-window-size
# OIT crash. Linux only: on macOS Hana's config path ignores XDG_CONFIG_HOME.
#
# With --scene, strip_scene.py removes cameras and the entire outermost assembly that owns each camera.
# It keeps other Screens, even those without Capture or Output members.
# It disconnects Screen Capture and Output members before switching them off and clearing their devices and targets.
# It removes Screen Capture and Output tools outside Screens with their descendants and cables.
# The scratch config receives the stripped scene and its toolbox.
# Without it, Hana boots the reset scene, which makes a Screen.
# A --scene run fails when the log shows a new Screen or dropped saved references.
set -euo pipefail

HANA_TEST_PURPOSE="${HANA_TEST_PURPOSE:-}"
HANA_TEST_OWNER="${HANA_TEST_OWNER:-${CODEX_THREAD_ID:-${CLAUDE_CODE_SESSION_ID:-}}}"
export HANA_TEST_PURPOSE HANA_TEST_OWNER

USAGE="Usage: smoke_launch.sh [--scene <saved scene>] <test-copy> <sha> <log> [port]"
SCENE=""
if [[ "${1:-}" == --scene ]]; then
    SCENE="${2:?$USAGE}"
    shift 2
fi
CHECKOUT="${1:?$USAGE}"
SHA="${2:?$USAGE}"
LOG="${3:?$USAGE}"
LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" && pwd)"
source "$LIB/conf.sh"
PORT="${4:-$(conf_value production smoke_port)}"
READY_SECONDS=$(conf_value production smoke_ready_seconds)
EXIT_SECONDS=$(conf_value production smoke_exit_seconds)
REFUSED_PORT=$(conf_value hana_shot refused_port)
CONNECT_SECONDS=$(conf_value production smoke_connect_seconds)
CALL_SECONDS=$(conf_value production smoke_call_seconds)
SIGNAL_GRACE_SECONDS=$(conf_value production smoke_signal_grace_seconds)
POLL_SECONDS=$(conf_value production smoke_poll_seconds)
HOST=$(conf_value hana_shot host)
CHECKOUT="$(cd "$CHECKOUT" && pwd)"

: >"$LOG"
# Log stamps are in the user's zone setting; the machine's zone when the setting cannot be read.
ZONE="$("$LIB/py" "$LIB/user_zone.py" 2>/dev/null)" || ZONE=
stamp() { if [[ -n "$ZONE" ]]; then TZ="$ZONE" date '+%H:%M:%S'; else date '+%H:%M:%S'; fi; }
log() { printf '%s %s\n' "$(stamp)" "$*" | tee -a "$LOG"; }
fail() { log "SMOKE FAILED: $*"; exit 1; }

[[ "$(uname -s)" == Linux ]] || fail "Linux only; Hana ignores XDG_CONFIG_HOME on $(uname -s)"
[[ "$PORT" != "$REFUSED_PORT" ]] || fail "$REFUSED_PORT is the user's live Hana"
STRIP_SCENE="$LIB/../hana_shot/strip_scene.py"
if [[ -n "$SCENE" ]]; then
    TOOLBOX="$(dirname "$SCENE")/toolbox.hana.ron"
    for file in "$SCENE" "$TOOLBOX" "$STRIP_SCENE"; do
        [[ -f "$file" ]] || fail "no file at $file"
    done
fi

# The build must be of exactly this sha; checked again after the run.
check_head() {
    local head
    head="$(git -C "$CHECKOUT" rev-parse HEAD)"
    [[ "$head" == "$(git -C "$CHECKOUT" rev-parse "$SHA^{commit}")" ]] || fail "$CHECKOUT is at $head, not $SHA"
    [[ -z "$(git -C "$CHECKOUT" status --porcelain --untracked-files=no)" ]] || fail "$CHECKOUT has tracked changes"
}
check_head

brp() {
    curl --fail --silent --show-error --connect-timeout "$CONNECT_SECONDS" --max-time "$CALL_SECONDS" \
        --header 'Content-Type: application/json' \
        --data "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$1\",\"params\":{}}" \
        "http://${HOST}:${PORT}/jsonrpc"
}
brp rpc.discover >/dev/null 2>&1 && fail "port $PORT already answers BRP"

# The smoke launch runs the binary it builds here, so its cargo calls name a local reason.
checkout_cargo() ( cd "$CHECKOUT" && BUILD_QUEUE_LOCAL_REASON="the smoke launch runs the binary it builds" \
    "$LIB/py" "$LIB/nix_env.py" exec /usr/bin/env cargo "$@" )

log "build: cargo build -p hana at $CHECKOUT ($SHA)"
checkout_cargo build --manifest-path "$CHECKOUT/Cargo.toml" -p hana --bin hana >>"$LOG" 2>&1 \
    || fail "cargo build -p hana"
TARGET_DIR="$(checkout_cargo metadata --no-deps --format-version 1 \
    --manifest-path "$CHECKOUT/Cargo.toml" 2>>"$LOG" | jq -r .target_directory)"
BIN="$TARGET_DIR/debug/hana"
[[ -x "$BIN" ]] || fail "no binary at $BIN"

[[ -n "${HANA_TEST_PURPOSE//[[:space:]]/}" ]] || { printf '%s\n' 'smoke_launch: set HANA_TEST_PURPOSE to the feature under test' >&2; exit 2; }

HANA_PID=""
cleanup() {
    if [[ -n "$HANA_PID" ]] && kill -0 "$HANA_PID" 2>/dev/null; then
        "$LIB/py" "$LIB/process_group.py" "$HANA_PID" TERM 2>/dev/null || true
        sleep "$SIGNAL_GRACE_SECONDS"
        "$LIB/py" "$LIB/process_group.py" "$HANA_PID" KILL 2>/dev/null || true
        wait "$HANA_PID" 2>/dev/null || true
    fi
    rm -rf "$SCRATCH"
}
SCRATCH="$(mktemp -d)"
trap cleanup EXIT
mkdir -p "$SCRATCH/xdg/Hana"
if [[ -n "$SCENE" ]]; then
    "$LIB/py" "$STRIP_SCENE" "$SCENE" "$SCRATCH/xdg/Hana/scene.hana.ron" >>"$LOG" 2>&1 || fail "strip_scene.py $SCENE"
    cp "$TOOLBOX" "$SCRATCH/xdg/Hana/toolbox.hana.ron" || fail "copy $TOOLBOX"
    log "scene: $SCENE with its toolbox, cameras removed and Screen Capture and Output disconnected"
fi

# setsid gives the app its own process group, so cleanup reaches every child.
# The binary runs directly, so BEVY_ASSET_ROOT replaces cargo's
# CARGO_MANIFEST_DIR for asset lookup.
log "launch: port $PORT, config $SCRATCH/xdg"
(
    cd "$CHECKOUT" && exec setsid "$LIB/py" "$LIB/nix_env.py" exec /usr/bin/env \
        HOME="$SCRATCH" XDG_CONFIG_HOME="$SCRATCH/xdg" BRP_EXTRAS_PORT="$PORT" \
        HANA_TEST_PURPOSE="$HANA_TEST_PURPOSE" HANA_TEST_OWNER="$HANA_TEST_OWNER" \
        BEVY_ASSET_ROOT="$CHECKOUT/crates/hana" RUST_BACKTRACE=1 "$BIN"
) >>"$LOG" 2>&1 &
HANA_PID=$!

deadline=$((SECONDS + READY_SECONDS))
until brp rpc.discover >/dev/null 2>&1; do
    kill -0 "$HANA_PID" 2>/dev/null || fail "hana exited before BRP answered"
    ((SECONDS < deadline)) || fail "BRP did not answer within ${READY_SECONDS}s"
    sleep "$POLL_SECONDS"
done
log "ready: BRP answered on port $PORT"

brp brp_extras/shutdown >>"$LOG" 2>&1 || fail "brp_extras/shutdown request"
deadline=$((SECONDS + EXIT_SECONDS))
while kill -0 "$HANA_PID" 2>/dev/null; do
    ((SECONDS < deadline)) || fail "hana still running ${EXIT_SECONDS}s after shutdown"
    sleep "$POLL_SECONDS"
done
status=0
wait "$HANA_PID" || status=$?
HANA_PID=""
((status == 0)) || fail "hana exited with status $status after shutdown"
log "shutdown: hana exited 0"
if [[ -n "$SCENE" ]]; then
    for line in 'Created Screen' SavedReferencesDropped; do
        ! grep -q -- "$line" "$LOG" || fail "the log shows '$line'"
    done
fi

check_head
log "SMOKE PASSED: $SHA"

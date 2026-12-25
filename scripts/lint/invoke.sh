#!/usr/bin/env bash
# invoke.sh — sourced library holding every cargo invocation policy: canonical
# flags, config/lint.conf gating, and macOS sandbox-failure detection.
# The lint CLI in this directory serves shell aliases, validate_ci.sh and
# pre_release_checks.sh. direct/verify.sh sources this file directly and adds
# only its per-package scope rules on top. Nothing
# outside this directory composes policy flags like -D warnings or the nextest
# profile.
#
# Callers own scope (--workspace vs -p <pkg>, target selection); this file
# owns how each tool always runs once scoped.
# invoke_clippy_fix applies fixes; fmt_cargo formats them before invoke_clippy
# judges the result. Worker verdict keys include this policy file.

[[ -n "${LINT_INVOKE_SOURCED:-}" ]] && return 0

BUILD_FOLDERS_SCRIPT="$(cd -- "${BASH_SOURCE[0]%/*}/../lib" && pwd)/build_folders.py"
# The Mac runs have no TMPDIR, so their run folder is in the target folder of the checkout.
LINT_TEMP_PARENT="${TMPDIR:-${CARGO_TARGET_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/target}}"
[[ "$LINT_TEMP_PARENT" == /* ]] || LINT_TEMP_PARENT="$PWD/$LINT_TEMP_PARENT"
if [[ ! -d "$LINT_TEMP_PARENT" ]]; then
    if [[ -n "${TMPDIR:-}" ]]; then
        # Later session commands use this inherited TMPDIR after this command exits.
        "${BUILD_FOLDERS_SCRIPT%/*}/py" "$BUILD_FOLDERS_SCRIPT" stable --path "$LINT_TEMP_PARENT" >/dev/null || return
    elif [[ "${1:-}" == --prepare-temp ]]; then
        # `stable` keeps two files beside its folder. They do not belong in a checkout.
        mkdir -p -- "$LINT_TEMP_PARENT" || return
    fi
fi
# verify.sh needs the temporary parent before it loads the environment.
[[ "${1:-}" == --prepare-temp ]] && return 0
LINT_INVOKE_SOURCED=1

# The folder of this run holds each log and sidecar. verify.sh sets it to its own folder.
LINT_RUN_DIR=""

# Claim the folder before the first step. The claim removes the folder of a stopped run.
lint_run_folder() {
    [[ -z "$LINT_RUN_DIR" ]] || return 0
    # The command substitution below has its own BASHPID. Bash 3.2 needs the PPID of a child shell.
    local owner="${BASHPID:-$(exec sh -c 'printf "%s\n" "$PPID"')}"
    LINT_RUN_DIR="$("${BUILD_FOLDERS_SCRIPT%/*}/py" "$BUILD_FOLDERS_SCRIPT" tool --tool lint-run \
        --parent "$LINT_TEMP_PARENT" --owner-pid "$owner")" || {
        LINT_RUN_DIR=""
        printf 'lint: cannot make the folder of the run in %s; step refused\n' "$LINT_TEMP_PARENT" >&2
        return 2
    }
}

# The caller that owns the folder runs this from its EXIT trap.
lint_remove_run_folder() {
    [[ -n "$LINT_RUN_DIR" ]] || return 0
    "${BUILD_FOLDERS_SCRIPT%/*}/py" "$BUILD_FOLDERS_SCRIPT" remove "$LINT_RUN_DIR" || true
    LINT_RUN_DIR=""
}

# The Mac runner names a file for the answer of the Mac cargo gate. The name leaves the environment here,
# so only a Cargo command of the step gets it, and the build log does not. The file starts with `ready`:
# a missing or unknown word never lets the runner repeat the step.
LINT_GATE_REPORT=${MAC_GATE_REPORT:-}
unset MAC_GATE_REPORT
[[ -z "$LINT_GATE_REPORT" ]] || { printf 'ready\n' > "$LINT_GATE_REPORT"; } 2>/dev/null || true

# Run a Cargo command of the step. The gate file then says if a command that the gate started ended with success.
with_gate_report() {
    if [[ -z "${LINT_GATE_REPORT:-}" ]]; then
        "$@"
        return
    fi
    local status=0 answer="" end=passed
    MAC_GATE_REPORT=$LINT_GATE_REPORT "$@" || status=$?
    (( status == 0 )) || end=failed
    IFS= read -r answer 2>/dev/null < "$LINT_GATE_REPORT" || true
    [[ "$answer" != started ]] || { printf '%s\n' "$end" > "$LINT_GATE_REPORT"; } 2>/dev/null || true
    return "$status"
}

source "${BASH_SOURCE[0]%/*}/../build_hold/override_guard.sh" || return 2
BUILD_HELPER_ROOT="$(build_helper_root "${BASH_SOURCE[0]}")" || return 2

# macOS sandboxes cannot nest. A dependency whose build script shells out to
# Swift Package Manager — apple-cf, apple-metal, screencapturekit, anything
# wrapping a macOS framework — makes SwiftPM call sandbox-exec, which fails
# inside the Claude Code sandbox. The panic names Swift and never names the
# sandbox, so it reads like a broken dependency and costs a round trip to
# diagnose. Name it here instead of leaving it to be rediscovered.
SANDBOX_SIGNATURE='sandbox_apply: Operation not permitted'

# Lint policy. Missing reader means every check runs — a caller must never be
# silently under-verified because a config script moved.
LINT_CONFIG_READER="${LINT_CONFIG_READER:-$BUILD_HELPER_ROOT/lint/lint_config.sh}"
if [[ -f "$LINT_CONFIG_READER" ]]; then
    # shellcheck source=/dev/null
    source "$LINT_CONFIG_READER"
else
    echo "invoke.sh: $LINT_CONFIG_READER not found — running every check; using build_oom_score_adj=500" >&2
    lint_config_enabled() { return 0; }
    lint_config_skip_notice() { :; }
fi
# Installed and stub readers may predate the numeric setting. Keep their
# existing behavior quietly, with the same safe kill-order fallback.
if declare -F lint_config_build_oom_score_adj >/dev/null; then
    lint_config_build_oom_score_adj BUILD_OOM_SCORE_ADJ
else
    BUILD_OOM_SCORE_ADJ=500
fi
if declare -F lint_config_clippy_fix_jobs >/dev/null; then
    lint_config_clippy_fix_jobs CLIPPY_FIX_JOBS
else
    CLIPPY_FIX_JOBS=8
fi

# Builds use natedev's machine-wide pool (/etc/nixos/modules/linux/jobserver.nix).
# Join the pool when the session does not name it. The Mac has no /dev/steve.
# Clippy fixes use private jobs because they leave shared tokens unused.
if [[ -z "${CARGO_MAKEFLAGS:-}" && -c /dev/steve && -r /dev/steve && -w /dev/steve ]]; then
    export CARGO_MAKEFLAGS="--jobserver-auth=fifo:/dev/steve"
fi
# The Cargo wrapper sets MOLD_JOBS=1 for builds in a FIFO pool.
# Export it here so that doc and clippy --fix keep the limit when they leave the pool.
if [[ "${CARGO_MAKEFLAGS:-}" == *--jobserver-auth=fifo:* ]]; then
    export MOLD_JOBS=1
fi

# The build log (~/.claude/scripts/buildlog): every step run() runs leaves one
# record — what ran, where, for whom, how long, its exit status, and from the
# tee'd output its build time, diagnostics and test results — in
# ~/.local/state/buildlog, which `buildlog query` answers SQL over.
#
# The hook adds one wait a build can see. buildlog_begin first has record.py
# print the tree key (treekey.py) of the files the step starts on, before the
# clock starts: 57 ms median per step on a hana worktree (natedev, 2026-10-02,
# load average 20 to 30; 15 ms starting python, 21 ms imports, 10 ms git). The
# recorder takes the key again after the step and records it only when the
# two agree, so a step during which the files changed has none; port-lint
# reuses a step by that key. Then buildlog_begin reads the clock
# (EPOCHREALTIME without a fork; perl on the Mac's bash 3.2); buildlog_end
# renames the log out of the way, since run() reuses its name for the next
# step, and runs record.py to read it. The step waits for the recorder, so no
# process reads the folder of the run after the run ends.
# The key goes to it in BUILDLOG_TREE_START, not as an argument: a shell that
# sourced an older copy of this file still calls record.py step with today's
# arguments.
# The recorder ignores SIGHUP from birth: a terminal can close as the last
# step ends (a pty wrapper, a closed pane), and the row must not be lost.
# On natedev buildlog_exec also runs the step in its own systemd scope, whose
# cgroup memory.peak and memory.pressure measure the step's peak memory and
# memory stalls. Peak memory includes page cache. The scope moves
# the step from the caller's scope (a terminal's, with its own OOM policy) to
# builds.slice. Per step, the scope costs about 8 ms (natedev, 2026-10-02); BUILDLOG_SCOPE=0 turns the scope off,
# BUILDLOG_OFF=1 the whole hook. Callers run with set -euo pipefail, so none
# of this may fail, print, or change a status: the begin and end calls sit
# behind `|| true`, and the step's status is the step's own.
#
# fd 3 carries the step's stderr past systemd-run, whose own complaints go to
# /dev/null. --expand-environment=no keeps the argv as given: by default
# systemd-run rewrites $VAR, ${VAR} and $$ in it, as ExecStart= would. The
# marker file is written inside the scope just before the step starts, so its
# absence afterwards proves the scope never ran the step (no user manager, a
# sandbox without its socket, a systemd older than 254 that rejects the
# option), and run() runs it plainly.
# The scope sets oom_score_adj from lint.conf, so earlyoom kills build steps before
# CI (100) and sessions (200), the largest first.
# The scope exports BUILDLOG_STEP_SCOPE, its cgroup folder. sccache runs each
# compiler in sccache.service with the client's environment, so memory_admit
# charges that compiler to the step that names its scope. sccache hashes CARGO_*
# variables and the variables that rustc dependency data names. No crate reads
# BUILDLOG_STEP_SCOPE, so the name keeps cache keys unchanged.
BUILDLOG_RECORD="$BUILD_HELPER_ROOT/buildlog/record.py"
BUILDLOG_SCOPE_SH='
exec 2>&3 3>&-
{ : > "$0"; } 2>/dev/null || exit 125
cgroup="/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)"
if [ "${BUILDLOG_DEFER_SCOPE_SIDECAR:-0}" = 1 ]; then
    export BUILDLOG_SCOPE_SIDECAR="$0.cgroup"
else
    printf "%s\n" "$cgroup" > "$0.cgroup"
fi
{ echo @BUILD_OOM_SCORE_ADJ@ > /proc/self/oom_score_adj; } 2>/dev/null || true
export BUILDLOG_STEP_SCOPE="$cgroup"
"$@"
s=$?
cat "$cgroup/cpu.stat" > "$0.cpu.stat" 2>/dev/null || true
cat "$cgroup/io.stat" > "$0.io.stat" 2>/dev/null || true
cat "$cgroup/memory.peak" "$cgroup/memory.pressure" > "$0" 2>/dev/null
exit $s'
BUILDLOG_SCOPE_SH="${BUILDLOG_SCOPE_SH//@BUILD_OOM_SCORE_ADJ@/$BUILD_OOM_SCORE_ADJ}"
# A unit gets only fds 0 to 2 (systemd-run --pipe), so its wrapper leaves stderr where it is.
BUILDLOG_UNIT_SH=${BUILDLOG_SCOPE_SH/'exec 2>&3 3>&-'/:}
source "$BUILD_HELPER_ROOT/lint/memory_gate.sh" || {
    printf 'invoke.sh: cannot load admission and hold checks; step refused\n' >&2
    return 2
}

# List 2681: a local lint grant names a transient unit. The step runs as that unit, so the queue
# reads the unit's argv and exit status from systemd, not a status that this shell reports. The unit
# gets this shell's folder and its exported variables (-E NAME imports the value). --pipe passes only
# fds 0 to 2, so the wrapper keeps stderr on fd 2. A signal to systemd-run does not stop the unit:
# the trap stops it and then ends this shell with the same signal. The queue removes the ended unit.
# The failed stop-post command keeps the ended unit loaded as failed, so the queue can read its exit.
# RemainAfterExit=yes keeps it too, but then the unit stays active and systemd-run --wait never returns.
# systemd-run then exits 1 for every step, so the shell reads the step status from the unit.
BUILDLOG_UNIT_KEEP='ExecStopPost=/bin/sh -c "exit 1"'
buildlog_exec_unit() {
    local unit=$BUILDLOG_STEP_UNIT name status=0 saved_traps
    local -a imports=()
    # env -0 works in every bash build; the bash of nix develop has no compgen. An exported function
    # (BASH_FUNC_name%%) is no variable name, so it stays out.
    while IFS= read -r -d '' name; do
        name=${name%%=*}
        [[ "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && imports+=(-E "$name")
    done < <(command env -0)
    saved_traps=$(trap -p INT TERM HUP)
    trap 'buildlog_stop_unit INT' INT
    trap 'buildlog_stop_unit TERM' TERM
    trap 'buildlog_stop_unit HUP' HUP
    BUILDLOG_RUNNING_UNIT=$unit
    systemd-run --user --pipe --wait --quiet --same-dir --expand-environment=no -p "$BUILDLOG_UNIT_KEEP" \
        --unit="$unit" --slice="${DETACHED_RUN_SLICE:-builds.slice}" "${imports[@]}" -- \
        /bin/sh -c "$BUILDLOG_UNIT_SH" "$BUILDLOG_PEAK" "$@" || status=$?
    BUILDLOG_RUNNING_UNIT=""
    trap - INT TERM HUP
    eval "$saved_traps"
    if [[ -e "$BUILDLOG_PEAK" ]]; then
        buildlog_unit_status "$unit" "$status"
        return
    fi
    # The unit never ran the step (no user manager): run it plainly; the queue then records no result.
    "$@"
}

# buildlog_unit_status UNIT FALLBACK: the main exit status of the ended unit, as systemd saw it.
buildlog_unit_status() {
    local line code="" main=""
    while IFS= read -r line; do
        case "$line" in
            ExecMainCode=*) code=${line#*=} ;;
            ExecMainStatus=*) main=${line#*=} ;;
        esac
    done < <(systemctl --user show -p ExecMainCode -p ExecMainStatus -- "$1" 2>/dev/null)
    case "$code" in
        1) return "$main" ;;
        2 | 3) return $((128 + main)) ;;
    esac
    return "$2"
}

buildlog_stop_unit() {
    systemctl --user stop -- "$BUILDLOG_RUNNING_UNIT" 2>/dev/null || true
    trap - INT TERM HUP
    kill -s "$1" "${BASHPID:-$$}"
}

buildlog_now() {
    if [[ -n "${EPOCHREALTIME:-}" ]]; then
        BUILDLOG_NOW="${EPOCHREALTIME/,/.}"
    elif [[ -x /usr/bin/perl ]]; then
        BUILDLOG_NOW="$(/usr/bin/perl -MTime::HiRes=time -e 'printf "%.6f", time' 2>/dev/null)"
    fi
    [[ -n "${BUILDLOG_NOW:-}" ]] || BUILDLOG_NOW="$(date +%s 2>/dev/null)"
}

buildlog_read_context() {
    local context known_folder="${BUILD_TARGET_DIR:-${BUILDLOG_TEST_TARGET_DIR:-}}"
    context="$(BUILDLOG_KNOWN_TARGET_DIR="$known_folder" "$BUILD_HELPER_ROOT/lib/py" "${BUILDLOG_RECORD%/*}/step_context.py" step-context ${1+"$@"} <<< "${GATE_METADATA:-}" 2>/dev/null)" || context=$'\n'
    BUILDLOG_TREE="${context%%$'\n'*}"
    BUILDLOG_TARGET_FOLDER="${context#*$'\n'}"
}

# buildlog_begin ARGV...
buildlog_begin() {
    BUILDLOG_START="" BUILDLOG_PEAK="" BUILDLOG_NOW="" BUILDLOG_TREE="" BUILDLOG_MEM_WAIT_S=0 BUILDLOG_TEST_PHASE_FILE="" BUILDLOG_TARGET_FOLDER=""
    BUILDLOG_STEP_ARGV=("$@")
    [[ "${BUILDLOG_OFF:-0}" != 1 && -f "$BUILDLOG_RECORD" ]] || return 0
    buildlog_read_context ${1+"$@"}
    buildlog_now
    BUILDLOG_START="${BUILDLOG_NOW:-}"
    if [[ "${OSTYPE:-}" == linux* && "${BUILDLOG_SCOPE:-1}" != 0 && -S "${XDG_RUNTIME_DIR:-/nonexistent}/systemd/private" \
          && -r /proc/self/cgroup ]] && command -v systemd-run >/dev/null 2>&1; then
        BUILDLOG_PEAK="$LINT_RUN_DIR/buildlog.$$.$RANDOM.peak"
    fi
}

buildlog_step_compiles() {
    local arg
    for arg in "$@"; do
        [[ "$arg" == */sweep.py ]] && return 1
    done
    [[ "${1:-}" == taplo ]] && return 1
    [[ "${1:-}" == cargo ]] || return 0
    shift
    if [[ "${1:-}" == +* ]]; then
        shift
    fi
    [[ "${1:-}" == fmt ]] && return 1
    return 0
}

buildlog_exec() {
    local BUILDLOG_RESERVED_STEP="${BUILDLOG_RESERVED_STEP:-}"
    if [[ -n "${BUILDLOG_MEM_RESERVATION:-}" ]]; then
        local socket_path="${ADMISSION_SOCKET:-}" step_directory
        if [[ -n "$socket_path" && "$socket_path" != /* ]] && step_directory=$(pwd -P); then
            socket_path="$step_directory/$socket_path"
        fi
        printf -v BUILDLOG_RESERVED_STEP '%s\t%s\t%s\t%s' "$BUILDLOG_MEM_RESERVATION" \
            "${BUILDLOG_MEM_RESERVATION%%-*}" "${BUILDLOG_MEM_MAX_PATH%/*}" "$socket_path"
        export BUILDLOG_RESERVED_STEP
    fi
    if [[ -z "${BUILDLOG_PEAK:-}" ]]; then
        "$@"
        return
    fi
    if [[ -n "${BUILDLOG_STEP_UNIT:-}" ]]; then
        buildlog_exec_unit "$@"
        return
    fi
    local status=0
    systemd-run --user --scope --quiet --collect --expand-environment=no \
        --slice="${DETACHED_RUN_SLICE:-builds.slice}" -- \
        /bin/sh -c "$BUILDLOG_SCOPE_SH" "$BUILDLOG_PEAK" "$@" 3>&2 2>/dev/null
    status=$?
    if [[ -e "$BUILDLOG_PEAK" ]]; then
        return $status
    fi
    "$@"
}

close_verify_exit_stderr() {
    if [[ ${VERIFY_EXIT_STDERR_FD:-} =~ ^[1-9][0-9]+$ ]]; then
        eval "exec $VERIFY_EXIT_STDERR_FD>&-"
    fi
    unset VERIFY_EXIT_STDERR_FD
}

buildlog_write_step() {
    BUILDLOG_TARGET_FOLDER="${BUILDLOG_TARGET_FOLDER:-}" BUILDLOG_TEST_PHASE_FILE="${BUILDLOG_TEST_PHASE_FILE:-}" \
        BUILDLOG_TREE_START="${BUILDLOG_TREE:-}" BUILDLOG_MEM_WAIT_S="${BUILDLOG_MEM_WAIT_S:-0}" \
        "$BUILD_HELPER_ROOT/lib/py" "$BUILDLOG_RECORD" step "$@" </dev/null >/dev/null 2>&1
}

# buildlog_end STATUS LOG TTY ARGV...
buildlog_end() {
    [[ -n "${BUILDLOG_START:-}" ]] || return 0
    local status=$1 log=$2 tty=$3 held=""
    shift 3
    BUILDLOG_NOW=""
    buildlog_now
    if [[ -n "$log" && -f "$log" ]]; then
        held="$LINT_RUN_DIR/buildlog.$$.$RANDOM$RANDOM.log"
        mv -f "$log" "$held" 2>/dev/null || held=""
    fi
    (
        trap '' HUP
        buildlog_write_step "$status" "$BUILDLOG_START" "${BUILDLOG_NOW:-}" "$tty" "$held" "${BUILDLOG_PEAK:-}" ${1+"$@"}
    )
    BUILDLOG_START="" BUILDLOG_TREE="" BUILDLOG_TEST_PHASE_FILE=""
    return 0
}

# EOF on the stop pipe ends the sampler. A timeout starts the next tick.
buildlog_wait_sample_tick() {
    local status=0
    IFS= read -r -t 1 _ || status=$?
    (( status > 128 ))
}

buildlog_sample_anon() {
    local sidecar=$1 maximum=$2 parent=${3:-$$} scope="" line anon shmem use peak=0
    local temporary="$maximum.tmp.${BASHPID:-$$}"
    local near_peak="${maximum%.max}.wave" last_near_peak_at=0 sampled_at peak_published
    local near_peak_temporary="$near_peak.tmp.${BASHPID:-$$}"
    local phase_file=${4:-} sampling_context=${5:-} phase_context="" phase_started=null phase_peak=null
    local phase_temporary="$phase_file.tmp.${BASHPID:-$$}" membership pid executable
    local proc=${BUILDLOG_PROC:-/proc} nextest=0 test_flag
    local progress_log="${sidecar%.cgroup}.progress.log" log_read=0 log_size
    if [[ ${OSTYPE:-} == linux* && ${6:-} == cargo && ${7:-} == nextest && ${8:-} == run ]]; then
        nextest=1
    fi
    local executables=()
    if [[ -n "$phase_file" && -n "$sampling_context" ]]; then
        phase_context=$(buildlog_memory_python "$BUILDLOG_RECORD" test-phase-context "$sampling_context" "${@:6}") || phase_context=""
        if [[ "$phase_context" == \{*\} ]]; then
            if printf '{"test_phase_peak_bytes":null,"test_phase_started_at":null,%s\n' "${phase_context#\{}" > "$phase_temporary"; then
                mv -f "$phase_temporary" "$phase_file" || true
            fi
        else
            phase_file=""
        fi
    else
        phase_file=""
    fi
    while :; do
        kill -0 "$parent" 2>/dev/null || return
        if [[ -r "$sidecar" ]]; then
            IFS= read -r scope < "$sidecar" || true
            if [[ -n "$scope" && -r "$scope/memory.stat" ]]; then
                anon=""
                shmem=""
                while IFS= read -r line; do
                    if [[ "$line" == 'anon '* ]]; then
                        anon=${line#anon }
                    elif [[ "$line" == 'shmem '* ]]; then
                        shmem=${line#shmem }
                    fi
                done < "$scope/memory.stat"
                if [[ "$anon" =~ ^[0-9]+$ && "$shmem" =~ ^[0-9]+$ ]]; then
                    use=$((10#$anon + 10#$shmem))
                    sampled_at=$(date +%s)
                    if [[ -n "$phase_file" ]]; then
                        if [[ "$phase_started" == null ]]; then
                            # memory.stat is hierarchical: one reading includes every
                            # parallel test, even when a child uses a nested cgroup.
                            executables=()
                            while IFS= read -r membership; do
                                while IFS= read -r pid; do
                                    [[ "$pid" =~ ^[0-9]+$ ]] || continue
                                    if (( nextest )); then
                                        # Nextest uses --exact to run a test. Listing also opens the test binary.
                                        if ! {
                                            IFS= read -r -d '' executable &&
                                                IFS= read -r -d '' test_flag && [[ "$test_flag" == --exact ]]
                                        } 2>/dev/null < "$proc/$pid/cmdline"; then
                                            continue
                                        fi
                                        # Cargo's new layout puts test binaries in each unit's out directory.
                                        if [[ "$executable" =~ /build/[^/]+/[[:xdigit:]]{16}/out/[^/]+-[[:xdigit:]]{16}$ ]]; then
                                            phase_started=$sampled_at
                                            break 2
                                        fi
                                    fi
                                    executables+=("$proc/$pid/exe")
                                done < "$membership"
                            done < <(find "$scope" -name cgroup.procs -type f 2>/dev/null)
                            if [[ "$phase_started" == null ]] && (( ${#executables[@]} )); then
                                # One readlink process per tick, rather than one per
                                # compiler in a wide compilation before tests begin.
                                while IFS= read -r executable; do
                                    if [[ "$executable" =~ /deps/[^/]+$ ]]; then
                                        phase_started=$sampled_at
                                        break
                                    fi
                                done < <(readlink "${executables[@]}" 2>/dev/null)
                            fi
                            # A short run can start and end its tests between two ticks; its log still says so.
                            if [[ "$phase_started" == null ]] && (( nextest )) \
                                && log_size=$(stat -L -c %s -- "$progress_log" 2>/dev/null) && (( log_size > log_read )); then
                                # Read the new bytes again from 256 bytes back, for a line split across two ticks.
                                if grep -qaE $'Starting([[:space:]]|\e\\[[0-9;]*m)+[0-9]+([[:space:]]|\e\\[[0-9;]*m)+tests?' \
                                    < <(tail -c +$(( log_read > 256 ? log_read - 255 : 1 )) -- "$progress_log" 2>/dev/null); then
                                    phase_started=$sampled_at
                                fi
                                log_read=$log_size
                            fi
                            # nextest_tokens.py wrote its width before the tests started.
                            if [[ "$phase_started" != null && -n "${LINT_NEXTEST_WIDTH_FILE:-}" ]]; then
                                buildlog_token_phase_context "$sampling_context" "${@:6}"
                            fi
                        fi
                        if [[ "$phase_started" != null ]]; then
                            if [[ "$phase_peak" == null ]] || (( use > phase_peak )); then
                                if printf '{"test_phase_peak_bytes":%s,"test_phase_started_at":%s,%s\n' \
                                    "$use" "$phase_started" "${phase_context#\{}" > "$phase_temporary" \
                                    && mv -f "$phase_temporary" "$phase_file"; then
                                    phase_peak=$use
                                else
                                    rm -f "$phase_temporary" || true
                                fi
                            fi
                        fi
                    fi
                    peak_published=0
                    if (( use > peak )); then
                        if printf '%s\n' "$use" > "$temporary" && mv -f "$temporary" "$maximum"; then
                            peak=$use
                            peak_published=1
                        else
                            rm -f "$temporary" || true
                        fi
                    fi
                    if (( peak_published || (use * 2 >= peak && sampled_at - last_near_peak_at >= 60) )); then
                        # Pair the time with the published peak; an old pair cannot decay a new peak.
                        if printf '%s %s\n' "$peak" "$sampled_at" > "$near_peak_temporary" && mv -f "$near_peak_temporary" "$near_peak"; then
                            last_near_peak_at=$sampled_at
                        else
                            rm -f "$near_peak_temporary" || true
                        fi
                    fi
                fi
            fi
        fi
        buildlog_wait_sample_tick || return 0
    done
}

# Recompute the test-phase context at the width the token holder took.
buildlog_token_phase_context() {
    local sampling_context=$1 threads="" context
    shift
    [[ -s "$LINT_NEXTEST_WIDTH_FILE" ]] && IFS= read -r threads < "$LINT_NEXTEST_WIDTH_FILE" || return 0
    [[ "$threads" =~ ^[1-9][0-9]*$ ]] || return 0
    context=$(buildlog_memory_python "$BUILDLOG_RECORD" test-phase-context "$sampling_context" \
        "${@:1:4}" "$threads" "${@:6}") || return 0
    [[ "$context" != \{*\} ]] || phase_context=$context
}

buildlog_finish_memory() {
    local status=$1 sampler_pid=$2 sampler_input=$3
    if [[ "$sampler_input" =~ ^[0123456789]+$ ]]; then
        eval "exec $sampler_input>&-"
    fi
    if [[ -n "$sampler_pid" ]]; then
        wait "$sampler_pid" 2>/dev/null || true
    fi
    buildlog_release_memory "$status"
    if [[ -n "${BUILDLOG_PEAK:-}" ]]; then
        rm -f "$BUILDLOG_PEAK.cgroup" || true
    fi
}

# run() returns this when LINT_QUEUE_LEAVE_HOOK (memory_gate.sh) ended the
# memory wait or natedev's hold wait: the step never started, holds no reservation, leaves no build
# log row, and BUILDLOG_MEM_WAIT_S
# keeps the time it waited. run_nextest passes it through. 75 is EX_TEMPFAIL;
# neither cargo nor nextest exits with it.
LINT_LEFT_QUEUE_STATUS=75

buildlog_retry_unstarted_step() {
    BUILDLOG_RETRY_STEP=0
}

without_progress_frames() {
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        printf '%s\n' "${line##*$'\r'}"
    done
}

buildlog_exec_with_progress() {
    # Keep the original command for placement and logs. Only the admitted copy
    # runs the helper, with the environment prefix from invoke_doc.
    if [[ "${1:-}" == env && "${9:-}" == cargo && "${10:-}" == doc ]]; then
        set -- "${@:1:8}" "$BUILD_HELPER_ROOT/lib/py" "$BUILD_HELPER_ROOT/lint/doc_index.py" "${@:9}"
    fi
    CARGO_TERM_PROGRESS_WHEN=always \
        CARGO_TERM_PROGRESS_WIDTH=${CARGO_TERM_PROGRESS_WIDTH:-${COLUMNS:-80}} \
        buildlog_exec "$@"
}

buildlog_prepare_step_attempt() {
    buildlog_check_nested_step || return $?
    if [[ -n "${BUILDLOG_CHECK_FAILED_FILE:-}" && -f "$BUILDLOG_CHECK_FAILED_FILE" ]]; then
        build_check_stop 2 'a prior admission or hold check failed'
        return 2
    fi
    if [[ "${1:-}" == cargo && "${2:-}" == nextest && "${3:-}" == run ]]; then
        lint_dev_shell_path || return $?
    fi
    printf '+ %s\n' "$*"
    if buildlog_step_compiles "$@"; then
        if [[ -n "${BUILDLOG_SELECTED_LOCAL_GRANT:-}" ]]; then
            local hold_status=0
            build_hold_check_local || hold_status=$?
            if (( hold_status != 0 )); then
                source "$BUILDLOG_SELECTED_LOCAL_GRANT" || return $?
                BUILDLOG_MEM_PRELAUNCH_REASON="local hold changed before execution"
                buildlog_release_memory "$hold_status"
                if (( hold_status == 10 )); then return "$LINT_LEFT_QUEUE_STATUS"; fi
                return "$hold_status"
            fi
        else
            attempt_resume=initial_hold
            build_hold_wait_local || return $?
            attempt_resume=""
        fi
    fi
    return 0
}

buildlog_admit_step_attempt() {
    buildlog_step_compiles "$@" || return 0
    while :; do
        if [[ "$attempt_resume" == admission_hold ]]; then
            if (( attempt_wait_status != 0 )); then
                BUILDLOG_MEM_WAIT_S=$attempt_memory_wait
                if (( attempt_wait_status == LINT_LEFT_QUEUE_STATUS )); then
                    BUILDLOG_START="" BUILDLOG_TREE=""
                fi
                return "$attempt_wait_status"
            fi
            attempt_resume=""
        fi
        if [[ "$attempt_resume" != memory ]]; then
            attempt_resume=memory
            buildlog_wait_for_memory "$@" || attempt_wait_status=$?
        fi
        attempt_resume=""
        if (( attempt_wait_status != 0 )); then
            buildlog_release_memory "$attempt_wait_status"
            return "$attempt_wait_status"
        fi
        attempt_memory_wait=$(( attempt_memory_wait + BUILDLOG_MEM_WAIT_S ))
        if [[ "$BUILDLOG_MEM_OUTCOME" == LeftQueue ]]; then
            buildlog_release_memory 0
            BUILDLOG_MEM_WAIT_S=$attempt_memory_wait BUILDLOG_START="" BUILDLOG_TREE=""
            return "$LINT_LEFT_QUEUE_STATUS"
        fi
        if [[ "$BUILDLOG_MEM_OUTCOME" != Granted ]]; then
            buildlog_release_memory 2
            build_check_stop 2 'memory admission check did not allow the step'
            return 2
        fi
        if build_hold_check_local; then
            BUILDLOG_MEM_WAIT_S=$attempt_memory_wait
            return 0
        else
            attempt_status=$?
        fi
        if [[ -n "${BUILDLOG_PLACEMENT_FILE:-}" ]]; then
            BUILDLOG_MEM_PRELAUNCH_REASON="local hold changed before execution"
            buildlog_release_memory 0
            return "$LINT_LEFT_QUEUE_STATUS"
        fi
        buildlog_release_memory 0
        if [[ "$attempt_status" != 10 ]]; then
            BUILDLOG_MEM_WAIT_S=$attempt_memory_wait
            return "$attempt_status"
        fi
        attempt_resume=admission_hold
        build_hold_wait_local || attempt_wait_status=$?
    done
}

buildlog_execute_step_attempt() {
    local sampler_pid="" sampler_input="" parent_pid="${BASHPID:-$(exec sh -c 'printf "%s\n" "$PPID"')}"
    local -a BUILDLOG_SAMPLER=()
    local BUILDLOG_SAMPLER_PID
    local holder=() LINT_NEXTEST_WIDTH_FILE=""
    if [[ -n "${LINT_NEXTEST_POOL:-}" && "${1:-}" == cargo && "${2:-}" == nextest && "${3:-}" == run
          && "${4:-}" == --test-threads ]]; then
        LINT_NEXTEST_WIDTH_FILE="$LINT_RUN_DIR/nextest_tokens.$$.$RANDOM.width"
        holder=("$BUILDLOG_MEM_PY" "$LINT_TEST_TOKENS_SCRIPT" --pool "$LINT_NEXTEST_POOL"
                --width-file "$LINT_NEXTEST_WIDTH_FILE" --reservation "${BUILDLOG_MEM_RESERVATION:-}" --)
    elif [[ "${1:-}" == cargo && "${2:-}" == nextest && "${3:-}" == run ]]; then
        nextest_thread_report "$@"
    fi
    local LINT_PREBUILD_PREFIX=()
    if [[ "${1:-}" == cargo && "${2:-}" == nextest && "${3:-}" == run ]]; then lint_prebuild_prefix; fi
    if [[ -n "${BUILDLOG_MEM_RESERVATION:-}" && -n "${BUILDLOG_PEAK:-}" ]]; then
        BUILDLOG_TEST_PHASE_FILE="$BUILDLOG_PEAK.test-phase.json"
        coproc BUILDLOG_SAMPLER {
            [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
            buildlog_sample_anon "$BUILDLOG_PEAK.cgroup" "$BUILDLOG_MEM_MAX_PATH" "$parent_pid" \
                "$BUILDLOG_TEST_PHASE_FILE" "$BUILDLOG_MEM_SAMPLING_CONTEXT" "$@"
        } >/dev/null
        sampler_pid=$! sampler_input=${BUILDLOG_SAMPLER[1]:-}
    fi
    if [[ -n "${BUILDLOG_START:-}" ]]; then
        buildlog_now
        BUILDLOG_START="${BUILDLOG_NOW:-}"
    fi
    # A terminal on the other end means a human is watching, so run straight
    # through and keep the colors. The tee below is what costs them: cargo and
    # mend see a pipe, not a terminal, and drop their ANSI. It buys only the sandbox
    # detection underneath, which can fire only inside Claude Code, where
    # stdout is never a terminal.
    if [[ -t 1 ]]; then
        attempt_tty=1
        set +e
        with_gate_report buildlog_exec_with_progress ${LINT_PREBUILD_PREFIX[@]+"${LINT_PREBUILD_PREFIX[@]}"} \
            ${holder[@]+"${holder[@]}"} "$@"
        attempt_status=$?
    else
        # $RANDOM too: a background sweep's run() shares this shell's $$.
        attempt_log="$LINT_RUN_DIR/lint_invoke.$$.$RANDOM.log"
        if [[ -n "${BUILDLOG_PEAK:-}" ]]; then
            ln -sf -- "$attempt_log" "$BUILDLOG_PEAK.progress.log"
        fi
        # Keep output streaming for heartbeat_watch.sh and the watching worker.
        set +e
        with_gate_report buildlog_exec_with_progress ${LINT_PREBUILD_PREFIX[@]+"${LINT_PREBUILD_PREFIX[@]}"} \
            ${holder[@]+"${holder[@]}"} "$@" 2>&1 | tee -a "$attempt_log" | without_progress_frames
        attempt_status=${PIPESTATUS[0]}
    fi
    set -e
    if [[ -n "$LINT_NEXTEST_WIDTH_FILE" ]]; then
        nextest_token_width "$LINT_NEXTEST_WIDTH_FILE"
        [[ -z "$LINT_NEXTEST_TOKEN_WIDTH" ]] || set -- "${@:1:4}" "$LINT_NEXTEST_TOKEN_WIDTH" "${@:6}"
    fi
    buildlog_finish_memory "$attempt_status" "$sampler_pid" "$sampler_input"
    if [[ -n "${BUILDLOG_PEAK:-}" ]]; then
        rm -f -- "$BUILDLOG_PEAK.progress.log"
    fi
    attempt_argv=("$@")
}

# Save only the attempt's local state. The caller saves the callback state.
buildlog_save_step_attempt() {
    local attempt_retry_step=$BUILDLOG_RETRY_STEP
    declare -p attempt_resume attempt_argv PATH attempt_memory_wait attempt_status attempt_log attempt_tty attempt_retry_step
}

run_step_attempt() {
    lint_run_folder || return $?
    # Keep the dev shell's PATH local to the attempt.
    local PATH=$PATH attempt_resume="" attempt_wait_status=0 attempt_memory_wait=0
    local attempt_status=0 attempt_log="" attempt_tty=0
    local -a attempt_argv=("$@")
    if [[ -n "${buildlog_attempt_file:-}" ]]; then
        local attempt_retry_step=0
        source "$buildlog_attempt_file" || return $?
        buildlog_attempt_file=""
        attempt_wait_status=$buildlog_attempt_result
        BUILDLOG_RETRY_STEP=$attempt_retry_step
        set -- "${attempt_argv[@]}"
    fi
    case "$attempt_resume" in
        "") buildlog_prepare_step_attempt "$@" || return $? ;;
        initial_hold) (( attempt_wait_status == 0 )) || return "$attempt_wait_status" ;;
        memory|admission_hold|retry) ;;
        *) return 2 ;;
    esac
    if [[ -z "$attempt_resume" || "$attempt_resume" == initial_hold ]]; then
        attempt_resume=""
        if [[ "${BUILDLOG_PLACEMENT_PREPARED:-0}" != 1 ]]; then
            buildlog_begin "$@" || true
        fi
        BUILDLOG_PLACEMENT_PREPARED=0
    fi
    if [[ "$attempt_resume" != retry ]]; then
        buildlog_admit_step_attempt "$@" || return $?
        buildlog_execute_step_attempt "$@"
        set -- "${attempt_argv[@]}"
        attempt_resume=retry
        buildlog_retry_unstarted_step "$@" || attempt_wait_status=$?
    fi
    if (( attempt_wait_status != 0 )); then
        [[ -z "$attempt_log" ]] || rm -f "$attempt_log"
        return "$attempt_wait_status"
    fi
    if [[ "$BUILDLOG_RETRY_STEP" == 1 ]]; then
        [[ -z "${BUILDLOG_PEAK:-}" ]] || rm -f "$BUILDLOG_PEAK"
        [[ -z "$attempt_log" ]] || rm -f "$attempt_log"
        return 0
    fi
    if [[ -n "$attempt_log" && $attempt_status -ne 0 ]] && grep -q "$SANDBOX_SIGNATURE" "$attempt_log"; then
        buildlog_end "$attempt_status" "$attempt_log" 0 "$@" || true
        rm -f "$attempt_log"
        cat >&2 <<'EOF'

THIS IS A SANDBOX FAILURE, NOT A TEST FAILURE.

A dependency build script shells out to Swift Package Manager, which sandboxes
itself with sandbox-exec. macOS sandboxes cannot nest, so the call fails and the
build script panics naming Swift.

Re-run this exact command with the sandbox disabled — in Claude Code, pass
dangerouslyDisableSandbox: true on the Bash call.

Do not report this as a finding. Do not pin, patch, or change the dependency it
names. Nothing in settings.json fixes it: excludedCommands decides whether an
unsandboxed run needs approval, not whether it runs unsandboxed.
EOF
        exit 3
    fi
    buildlog_end "$attempt_status" "$attempt_log" "$attempt_tty" "$@" || true
    [[ -z "$attempt_log" ]] || rm -f "$attempt_log"
    sweep_after_step "$@" || true
    return "$attempt_status"
}

run_once() {
    local BUILDLOG_RETRY_STEP=0 status=0
    while :; do
        run_step_attempt "$@" || status=$?
        if (( status != 0 )) || [[ "$BUILDLOG_RETRY_STEP" != 1 ]]; then
            return "$status"
        fi
        BUILDLOG_RETRY_STEP=0
    done
}

# Resume an attempt from the caller's private file. Pass the original command for retries.
buildlog_resume_step_attempt() {
    local buildlog_attempt_file=$1 buildlog_attempt_result=$2
    shift 2
    run_once "$@"
}

run() {
    run_once "$@"
}

# Every step, failed or not, leaves its workspace's target swept (sweep.py,
# which also holds natedev's disk floor). The sweep runs in the background, so
# no step waits for it, at most once every SWEEP_EVERY_S per working directory:
# it takes cargo's locks while it scans, a few seconds, and a build starting
# then waits for it.
SWEEP_EVERY_S=300

sweep_after_step() {
    [[ "${LINT_SKIP_SWEEP:-}" == 1 ]] && return 0
    local arg now last=0 parent name=lint-sweep dir stamp
    for arg in "$@"; do
        [[ "$arg" == */sweep.py ]] && return 0
    done
    parent="${XDG_RUNTIME_DIR:-$LINT_TEMP_PARENT}"
    dir="$parent/$name"
    stamp="$dir/${PWD//\//%}"
    now="${EPOCHSECONDS:-$(date +%s)}"
    [[ -r "$stamp" ]] && read -r last < "$stamp"
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( now - last >= SWEEP_EVERY_S )) || return 0
    if [[ ! -d "$dir" ]]; then
        # Later lint processes reuse the sweep time stored in this folder.
        "${BUILD_FOLDERS_SCRIPT%/*}/py" "$BUILD_FOLDERS_SCRIPT" stable \
            --parent "$parent" --name "$name" >/dev/null || return 0
    fi
    printf '%s\n' "$now" > "$stamp" || return 0
    # Cargo locks protect the sweep. It must not take the board token.
    # Its removal lines go to the journal, where read_sweep_journal and the
    # floor alert find them: this sweep can hold floor.lock while the
    # disk-floor service run skips. The pipeline keeps no fd of the caller.
    # When systemd-cat cannot reach the journal (a sandbox), cat reads the
    # rest, so the sweep never stops on a broken pipe in a removal.
    (
        trap '' HUP
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        local fd
        local -a copy_lease_fds=()
        IFS=, read -r -a copy_lease_fds <<< "${COPIES_COMMAND_LEASE_FDS:-},${COPIES_MIRROR_LEASE_FDS:-}"
        for fd in ${copy_lease_fds[@]+"${copy_lease_fds[@]}"} \
            "${DOC_COPY_LEASE_FD:-}" "${NUMBERED_COPY_LOCK_FD:-}" "${COPIES_STEP_SOURCE_LOCK_FD:-}"; do
            if [[ "$fd" =~ ^([3-9]|[1-9][0-9]+)$ ]]; then
                eval "exec $fd>&-"
            fi
        done
        unset COPIES_COMMAND_LEASE_FDS COPIES_MIRROR_LEASE_FDS
        unset DOC_COPY_LEASE_FD NUMBERED_COPY_LOCK_FD COPIES_STEP_SOURCE_LOCK_FD
        # A gate forces its checks, not this background sweep: sweep=off stops it.
        # An assignment, not unset: unset can uncover an exported value below a call prefix.
        LINT_CONFIG_FORCE=0
        if [[ "${RUN_LOG_STDERR:-}" == 76 ]]; then exec 76>&-; fi
        local pin="" pin_identity=""
        local -a cleanup_python=()
        if [[ -n "${VERIFY_SCRIPT_PIN:-}" && "$BUILD_HELPER_ROOT" == "$VERIFY_SCRIPT_PIN/scripts" ]]; then
            pin="$VERIFY_SCRIPT_PIN"
            cleanup_python=("$BASH" "$pin/scripts/lib/py")
            pin_identity="${VERIFY_SCRIPT_PIN_IDENTITY:-}"
            if [[ -z "$pin_identity" ]]; then
                pin_identity="$("${cleanup_python[@]}" -c \
                    'import os, sys; info = os.lstat(sys.argv[1]); print(f"{info.st_dev}:{info.st_ino}")' "$pin")" || exit 2
            fi
            exec 75<"$pin/.sweep-lock" || exit 2
            flock -s 75 || exit 2
        fi
        TOKEN_HELD=0
        run() { run_once "$@"; }
        (
            local sweep_pid="" previous_job=${!:-}
            if [[ -n "$pin" ]]; then
                # Put the sweep and the journal reader in one process group.
                set -m
                stop_pin_sweep() {
                    local child="${sweep_pid:-${!:-}}"
                    trap '' INT TERM HUP
                    if [[ -n "$child" && "$child" != "$previous_job" ]]; then
                        "$BASH" "$pin/scripts/lib/py" "$pin/scripts/lib/process_group.py" "$child" "$1" 2>/dev/null || true
                        wait "$child" || true
                    fi
                    exit "$2"
                }
                trap '
                    trap "" INT TERM HUP
                    exec 75<&-
                    # Verify leaves this marker when the sweep holds the copy.
                    if [[ -f "$pin/.removing" ]]; then
                        "${cleanup_python[@]}" "$pin/scripts/lib/build_folders.py" \
                            remove-verify-pin "$pin" 0 "$pin_identity" --phase sweep || true
                    fi
                ' EXIT
                trap 'stop_pin_sweep INT 130' INT
                trap 'stop_pin_sweep TERM 143' TERM
                trap 'stop_pin_sweep HUP 129' HUP
            fi
            (
                set +m
                if [[ -n "$pin" ]]; then trap - HUP; fi
                # The sweep can outlive the run, so it has its own folder.
                LINT_RUN_DIR="" LINT_TEMP_PARENT="$dir"
                lint_run_folder || exit
                trap lint_remove_run_folder EXIT
                if command -v systemd-cat >/dev/null 2>&1; then
                    invoke_sweep 2>&1 | { systemd-cat -t lint-sweep || cat; }
                else
                    invoke_sweep
                fi
            ) &
            sweep_pid=$!
            wait "$sweep_pid" || true
        ) </dev/null >/dev/null 2>&1 &
    )
}

# A failed version check prints its first error line, so a refusal such as the
# Mac cargo gate's names its own cause instead of a missing nextest.
require_nextest() {
    local error
    if ! error=$(
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        with_gate_report cargo nextest --version 2>&1 >/dev/null
    ); then
        echo "cargo nextest is required${error:+: ${error%%$'\n'*}}" >&2
        exit 2
    fi
}

# Use the logical or physical core count for the nextest width.
LINT_TEST_WIDTH=logical

nextest_physical_cores() {
    [[ "${LINT_PHYSICAL_CORES+x}" == x ]] && return 0
    LINT_PHYSICAL_CORES=""

    local sysfs_root="${1:-/sys/devices/system/cpu}"
    local topology package core pair seen="" count=0 value=""
    case "$OSTYPE" in
        linux*)
            for topology in "$sysfs_root"/cpu[0-9]*/topology; do
                [[ -r "$topology/physical_package_id" && -r "$topology/core_id" ]] || continue
                IFS= read -r package < "$topology/physical_package_id" 2>/dev/null || continue
                IFS= read -r core < "$topology/core_id" 2>/dev/null || continue
                pair=":$package:$core:"
                case "$seen" in
                    *"$pair"*) continue ;;
                esac
                seen="$seen$pair"
                (( count += 1 ))
            done
            value="$count"
            ;;
        darwin*)
            value="$(sysctl -n hw.physicalcpu 2>/dev/null)" || value=""
            ;;
    esac
    [[ "$value" =~ ^[1-9][0-9]*$ ]] && LINT_PHYSICAL_CORES="$value"
    return 0
}

nextest_logical_cores() {
    [[ "${LINT_LOGICAL_CORES+x}" == x ]] && return 0
    LINT_LOGICAL_CORES=""

    local value=""
    value="$(getconf _NPROCESSORS_ONLN 2>/dev/null)" || value=""
    [[ "$value" =~ ^[1-9][0-9]*$ ]] && LINT_LOGICAL_CORES="$value"
    return 0
}

# On a host whose CARGO_MAKEFLAGS names a jobserver pool (natedev's
# /dev/steve), a test run holds one pool token for each test thread, so test
# threads and compile jobs share the one CPU pool. run_once runs the step
# through nextest_tokens.py, inside the step's scope: it builds with --no-run
# while it holds no test token, takes the tokens, and runs the tests at one
# thread for each token. It writes that width to LINT_NEXTEST_WIDTH_FILE, and
# run_once records the step at that width.
# A host without a pool runs at the selected width.
LINT_TEST_BUDGET_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/nextest_budget.py"
LINT_TEST_TOKENS_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/nextest_tokens.py"

# Set LINT_NEXTEST_POOL to the pool CARGO_MAKEFLAGS names, or to empty.
nextest_token_pool() {
    LINT_NEXTEST_POOL=""
    local pattern='(^|[[:space:]])--jobserver-auth=fifo:([^[:space:]]+)' pool
    [[ "${CARGO_MAKEFLAGS:-}" =~ $pattern ]] || return 0
    pool="${BASH_REMATCH[2]}"
    if [[ ( -c "$pool" || -p "$pool" ) && -r "$pool" && -w "$pool" ]]; then
        LINT_NEXTEST_POOL=$pool
    fi
    return 0
}

# Set LINT_NEXTEST_TOKEN_WIDTH to the width nextest_tokens.py wrote, or to
# empty when the run ended before it took its tokens. The file goes.
nextest_token_width() {
    LINT_NEXTEST_TOKEN_WIDTH=""
    [[ -s "$1" ]] && IFS= read -r LINT_NEXTEST_TOKEN_WIDTH < "$1" || true
    rm -f -- "$1"
    [[ "$LINT_NEXTEST_TOKEN_WIDTH" =~ ^[1-9][0-9]*$ ]] || LINT_NEXTEST_TOKEN_WIDTH=""
}

# Print the test threads and the load for a run that holds no tokens.
nextest_thread_report() {
    buildlog_memory_python "$LINT_TEST_BUDGET_SCRIPT" report "$@"
}

# A workspace can declare artifacts that its tests need, under
# workspace.metadata.dev.prebuild in its root Cargo.toml. prebuild.py goes in
# front of the nextest command and its token holder, so the artifacts build
# inside the step's own admission, on the host that runs the tests. LINT_WORKSPACE_MANIFEST names the
# root manifest; without it, lint runs from the workspace root. A line that
# holds the word "prebuild" adds the prefix, unless the word is after a "#" with
# no quote before it (a comment). The check never misses a declaration in any
# TOML form. The word in a value or another table starts Python once, which
# reads no declaration and runs the tests unchanged. The shell reads the
# manifest with no fork, so a manifest without the word starts no process.
LINT_PREBUILD_SCRIPT="${BUILD_FOLDERS_SCRIPT%/*}/../lint/prebuild.py"
lint_prebuild_prefix() {
    local manifest=${LINT_WORKSPACE_MANIFEST:-$PWD/Cargo.toml} line before
    LINT_PREBUILD_PREFIX=()
    [[ -f "$manifest" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" == *prebuild* ]] || continue
        before=${line%%#*}
        if [[ "$before" == *prebuild* || "$before" == *[\"\']* ]]; then
            LINT_PREBUILD_PREFIX=("${BUILD_FOLDERS_SCRIPT%/*}/py" "$LINT_PREBUILD_SCRIPT" --manifest "$manifest" --)
            return 0
        fi
    done < "$manifest"
}

# Use the current workspace shell when it supplies the test programs.
# Otherwise, add the workspace shell's cached program folders after the host tools.
lint_dev_shell_path() {
    local root=${LINT_WORKSPACE_MANIFEST:-$PWD/Cargo.toml} folders lib=${BUILD_FOLDERS_SCRIPT%/*}
    root=${root%/*}
    [[ -f "$root/flake.nix" ]] || return 0
    if [[ -n "${IN_NIX_SHELL:-}" ]] &&
            "$lib/py" -S -c 'import sys; from scripts.lib.nix_env import inherited_flake_shell; sys.exit(not inherited_flake_shell(sys.argv[1]))' "$root"; then
        return 0
    fi
    folders=$("$lib/py" "$lib/dev_shell.py" path --root "$root") || return 1
    [[ -z "$folders" ]] || PATH="$PATH:$folders"
}

run_nextest() {
    if [[ "${LINT_QUEUE_PLACEMENT:-0}" != 1 ]]; then
        require_nextest
        lint_run_folder || return $?
        build_hold_wait_local || return $?
    fi

    local arg width="" LINT_NEXTEST_POOL=""
    if [[ "${NEXTEST_TEST_THREADS+x}" != x ]]; then
        for arg in "$@"; do
            case "$arg" in
                --)
                    break
                    ;;
                --test-threads|--test-threads=*|--jobs|--jobs=*|-j|-j*)
                    run cargo nextest run "$@"
                    return
                    ;;
            esac
        done

        case "$LINT_TEST_WIDTH" in
            physical)
                nextest_physical_cores
                width="${LINT_PHYSICAL_CORES:-}"
                ;;
            logical)
                nextest_logical_cores
                width="${LINT_LOGICAL_CORES:-}"
                ;;
        esac
        if [[ -n "$width" ]]; then
            nextest_token_pool
            run cargo nextest run --test-threads "$width" "$@"
            return
        fi
    fi
    run cargo nextest run "$@"
}

# The rustfmt configuration in these workspaces uses nightly-only options.
# Formatting with stable could accept output that nightly rejects, so it is an
# error here.
fmt_cargo() {
    if ! lint_config_enabled fmt; then
        lint_config_skip_notice fmt "cargo +nightly fmt $*"
        return 0
    fi
    local version_file="${VERIFY_LINT_RUSTFMT_VERSION_FILE:-}"
    if [[ -n "$version_file" ]]; then
        if [[ ! -f "$version_file" ]]; then
            (
                [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                cargo +nightly fmt --version
            ) > "$version_file" 2>/dev/null || : > "$version_file"
        fi
        if [[ ! -s "$version_file" ]]; then
            echo "cargo +nightly fmt is required" >&2
            exit 2
        fi
    elif ! (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        cargo +nightly fmt --version
    ) >/dev/null 2>&1; then
        echo "cargo +nightly fmt is required" >&2
        exit 2
    fi
    run cargo +nightly fmt "$@"
}

# Clippy with warnings denied. Callers pass full cargo scope args (--workspace
# --all-targets, -p <pkg> --lib --bins --tests, --target <triple>, ...) and,
# after `--`, extra clippy lints appended after the always-on -D warnings.
# bash 3.2 with set -u rejects "${arr[@]}" on an empty array, hence the
# ${arr[@]+...} expansions.
invoke_clippy() {
    if ! lint_config_enabled clippy; then
        lint_config_skip_notice clippy "cargo clippy $*"
        return 0
    fi
    local -a cargo_args=() clippy_args=()
    local seen_sep=0 fixing=0 arg
    for arg in "$@"; do
        if [[ "$arg" == "--" && $seen_sep -eq 0 ]]; then
            seen_sep=1
            continue
        fi
        if [[ $seen_sep -eq 0 ]]; then
            cargo_args+=("$arg")
            [[ "$arg" != --fix ]] || fixing=1
        else
            clippy_args+=("$arg")
        fi
    done
    if [[ $fixing -eq 1 ]]; then
        run env -u CARGO_MAKEFLAGS -u MAKEFLAGS -u MFLAGS \
            cargo clippy --jobs "$CLIPPY_FIX_JOBS" ${cargo_args[@]+"${cargo_args[@]}"} -- -D warnings \
            ${clippy_args[@]+"${clippy_args[@]}"}
    else
        run cargo clippy ${cargo_args[@]+"${cargo_args[@]}"} -- -D warnings \
            ${clippy_args[@]+"${clippy_args[@]}"}
    fi
}

# Use the same scope, lint arguments, gating, and run wrapper as judgment.
invoke_clippy_fix() {
    invoke_clippy --fix --allow-dirty --allow-staged --allow-no-vcs "$@"
}

invoke_mend() {
    if ! lint_config_enabled mend; then
        lint_config_skip_notice mend "cargo mend --workspace"
        return 0
    fi
    # RUSTC_WRAPPER cleared: a compiler cache replays cached output instead of
    # running rustc, which suppresses the diagnostics mend analyzes
    # The caller sets the scope. The lint CLI resolves its scope before this
    # call. Keep the caller's flags so targeted runs stay within that scope.
    run env RUSTC_WRAPPER= cargo mend --all-targets "$@"
}

# Scope and features come from the caller, like mend and clippy. Both used to
# be fixed here. Standalone lint doc can select members and honors doc=off.
# verify.sh doc checks the workspace before each Cargo checkpoint and ignores
# that switch. The push gate (validate_ci.sh) also checks the workspace and
# passes --all-features for full feature coverage.
#
# At most LINT_DOC_JOBS (default 8) processes at once, for every caller. cargo
# defaults to one per core and starts one rustdoc per member at 1 to 5 GB each:
# overlapping workspace runs had 32 going (34 GB) when natedev ran out of memory
# on 2026-09-30. The cap also paces any dependency compile inside the same run.
# cargo ignores --jobs once it joins a shared pool (natedev's, above), and the
# pool alone would allow 32 again, so the doc run leaves it for a private 8.
# LINT_-prefixed like the sweep knobs below.
invoke_doc() {
    if ! lint_config_enabled doc; then
        lint_config_skip_notice doc "cargo doc $*"
        return 0
    fi
    run env -u CARGO_MAKEFLAGS -u MAKEFLAGS -u MFLAGS RUSTDOCFLAGS="-D warnings" \
        cargo doc --no-deps --jobs "${LINT_DOC_JOBS:-8}" "$@"
}

# Keep a project's target directory under a size budget after cargo-port's
# per-save lint run, so the cache stays warm without growing without limit.
# Runs from the project root (cargo-port's cwd) and never resolves package
# scope: size is a property of the target directory, not of which members
# changed. sweep.py holds the policy (least recently used build units and
# incremental dirs go first, cargo's build locks taken without waiting) and
# the measurements behind it. The budget is sweep_budget_gib.<repo> or
# sweep_budget_gib in config/lint.conf (24 GiB, hana 96), which
# LINT_SWEEP_BUDGET_GIB overrides; the other knob is LINT_SWEEP_DOC_INDEX_MIB (default 250, the doc/ cross-crate index past
# which the whole doc tree goes, because rustdoc's peak memory tracks that
# index rather than the crate it documents). Both are LINT_-prefixed on
# purpose: sccache hashes every CARGO_* variable into its cache key.
# --dry-run reports what would go and removes nothing.
invoke_sweep() {
    if ! lint_config_enabled sweep; then
        lint_config_skip_notice sweep "lint sweep"
        return 0
    fi
    run "$BUILD_HELPER_ROOT/lib/py" "$BUILD_HELPER_ROOT/lint/sweep.py" "$@"
}

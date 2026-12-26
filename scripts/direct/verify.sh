#!/usr/bin/env bash
# verify.sh runs the shared Cargo commands for people and workers.
#
# Usage:
#   verify <command> [<package>] [flags]
#   verify test,lint,doc [<package>] [--gpu-tests only|none]
#   verify check + lint + test <package> + doc
#
# A verb list accepts test, lint, and doc once each, in any order.
# Give one package or omit it for the workspace.
# A lone + separates check, test, lint, and doc steps unless it is a flag value.
# Each step has its own package and flags. Verify checks all arguments first.
# On Linux, both lists share one run identity. The first failure ends the list.
# No flag names a machine. Only a producer's permission pins a run to a machine.
#
# Commands:
#   check [<package>]      check every workspace target, test code included
#   test [<package>[,<package>...]]  run package or workspace tests
#   lint [<package>]       repair and format code; check TOML and run Clippy
#   doc [<package>]        document the staged workspace; deny warnings
#   example [<package>]    run Clippy on examples on an eligible target
#   build [<package>]      build binaries on an eligible target; print paths
#   final [<package>]      check workspace targets; run tests on natedev
#   help <command>       show details for one command
#
# Flags:
#   --test <name>        test: select one integration target
#   --name <name>        example: select one example
#   --check              lint: report findings without repairs
#   --saved              final: read a saved workspace pass
#   --tree <tree>        final --saved: select a tree
#   --filter <name>      test: select names; repeat to select more names
#   --gpu-tests only|none  test, final: select Hana GPU tests or all other tests
#   --run-ignored only   test: run only ignored tests, with optional filters
#   --features <list>    check, test, doc, build: enable Cargo features
#   --no-cache           test, lint: ignore saved results
#   --replace <run number>  Take the place of a waiting run. Repeat for each run.
#   --attached           build: stay in the foreground; never detach
#   --linux-only         build: the output must be Linux
#   --item LNNNN        name the List item for all steps
#   --env <name>         Mac pin: forward a variable; repeat for more
#   --fetch <folder>     Mac pin: retrieve one ignored folder from the Mac
#   --session-dir <dir>  use a worker session; put this before the command
# End usage.
#
# Help check:
# Usage: verify check [<package>] [--keep-going] [--features <list>]
#
# Check every workspace target without producing executables: libraries,
# binaries, tests, examples and benches.
# A named package must exist. Cargo resolves features for the whole workspace.
# --keep-going continues after a crate fails.
# Names without a slash in --features belong to the named package.
# Without a package, pass feature names unchanged.
# Add workspace.metadata.dev.features to the requested features.
# Try eligible targets in config/build_targets.conf order.
# A producer's pin moves movable steps to one target.
# Always run this check; do not reuse a saved result.
# End help.
#
# Help test:
# Usage: verify test [<package>[,<package>...]] [--test <name>] [flags]
#
# Single package: verify test [<package>] [--test <name>]
# Separate package names with commas. Omit names for the workspace.
# One nextest call runs all named packages.
# For several packages, use package/feature and omit --test.
# The nextest Summary line gives the total for all selected packages.
# Try eligible targets in config/build_targets.conf order.
# The default order is Mac, natedev, then AWS.
# A busy or unavailable Mac allows natedev to run the tests.
# A test that requires Linux does not run on the Mac.
# A waiting local test can retry on the Mac.
#
# --test <name> runs one integration test target.
# Repeat --filter <name> to select tests that contain any named text.
# --gpu-tests only selects Hana GPU tests and uses only GPU targets.
# --gpu-tests none selects all other tests.
# The GPU selection also applies to any name, target, or ignored-test selection.
# --run-ignored only selects ignored tests; with no package, all packages.
# Do not combine an integration test target with --filter.
# --features <list> enables features for the package.
# Also add workspace.metadata.dev.features.
# Cargo builds the package's test targets and workspace libraries as needed.
# A full package run refuses examples that contain tests or set test = true.
#
# A producer's Mac pin waits for the Mac without a local fallback.
# With a Mac pin, repeat --env NAME to forward named environment variables.
# --fetch <folder> retrieves one ignored folder from the Mac.
# A producer's natedev pin runs on natedev.
# A producer's pin to another target waits for that target without a fallback.
# With a hana-gpu pin, --outside-daily-limit "<nate's words>" puts the run
# outside daily_limit_usd.
#
# A manual run without a worker session always runs the tests.
# UNIT_RUN_DIR, UNIT_SESSION_DIR or --session-dir enables saved results.
# In that session, reuse a pass only when the tree and inputs still match.
# Filtered runs have separate results. Failed tests always run again.
# A run that a signal or a hold stop ends saves no pass.
# Test keys include configured result variables and each --env value.
# Tests use fixed terminal values from direct.conf on every target.
# workspace.metadata.dev.claude_checkout names a variable that gets a ~/.claude
# checkout for the tests of its listed packages, at the commit of verify.sh.
# --no-cache ignores saved results. A pin to a named target also ignores them.
# A run with no answer from the build queue does the same.
# End help.
#
# Help lint:
# Usage: verify lint [<package>] [--check]
#
# Run mend repairs, nightly rustfmt, Taplo, then Clippy judgment.
# Mend and Clippy cover the workspace. Clippy checks all targets and features.
# Deny Clippy warnings. A clean judgment needs no Clippy repairs.
# Status 101 permits Clippy repairs unless a kill or a hold prevents repairs.
# Format after repairs, then judge again.
# config/lint.conf selects mend, rustfmt and Clippy. Taplo always runs.
#
# Format the named package and members that differ from HEAD.
# No package formats all members.
# --check reports findings without applying fixes.
# With no change in a tracked file at the start, lint fails if it changes one.
# In a list of commands, the start is before the first command.
# The last lines name each changed file. Commit the repaired files.
# With a change in a tracked file, lint judges the repaired files.
# Tree writes stay on natedev under every routing flag.
# Judgment uses the configured target order, or the pinned target.
#
# A manual run without a worker session always runs lint.
# UNIT_RUN_DIR, UNIT_SESSION_DIR or --session-dir enables saved results.
# In that session, reuse a pass or failure when the tree and inputs match.
# A workspace lint pass also answers each package.
# A package lint result answers only that package.
# Do not save a result if edits change the tree after judgment.
# Do not save a result from a run that a signal or a hold stop ends.
# --no-cache ignores saved results.
# End help.
#
# Help doc:
# Usage: verify doc [<package>] [--features <list>]
#
# Document the staged workspace with rustdoc. Deny warnings.
# `copies.py hold` locks a standing checkout under the configured copies root.
# Fill that checkout from the staged index. Exclude unstaged and untracked files.
# Keep the real index unchanged.
# Always run rustdoc, even with doc=off in config/lint.conf.
# Try eligible targets in config/build_targets.conf order.
# A producer's pin moves movable steps to one target.
# A named package owns feature names without a slash.
# Also add workspace.metadata.dev.features.
#
# A Rust checkpoint requires a pass for its exact staged tree.
# Save a pass under ~/.local/state/verify/doc_pass/<tree>.json.
# A changed staged tree records no pass. Keep records across worker sessions.
# Remove records older than 14 days when writing a record.
# End help.
#
# Help example:
# Usage: verify example [<package>] [--name <name>]
#
# Run Clippy on examples on the first eligible target. Deny warnings.
# A producer's pin moves movable steps to one target.
# Without --name, check all examples in the selection.
# Enable the example's required features for the named package.
# Cargo resolves features for the whole workspace.
# config/lint.conf can disable Clippy. Do not reuse a saved result.
# Examples contain no tests. Use test for unit and integration tests.
# End help.
#
# Help build:
# Usage: verify build [<package>] [--bin <name> | --example <name>]
#                     [--release] [--features <list>] [--attached] [--linux-only]
#
# Build binaries on an eligible target. A producer's pin moves the step.
# --linux-only: the output must be Linux. The queue picks a Linux machine.
# --bin selects one binary. --example selects one example.
# Enable the example's required features when building an example.
# --release selects the release profile.
# Names without a slash in --features belong to the named package.
# Without a package, pass feature names unchanged.
# For a debug build, also add workspace.metadata.dev.features.
# Cargo resolves features for the whole workspace.
# Print local executables as binary: <path>.
# Print remote executables as binary: <target>:<path>.
# A Codex worker's call detaches and sends these lines as a message later.
# --attached keeps the call in the foreground, so its caller reads them inline.
# Always build; do not reuse a saved result.
# End help.
#
# Help final:
# Usage: verify final [<package>] [--saved] [--tree <tree>]
#
# Check all workspace targets, then run selected tests with nextest on natedev.
# Add workspace.metadata.dev.features to both steps.
# --gpu-tests only selects Hana GPU tests and uses only GPU targets for nextest.
# --gpu-tests none selects all other tests.
# Both modes keep the check step and save passes by test selection.
# Check examples, but do not link them in nextest.
# Refuse examples that contain tests or set test = true.
# Run the full check and tests every time. Do not run lint or formatting.
# The unit director uses this command for the final workspace gate.
# A clean, unchanged workspace gets a saved pass when both steps succeed.
# A named package runs its tests and saves no pass.
# A producer's pin moves both steps and saves no pass.
# A pinned final still requires a clean tree.
# --saved reads a saved workspace pass; --tree selects its tree.
# Return 0 for a matching pass, or 1 when the pass is absent or differs.
# Save it under ~/.local/state/verify/final_pass/<tree>.json.
# VERIFY_STATE_DIR changes the state folder.
# Remove records older than 14 days when writing a record.
# End help.
#
# Help example-test:
# Usage: verify example-test
#
# This command was removed. Examples contain no tests.
# Use verify test [<package>[,<package>...]] for unit and integration tests.
# End help.
#
# Help help:
# Usage: verify help <command>
#
# Print details for one command without starting verification.
# -h and --help print short usage and return 0.
# No arguments print short usage to stderr and return 2.
# A missing or unknown help command prints short usage to stderr and returns 2.
# End help.
#
# Shared invocation policy lives in scripts/lint/invoke.sh.
# This script adds command scope, routing, records and worker session rules.
# Work Orders specify the command and flags for workers.
# Workspace feature resolution avoids separate dependency builds per package.
# Test and lint keys exclude session files because the call writes there.
# Test keys cover package inputs. Lint keys include tool and policy versions.
# Keys include arguments, rustc -vV, lint.conf, verify.sh and invoke.sh.
# Plain lint has one key. Its record name adds the package, or --all for the workspace.
# A workspace pass answers each package. A failure of mend, Taplo or Clippy has no
# package in its record name, so it answers each plain lint.
# Each other lint record answers only the same call.
# Keys also include the RUST*, CARGO_* and NEXTEST_* environment variables.
# Test keys also include the result environment selected in direct.conf.
# Fixed terminal values replace caller values locally and on remote targets.
# New result inputs and --env values do not change the build key.
# Lint keys include tool versions and the cargo-mend content hash.
# Filter keys sort names and remove duplicate names.
# Do not cache usage errors, sandbox failures or killed runs.
# Do not cache lint failures if the last repair and format pass changed files.
# Lint records use the tree left by repairs and formatting for judgment.
# With no change in a tracked file at the start, a run that changes one saves nothing.
# Session cleanup removes cached results. The build log keeps call records.
# Saved time excludes Cargo build time because unchanged inputs need no build.
# Call records include time, repository, worktree, branch, commit and call id.
# Steps use the same call id. /verify_saved reports the saved time.
# Status 77 means edits changed the tree during judgment.
# Status 76 means a newer call replaced this call in the token queue.
# Exit 2 means a usage error, missing tooling or a Mac-only refusal.
# Exit 3 means a sandbox failure. Other statuses come from the tool.

if [[ -n "${WAIT_RESUME:-}" ]]; then
    # Record the first stop before Verify restores its state.
    trap 'resume_signal=${resume_signal:-INT}' INT
    trap 'resume_signal=${resume_signal:-TERM}' TERM
    trap 'resume_signal=${resume_signal:-HUP}' HUP
    resume_end=${WAIT_END:-}
    if [[ "$resume_end" != stopped\ * && -n "${resume_signal:-}" ]]; then
        resume_end="stopped $resume_signal"
    fi
fi
set -euo pipefail

verify_wait_owner_start() {
    local pid=$1 expected=${2:-} row start
    if [[ "$OSTYPE" == darwin* ]]; then
        row=$(LC_ALL=C TZ=UTC ps -p "$pid" -o lstart= -o stat=) || return $?
        local identity='^[[:space:]]*([A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4})[[:space:]]+([A-Za-z][A-Za-z0-9+<>-]*)[[:space:]]*$'
        [[ "$row" =~ $identity && "${BASH_REMATCH[2]}" != Z* ]] || return 1
        start=${BASH_REMATCH[1]}
    else
        local -a fields
        IFS= read -r row < "${VERIFY_PROC_ROOT:-/proc}/$pid/stat" || return $?
        [[ "$row" == *') '* ]] || return 1
        IFS=' ' read -r -a fields <<< "${row##*) }"
        [[ "${fields[0]:-}" == [RSDTtKWPI] && "${fields[19]:-}" =~ ^[0-9]+$ ]] || return 1
        start=${fields[19]}
    fi
    if [[ -n "$expected" ]]; then [[ "$start" == "$expected" ]]; else printf '%s\n' "$start"; fi
}

if [[ -n "${WAIT_RESUME:-}" ]]; then
    resume_file=$WAIT_RESUME
    unset WAIT_RESUME
    if [[ ! -f "$resume_file" || ! -O "$resume_file" || -L "$resume_file" ]] || ! {
        IFS= read -r resume_owner && IFS= read -r resume_start
    } < "$resume_file" || [[ "$resume_owner" != "verify_wait_owner=$$" ]] ||
        ! current_start=$(verify_wait_owner_start "$$" 2>/dev/null) ||
        [[ -z "$current_start" || "$resume_start" != "# verify_wait_start=$current_start" ]]; then
        printf 'verify.sh: cannot read the wait state for process %s\n' "$$" >&2
        exit 2
    fi
    unset WAIT_END
    source "$resume_file"
    continue_verify_wait "$resume_file" "$resume_end"
fi

VERIFY_ENTRY_SCRIPT=${BASH_SOURCE[0]}
VERIFY_ENTRY_ARGS=("$@")
VERIFY_WAIT_RESTORING=0

usage() {
    sed -n '/^# Usage:$/,/^# End usage\./{
        /^# End usage\./d
        s/^# \{0,1\}//
        p
    }' "${BASH_SOURCE[0]}" >&"${1:-2}"
}

command_help() {
    sed -n "/^# Help $1:/,/^# End help\./{
        /^# Help /d
        /^# End help\./d
        s/^# \{0,1\}//
        p
    }" "${BASH_SOURCE[0]}"
}

# List 2602: a producer's permission pins this run; the queue answers once for each verify call.
# MACHINE_PIN: machine, producer and reason, separated by tabs, or nothing. Only the queue sets it.
# MACHINE_PIN_NO_ANSWER: why the queue gave no answer, or nothing. It is not the same as no permission (List 6487).
MACHINE_PIN="" MACHINE_PIN_NO_ANSWER="" MACHINE_PIN_READ=0
read_machine_pin() {
    if (( MACHINE_PIN_READ )); then return 0; fi
    local answer status=0
    answer=$("$VERIFY_START_DIR/../lib/py" "$VERIFY_START_DIR/../build_queue/machine_pin_client.py" 2>/dev/null) || status=$?
    case "$status" in
        0) MACHINE_PIN=$answer ;;
        75) MACHINE_PIN_NO_ANSWER=$answer ;;
        *) MACHINE_PIN_NO_ANSWER="no answer from the build queue: the question ended with exit $status" ;;
    esac
    MACHINE_PIN_READ=1
}

# Stop a run whose option needs a permission, when the queue did not say if the run has one.
require_machine_pin_answer() {
    if [[ -z "${MACHINE_PIN_NO_ANSWER:-}" ]]; then return 0; fi
    printf 'verify.sh: %s. %s its answer about a machine permission. Start the run again.\n' "$MACHINE_PIN_NO_ANSWER" "$1" >&2
    exit 2
}

# Say one time in each step that the queue gave no answer and the run continues.
report_missing_machine_pin_answer() {
    if [[ -z "$MACHINE_PIN_NO_ANSWER" ]]; then return 0; fi
    printf 'verify.sh: %s. The run continues without saved results.\n' "$MACHINE_PIN_NO_ANSWER" >&2
}

# Set the run's machine from the producer's permission.
apply_machine_pin() {
    read_machine_pin
    [[ -n "$MACHINE_PIN" ]] || return 0
    local machine producer words
    IFS=$'\t' read -r machine producer words <<< "$MACHINE_PIN"
    case "$machine" in
        mac) MAC_ONLY=1 MAC_REASON="producer $producer: $words" ;;
        natedev) LOCAL_ONLY=1 LOCAL_REASON="producer $producer: $words" ;;
        *) PINNED_TARGET=$machine ;;
    esac
}

# Remove routing flags before constructing command words and records.
parse_routing_arguments() {
    NO_CACHE=0
    LOCAL_ONLY=0
    LOCAL_REASON=""
    MAC_ONLY=0
    MAC_REASON=""
    MAC_ENV_NAMES=()
    VERIFY_MAC_ENVIRONMENT=()
    MAC_FETCH=""
    MAC_FETCH_GIVEN=0
    PINNED_TARGET=""
    LOCAL_FACT=""
    GPU_RUN_FLAGS=()
    ARGS=()
    while [[ $# -gt 0 ]]; do
        if ! verify_option_takes_value "$1"; then
            case "$1" in
                --no-cache)
                    NO_CACHE=1
                    ;;
                --attached)
                    # The detach step reads this flag before this parser runs.
                    if [[ "$CMD" != build ]]; then
                        echo 'verify.sh: --attached is a build flag: verify.sh build <package> --attached.' >&2
                        exit 2
                    fi
                    ;;
                --linux-only)
                    # L2602 part a (producer, section 4a): the worker states the Linux output fact; the queue picks the machine.
                    if [[ "$CMD" != build ]]; then
                        echo 'verify.sh: --linux-only is a build flag: verify.sh build <package> --linux-only.' >&2
                        exit 2
                    fi
                    LOCAL_FACT=linux-only
                    ;;
                *)
                    ARGS+=("$1")
                    ;;
            esac
            shift
            continue
        fi
        case "$1" in
            --gpu-tests) ;;
            --target|--mac|--local)
                # List 2602 (nate, Dec 9): no caller names a machine; a producer's permission pins the run.
                printf 'verify.sh: %s refused: You may not ask for a machine; only a producer can authorize a named machine.\n' "$1" >&2
                exit 2
                ;;
            --outside-daily-limit)
                if [[ $# -lt 2 || "${2:-}" =~ ^[[:space:]]*$ || "${2:-}" == --* ]]; then
                    printf 'verify.sh: %s needs a value.\n' "$1" >&2
                    exit 2
                fi
                GPU_RUN_FLAGS+=("$1" "$2")
                ;;
            --env)
                name=${2:-}
                if [[ ! "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
                    printf 'verify.sh: --env %s: not a variable name.\n' "$name" >&2
                    exit 2
                fi
                MAC_ENV_NAMES+=("$name")
                ;;
            --fetch)
                if [[ "$MAC_FETCH_GIVEN" == 1 ]]; then
                    echo 'verify.sh: --fetch is given twice; name one folder.' >&2
                    exit 2
                fi
                if [[ $# -lt 2 || -z "${2:-}" || "${2:-}" == --* ]]; then
                    echo 'verify.sh: --fetch needs a folder relative to the repository root, such as target/shots.' >&2
                    exit 2
                fi
                MAC_FETCH_GIVEN=1 MAC_FETCH=${2%/}
                ;;
            *)
                ARGS+=("$1")
                shift
                continue
                ;;
        esac
        shift 2
    done
    apply_machine_pin
    if [[ "$MAC_ONLY" == 0 && ( ${#MAC_ENV_NAMES[@]} -gt 0 || "$MAC_FETCH_GIVEN" == 1 ) ]]; then
        require_machine_pin_answer '--env and --fetch need'
        echo 'verify.sh: --env and --fetch need a run that a producer pinned to the Mac (admission_client.py allow-machine).' >&2
        exit 2
    fi
    for name in ${MAC_ENV_NAMES[@]+"${MAC_ENV_NAMES[@]}"}; do
        case "$name" in
            PATH|HOME|MACOSX_DEPLOYMENT_TARGET|RUSTFLAGS|RUSTDOCFLAGS|COPIES_MIRROR_LEASE_FDS|BUILDLOG_*|LINT_*|CARGO_*|RUSTC*|NEXTEST_*|DYLD_*|MAC_TEST_*|VERIFY_*)
                printf 'verify.sh: --env %s: the runner sets it, or it changes what Cargo builds; it is not forwarded.\n' "$name" >&2
                exit 2 ;;
        esac
        VERIFY_ENV_FOUND=0
        for VERIFY_ENV_ENTRY in ${VERIFY_CALL_ENVIRONMENT[@]+"${VERIFY_CALL_ENVIRONMENT[@]}"}; do
            if [[ "${VERIFY_ENV_ENTRY%%=*}" == "$name" ]]; then
                VERIFY_MAC_ENVIRONMENT+=("$VERIFY_ENV_ENTRY")
                VERIFY_ENV_FOUND=1
                break
            fi
        done
        if [[ "$VERIFY_ENV_FOUND" == 0 ]]; then
            printf 'verify.sh: --env %s: not set here; set it on the call (NAME=value verify.sh …).\n' "$name" >&2
            exit 2
        fi
    done
    if [[ "$MAC_FETCH_GIVEN" == 1 ]]; then
        if [[ ! "$MAC_FETCH" =~ ^[A-Za-z0-9._/-]+$ || "$MAC_FETCH" == /* || "$MAC_FETCH" == -* \
              || "/$MAC_FETCH/" == *//* || "/$MAC_FETCH/" == */./* || "/$MAC_FETCH/" == */../* ]]; then
            printf 'verify.sh: --fetch %s: not a plain relative folder.\n' "$MAC_FETCH" >&2
            exit 2
        fi
        # Git refuses a path below a symbolic link, so ask it about the outermost link.
        # The runner puts the files in its own state folder and never writes through the link.
        local fetch_root ignored_path fetch_parent
        fetch_root=$(git rev-parse --show-toplevel) || exit $?
        ignored_path=$MAC_FETCH/ fetch_parent=$MAC_FETCH
        while :; do
            if [[ -L "$fetch_root/$fetch_parent" ]]; then ignored_path=$fetch_parent; fi
            [[ "$fetch_parent" == */* ]] || break
            fetch_parent=${fetch_parent%/*}
        done
        if ! git -C "$fetch_root" check-ignore -q -- "$ignored_path"; then
            printf 'verify.sh: --fetch %s: git does not ignore it; name a folder the tests write, such as one under target/.\n' "$MAC_FETCH" >&2
            exit 2
        fi
    fi
    if [[ ${#GPU_RUN_FLAGS[@]} -gt 0 && "$PINNED_TARGET" != hana-gpu ]]; then
        require_machine_pin_answer '--outside-daily-limit needs'
        echo 'verify.sh: --outside-daily-limit needs a run that a producer pinned to hana-gpu (admission_client.py allow-machine).' >&2
        exit 2
    fi
    # With no answer, a saved pass can come from another machine than the permission names.
    if [[ -n "$PINNED_TARGET" || -n "${MACHINE_PIN_NO_ANSWER:-}" ]]; then NO_CACHE=1; fi
    export BUILDLOG_PINNED_TARGET="$PINNED_TARGET"
}


# The queue reads this case pattern to find the options that take a value.
# The pattern includes the old box flags for saved commands on the Builds page.
verify_option_takes_value() {
    case "$1" in
        --tree|--test|--name|--run-ignored|--features|--filter|--gpu-tests|--bin|--example|--target|--env|--fetch|--mac|--local|--box-type|--region|--outside-daily-limit)
            return 0 ;;
        *) return 1 ;;
    esac
}

# Parse the package separately from flags and their values.
parse_command_arguments() {
    local ignored_only=0 integration_target=0
    VERIFY_PACKAGE=""
    VERIFY_TEST_PACKAGES=()
    VERIFY_MULTI_TEST=0
    COMMAND_ARGS=()
    SAVED_FINAL=0
    SAVED_TREE=""
    EXAMPLE_NAME=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --workspace) command_help "$CMD" >&2; exit 2 ;;
            --gpu-tests)
                [[ $# -ge 2 ]] || { command_help "$CMD" >&2; exit 2; }
                shift 2 ;;
            --saved)
                [[ "$CMD" == final ]] || { usage; exit 2; }
                SAVED_FINAL=1; shift ;;
            --tree)
                [[ "$CMD" == final && -n "${2:-}" ]] || { usage; exit 2; }
                SAVED_TREE=$2; shift 2 ;;
            --test|--name)
                if [[ ( "$1" == --test && "$CMD" != test ) || ( "$1" == --name && "$CMD" != example ) || -z "${2:-}" || "$2" == --* ]]; then
                    command_help "$CMD" >&2; exit 2
                fi
                if [[ "$1" == --name ]]; then EXAMPLE_NAME=$2; else integration_target=1; fi
                COMMAND_ARGS+=("$1" "$2"); shift 2 ;;
            --run-ignored)
                if [[ "$CMD" != test || "${2:-}" != only ]]; then
                    echo 'verify.sh: use test [<package>[,<package>...]] --run-ignored only, without --test.' >&2
                    exit 2
                fi
                ignored_only=1
                COMMAND_ARGS+=("$1" "$2"); shift 2 ;;
            --*)
                if verify_option_takes_value "$1"; then
                    [[ $# -ge 2 ]] || { command_help "$CMD" >&2; exit 2; }
                    COMMAND_ARGS+=("$1" "$2"); shift 2
                else
                    COMMAND_ARGS+=("$1"); shift
                fi ;;
            *)
                [[ -z "$VERIFY_PACKAGE" ]] || { command_help "$CMD" >&2; exit 2; }
                VERIFY_PACKAGE=$1; shift ;;
        esac
    done
    if [[ "$CMD" == test && "$VERIFY_PACKAGE" == *,* ]]; then
        if [[ "$VERIFY_PACKAGE" == ,* || "$VERIFY_PACKAGE" == *, || "$VERIFY_PACKAGE" == *,,* ]]; then
            echo 'verify.sh: the package list contains an empty name.' >&2
            exit 2
        fi
        if [[ "$VERIFY_PACKAGE" == *[[:space:]]* ]]; then
            echo 'verify.sh: use commas without spaces between package names.' >&2
            exit 2
        fi
        local package seen=,
        IFS=, read -r -a VERIFY_TEST_PACKAGES <<< "$VERIFY_PACKAGE"
        for package in "${VERIFY_TEST_PACKAGES[@]}"; do
            if [[ "$seen" == *",$package,"* ]]; then
                echo "verify.sh: repeated package: $package" >&2
                exit 2
            fi
            seen+="$package,"
        done
        if (( integration_target )); then
            echo 'verify.sh: --test accepts only one package.' >&2
            exit 2
        fi
        VERIFY_MULTI_TEST=1
    fi
    if [[ "$ignored_only" == 1 && "$integration_target" == 1 ]]; then
        echo 'verify.sh: use test [<package>[,<package>...]] --run-ignored only, without --test.' >&2
        exit 2
    fi
    [[ -z "$SAVED_TREE" || "$SAVED_FINAL" == 1 ]] || { command_help final >&2; exit 2; }
    [[ "$SAVED_FINAL" == 0 || ${#COMMAND_ARGS[@]} == 0 ]] || { command_help final >&2; exit 2; }
    ARGS=("$VERIFY_PACKAGE" ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"})
    # Use workspace scope for dependency checks. Keep the package list for routing.
    if (( VERIFY_MULTI_TEST )); then ARGS[0]=""; fi
}

parse_verify_step_list() {
    local word length=0 value_pending=0
    local verbs=()
    for word; do
        if (( value_pending )); then
            value_pending=0
        elif [[ "$word" == + ]]; then
            VERIFY_STEP_LENGTHS+=("$length")
            length=0
            continue
        elif (( ! length )); then
            verbs+=("$word")
        elif verify_option_takes_value "$word"; then
            value_pending=1
        fi
        VERIFY_STEP_WORDS+=("$word")
        length=$((length + 1))
    done
    if (( ! ${#VERIFY_STEP_LENGTHS[@]} )); then
        VERIFY_STEP_WORDS=()
        return 0
    fi
    VERIFY_STEP_LENGTHS+=("$length")
    for length in "${VERIFY_STEP_LENGTHS[@]}"; do
        if (( ! length )); then
            echo 'verify.sh: a step list requires a step on each side of +.' >&2
            exit 2
        fi
    done
    for word in "${verbs[@]}"; do
        case "$word" in
            check|test|lint|doc) ;;
            *)
                printf 'verify.sh: a step list accepts only check, test, lint, and doc (%q).\n' "$word" >&2
                exit 2
                ;;
        esac
    done
}

# Validate GPU arguments before reading the configuration.
read_gpu_test_options() {
    local verb=${1:-} saved=0
    GPU_TEST_MODE="" GPU_TEST_PIN=""
    (( $# )) || return 0
    shift
    while (( $# )); do
        case "$1" in
            --gpu-tests|--gpu-tests=*)
                if [[ "$verb" != test && "$verb" != final ]]; then
                    echo 'verify.sh: --gpu-tests applies only to test and final.' >&2
                    exit 2
                fi
                if [[ "$1" != --gpu-tests || -n "$GPU_TEST_MODE" || ( "${2:-}" != only && "${2:-}" != none ) ]]; then
                    echo 'verify.sh: use --gpu-tests only or --gpu-tests none once.' >&2
                    exit 2
                fi
                GPU_TEST_MODE=$2
                ;;
            --saved) saved=1 ;;
        esac
        if (( $# >= 2 )) && verify_option_takes_value "$1"; then shift 2; else shift; fi
    done
    # List 2602: the producer's pin names the machine; parse_routing_arguments reuses this answer.
    if [[ -n "$GPU_TEST_MODE" ]]; then
        read_machine_pin
        GPU_TEST_PIN=${MACHINE_PIN%%$'\t'*}
    fi
    if [[ "$verb" == final && "$saved" == 0 && -z "$GPU_TEST_PIN" ]]; then GPU_TEST_PIN=natedev; fi
}

read_gpu_test_config() {
    local mode=$1 pin=$2 options selection
    options=$(CLAUDE_PYTHON="${CLAUDE_PYTHON:-python3}" CLAUDE_DISABLE_DATACLASS_CODE_CACHE=1 \
        PYTHONDONTWRITEBYTECODE=1 "$VERIFY_START_DIR/../lib/py" -c '
import hashlib
import sys
with open(sys.argv[1]) as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib import conf

def required_text(config, key):
    value = config.origin(key, str)
    if isinstance(value, conf.UsableLiveValue) and value.value.strip():
        return value.value
    raise ValueError(f"{config.source}: {key} requires a value")

try:
    config = conf.read("build_targets")
    expression = required_text(config, "gpu_test_filter")
    targets = required_text(config, "gpu_test_targets").split() if sys.argv[2] == "only" else []
except (OSError, ValueError) as error:
    print("verify.sh: " + " ".join(str(error).splitlines()), file=sys.stderr)
    sys.exit(2)
print(expression)
print(hashlib.sha256(expression.encode()).hexdigest())
print(" ".join(targets))
' "$VERIFY_START_DIR/../lib/package_root.py" "$mode") || exit 2
    {
        IFS= read -r selection
        IFS= read -r GPU_TEST_KEY
        IFS= read -r GPU_TEST_TARGETS || true
    } <<< "$options"
    GPU_TEST_SELECTION="($selection)"
    if [[ "$mode" == none ]]; then
        GPU_TEST_SELECTION="not $GPU_TEST_SELECTION"
    elif [[ -n "$pin" && " $GPU_TEST_TARGETS " != *" $pin "* ]]; then
        printf 'verify.sh: --gpu-tests only requires a GPU target. %q is outside gpu_test_targets.\n' "$pin" >&2
        exit 2
    fi
}

# Keep queue options separate from the command that identifies the work.
verify_item_args=()
VERIFY_REPLACE_ARGS=()
while (( $# )); do
    if [[ "$1" == --item ]]; then
        if [[ ! "${2:-}" =~ ^L[1-9][0-9]*$ ]]; then
            echo 'verify.sh: Use --item L<number> to name the List item.' >&2
            exit 2
        fi
        export BUILDLOG_ITEM="$2" BUILDLOG_ITEM_SOURCE=SUBMITTED
        shift 2
    elif [[ "$1" == --replace ]]; then
        VERIFY_REPLACE_ARGS+=("$1" "${2:-}")
        shift "$(( $# > 1 ? 2 : 1 ))"
    elif [[ "$1" == --session-dir ]] || verify_option_takes_value "$1"; then
        verify_item_args+=("${@:1:2}")
        shift "$(( $# > 1 ? 2 : 1 ))"
    else
        verify_item_args+=("$1")
        shift
    fi
done
set -- "${verify_item_args[@]}"
unset verify_item_args

VERIFY_QUERY_ARGS=("$@")
if [[ "${1:-}" == --session-dir ]]; then
    VERIFY_QUERY_ARGS=("${VERIFY_QUERY_ARGS[@]:2}")
fi
VERIFY_STEP_LENGTHS=()
VERIFY_STEP_WORDS=()
if [[ "${VERIFY_QUERY_ARGS[0]:-}" != *,* || ${#VERIFY_QUERY_ARGS[@]} -gt 2 ]]; then
    parse_verify_step_list "${VERIFY_QUERY_ARGS[@]}"
fi

# Help returns before environment setup, target queries or build records.
case "${1:-}" in
    -h|--help) usage 1; exit 0 ;;
    '') usage; exit 2 ;;
    help)
        if [[ $# -eq 2 ]]; then
            case "$2" in
                check|test|lint|doc|example|build|final|example-test|help)
                    command_help "$2"; exit 0 ;;
            esac
        fi
        usage; exit 2
        ;;
esac

VERIFY_START_DIR="${BASH_SOURCE[0]%/*}"
[[ "$VERIFY_START_DIR" != "${BASH_SOURCE[0]}" ]] || VERIFY_START_DIR=.
VERIFY_START_DIR="$(cd -- "$VERIFY_START_DIR" && pwd -P)"
# Refuse a wrong run number before a detached run starts.
if [[ -n "${VERIFY_REPLACE_ARGS[0]:-}" ]]; then
    CLAUDE_PYTHON="${CLAUDE_PYTHON:-python3}" CLAUDE_DISABLE_DATACLASS_CODE_CACHE=1 PYTHONDONTWRITEBYTECODE=1 \
        "$VERIFY_START_DIR/../lib/py" "$VERIFY_START_DIR/../lib/run_number.py" "${VERIFY_REPLACE_ARGS[@]}" || exit 2
fi
VERIFY_VERBS=()
VERIFY_COMMA_PACKAGE=()
VERIFY_COMMA_GPU_ARGS=()
GPU_TEST_MODE="" GPU_TEST_PIN=""
GPU_TEST_SELECTION="" GPU_TEST_TARGETS="" GPU_TEST_KEY=""
gpu_step_options=()
if [[ "${VERIFY_QUERY_ARGS[0]:-}" == *,* ]]; then
    verify_list_verbs='test|lint|doc'
    comma_args=("${VERIFY_QUERY_ARGS[@]:1}")
    if [[ ${#comma_args[@]} -gt 0 && "${comma_args[0]}" != -* && "${comma_args[0]}" != + ]]; then
        VERIFY_COMMA_PACKAGE=("${comma_args[0]}")
        comma_args=("${comma_args[@]:1}")
    fi
    if [[ ! "${VERIFY_QUERY_ARGS[0]}" =~ ^($verify_list_verbs)(,($verify_list_verbs))+$ ||
            "${VERIFY_COMMA_PACKAGE[0]:-}" == *,* ||
            ( ${#comma_args[@]} -gt 0 && "${comma_args[0]}" != --gpu-tests ) ]]; then
        echo 'verify.sh: a verb list accepts only test, lint, doc and one optional package. Use commas between verbs.' >&2
        exit 2
    fi
    IFS=, read -r -a VERIFY_VERBS <<< "${VERIFY_QUERY_ARGS[0]}"
    seen_verbs=,
    for verb in "${VERIFY_VERBS[@]}"; do
        if [[ "$seen_verbs" == *",$verb,"* ]]; then
            printf 'verify.sh: repeated verb: %s\n' "$verb" >&2
            exit 2
        fi
        seen_verbs+="$verb,"
    done
    if (( ${#comma_args[@]} )); then
        if [[ "$seen_verbs" != *,test,* ]]; then
            echo 'verify.sh: --gpu-tests applies only to test and final.' >&2
            exit 2
        fi
        if (( ${#comma_args[@]} > 2 )); then
            echo 'verify.sh: use --gpu-tests only or --gpu-tests none once.' >&2
            exit 2
        fi
        read_gpu_test_options test "${comma_args[@]}"
        VERIFY_COMMA_GPU_ARGS=("${comma_args[@]}")
    fi
elif (( ${#VERIFY_STEP_LENGTHS[@]} )); then
    offset=0
    for length in "${VERIFY_STEP_LENGTHS[@]}"; do
        read_gpu_test_options "${VERIFY_STEP_WORDS[@]:offset:length}"
        if [[ -n "$GPU_TEST_MODE" ]]; then gpu_step_options+=("$GPU_TEST_MODE" "$GPU_TEST_PIN"); fi
        offset=$((offset + length))
    done
else
    read_gpu_test_options "${VERIFY_QUERY_ARGS[@]}"
fi
# A removed verb refuses before the script copy.
if [[ "${VERIFY_QUERY_ARGS[0]:-}" == example-test ]]; then
    echo 'verify.sh: example-test is removed: examples carry no tests (user, 2026-10-04).' >&2
    exit 2
fi

VERIFY_OWNED_PIN=""

finish_verify_script_pin() {
    [[ -n "$VERIFY_OWNED_PIN" ]] || return 0
    local saved_traps cleanup_signal="" cleanup_status=0 cleanup_pid cause=""
    local start="${VERIFY_START_DIR:-}" identity="${VERIFY_SCRIPT_PIN_IDENTITY:-}" owner=$$
    if [[ -z "$start" ]]; then
        start="$(git rev-parse --show-toplevel)" || return 0
        start="$start/scripts/direct"
        read -r owner < "$VERIFY_OWNED_PIN/.verify-owner" || return 0
        identity="${identity:-$(stat -c '%d:%i' -- "$VERIFY_OWNED_PIN")}"
    fi
    saved_traps="$(trap -p INT TERM HUP)"
    trap 'cleanup_signal=SIGINT' INT
    trap 'cleanup_signal=SIGTERM' TERM
    trap 'cleanup_signal=SIGHUP' HUP
    "$start/../lib/py" -IB "$start/../lib/build_folders.py" \
        remove-verify-pin "$VERIFY_OWNED_PIN" "$owner" "$identity" --phase "${1:-attached}" >/dev/null 2>&1 &
    cleanup_pid=$!
    if [[ -z "$cleanup_signal" ]]; then wait "$cleanup_pid" || cleanup_status=$?; fi
    if [[ -n "$cleanup_signal" ]]; then
        kill -KILL "$cleanup_pid" 2>/dev/null || true
        wait "$cleanup_pid" 2>/dev/null || true
        cause="cleanup interrupted by $cleanup_signal"
    elif (( cleanup_status != 0 )); then
        cause="cleanup lock or removal failed"
    fi
    if [[ -n "$cause" && -d "$VERIFY_OWNED_PIN" ]]; then
        printf 'kept for a manual removal list: %s (verify, %s)\n' "$VERIFY_OWNED_PIN" "$cause" >&2
    fi
    VERIFY_OWNED_PIN=""
    trap - INT TERM HUP
    eval "$saved_traps"
}

verify_scripts_git() (
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
    export GIT_OPTIONAL_LOCKS=0
    git "$@"
)

CLAUDE_CHECKOUT_KEY=""

# Export the ~/.claude checkout that workspace.metadata.dev.claude_checkout names for the
# tests of its packages. A pinned run copies scripts and config of the pinned commit into
# the pin, so the tests read the ~/.claude commit that runs verify.sh. A value from the
# caller stays. A checkout that is not a pinned commit can change, so no pass is reused.
set_claude_checkout() {
    local words=() variable package selected=0 checkout
    [[ "$CMD" == test || "$CMD" == final ]] || return 0
    read -r -a words <<< "${VERIFY_CLAUDE_CHECKOUT:-}"
    (( ${#words[@]} )) || return 0
    variable=${words[0]}
    for package in "${words[@]:1}"; do
        if [[ -z "$VERIFY_PACKAGE" || ",$VERIFY_PACKAGE," == *",$package,"* ]]; then selected=1; fi
    done
    (( selected )) || return 0
    CLAUDE_CHECKOUT_KEY="unpinned:$$:$RANDOM"
    [[ -z "${!variable+set}" ]] || return 0
    checkout="${VERIFY_START_DIR%/*/*}"
    if [[ -n "${VERIFY_SCRIPT_PIN:-}" ]]; then
        checkout="$VERIFY_SCRIPT_PIN/claude-checkout"
        if ! mkdir -- "$checkout" || ! (
            set -o pipefail
            verify_scripts_git -C "$VERIFY_SCRIPT_REPO" archive "$VERIFY_SCRIPT_COMMIT" scripts config |
                tar -mxf - -C "$checkout"
        ); then
            printf 'verify.sh: cannot copy the ~/.claude checkout for %s\n' "$variable" >&2
            return 1
        fi
        CLAUDE_CHECKOUT_KEY="$VERIFY_SCRIPT_COMMIT"
    fi
    export "$variable=$checkout"
}

pin_verify_scripts() {
    local repo commit status parent run created name
    [[ "$OSTYPE" == linux* ]] || return 0
    repo="$(verify_scripts_git -C "$VERIFY_START_DIR" rev-parse --show-toplevel 2>/dev/null)" || return 0
    [[ "$VERIFY_START_DIR/verify.sh" -ef "$repo/scripts/direct/verify.sh" ]] || return 0
    if ! commit="$(verify_scripts_git -C "$repo" rev-parse --verify HEAD 2>/dev/null)" ||
            ! status="$(verify_scripts_git -C "$repo" status --porcelain --untracked-files=all -- scripts 2>/dev/null)"; then
        printf '%s\n' 'verify.sh: scripts are not pinned: Git could not read the script tree' >&2
        return 0
    fi
    if [[ -n "$status" ]]; then
        printf '%s\n' 'verify.sh: scripts are not pinned: the scripts tree has local changes' >&2
        return 0
    fi
    run="${UNIT_RUN_DIR:-${UNIT_SESSION_DIR:-}}"
    if [[ "${1:-}" == --session-dir ]]; then run="${2:-}"; fi
    parent="${TMPDIR:-${XDG_RUNTIME_DIR:-/tmp}}"
    # A detached run removes its own temporary folder, and the copy with it.
    if [[ -n "$run" && ( "${UNIT_DETACHED_RUN:-}" != 1 || -z "${TMPDIR:-}" ) ]]; then parent="$run/tmp"; fi
    if [[ ! -d "$parent" ]]; then
        TMPDIR="$parent" source "$VERIFY_START_DIR/../lint/invoke.sh" --prepare-temp || return 2
    fi
    if ! parent="$(cd -- "$parent" 2>/dev/null && pwd -P)" || [[ "$parent" == / ]]; then
        printf '%s\n' 'verify.sh: cannot create the private script copy' >&2
        return 2
    fi
    if created="$(
        unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
        GIT_OPTIONAL_LOCKS=0 "$VERIFY_START_DIR/../lib/py" -IB "$VERIFY_START_DIR/../lib/build_folders.py" \
            create-verify-pin "$parent" "$$" "$repo" "$commit"
    )"; then
        read -r name VERIFY_SCRIPT_PIN_IDENTITY <<< "$created"
    else
        status=$?
        if (( status == 3 )); then
            printf '%s\n' 'verify.sh: scripts are not pinned: could not copy the script tree' >&2
            return 0
        fi
        if (( status == 1 )); then return 1; fi
        printf '%s\n' 'verify.sh: cannot create the private script copy' >&2
        return 2
    fi
    VERIFY_OWNED_PIN="$parent/$name"
    export VERIFY_SCRIPT_PIN_IDENTITY
    trap 'finish_verify_script_pin' EXIT
    export VERIFY_SCRIPT_PIN="$VERIFY_OWNED_PIN" VERIFY_SCRIPT_REPO="$repo" VERIFY_SCRIPT_COMMIT="$commit"
    shopt -s execfail
    exec "$BASH" "$VERIFY_SCRIPT_PIN/scripts/direct/verify.sh" "$@" ${VERIFY_REPLACE_ARGS[@]+"${VERIFY_REPLACE_ARGS[@]}"} || true
    shopt -u execfail
    unset VERIFY_SCRIPT_PIN VERIFY_SCRIPT_REPO VERIFY_SCRIPT_COMMIT
    finish_verify_script_pin
    trap - EXIT
    printf '%s\n' 'verify.sh: scripts are not pinned: could not copy the script tree' >&2
}

if [[ -n "${VERIFY_SCRIPT_PIN:-}" && "${VERIFY_SCRIPT_PIN##*/}" == verify-scripts.* &&
        "$VERIFY_START_DIR" == "$VERIFY_SCRIPT_PIN/scripts/direct" &&
        ( -f "$VERIFY_SCRIPT_PIN/.verify-owner" || ( "${UNIT_DETACHED_RUN:-}" == 1 && -f "$VERIFY_SCRIPT_PIN/.detached" ) ) &&
        -n "${VERIFY_SCRIPT_REPO:-}" && -n "${VERIFY_SCRIPT_COMMIT:-}" ]]; then
    source "$VERIFY_START_DIR/../build_hold/override_guard.sh" || exit 2
    if ! build_pinned_source_matches; then
        echo 'verify.sh: the script copy source does not match its stamp' >&2
        exit 2
    fi
    if [[ -f "$VERIFY_SCRIPT_PIN/.verify-owner" && "$(< "$VERIFY_SCRIPT_PIN/.verify-owner")" == "$$" ]]; then
        VERIFY_OWNED_PIN="$VERIFY_SCRIPT_PIN"
        trap 'finish_verify_script_pin' EXIT
    fi
else
    unset VERIFY_SCRIPT_PIN VERIFY_SCRIPT_REPO VERIFY_SCRIPT_COMMIT VERIFY_SCRIPT_PIN_IDENTITY
    case "${VERIFY_QUERY_ARGS[0]:-}" in
        check|test|lint|doc|build|example|*,*) pin_verify_scripts "$@" ;;
        final)
            if [[ " ${VERIFY_QUERY_ARGS[*]} " != *" --saved "* ]]; then pin_verify_scripts "$@"; fi ;;
    esac
fi

# Save exported values before script variables replace caller names.
# The --env rule refuses the VERIFY_ prefix.
VERIFY_CALL_ENVIRONMENT=()
while IFS= read -r -d '' VERIFY_ENV_ENTRY; do
    case "$VERIFY_ENV_ENTRY" in VERIFY_*) continue ;; esac
    VERIFY_CALL_ENVIRONMENT+=("$VERIFY_ENV_ENTRY")
done < <(env -0)
PY="$VERIFY_START_DIR/../lib/py"
VERIFY_METADATA_SCRIPT="$VERIFY_START_DIR/verify_metadata.py"

# Read the current workspace members for the fmt scope.
read_metadata() {
    if [[ -s "${GATE_METADATA_FILE:-}" ]]; then
        cat -- "$GATE_METADATA_FILE"
    else
        (
            [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
            cargo metadata --no-deps --format-version 1
        )
    fi
}

# Read the optional feature pair and prepare Cargo's flags when requested.
FEATURE_FLAGS=()
take_features() {
    local mode=$1 features
    shift
    REQUESTED_FEATURES=""
    if [[ $# -gt 0 && "$1" == "--features" && -n "${2:-}" && "$2" != --* ]]; then
        REQUESTED_FEATURES=$2
        shift 2
    fi
    if [[ $# -ne 0 ]]; then
        usage
        exit 2
    fi
    [[ "$mode" != validate ]] || return 0
    features=$REQUESTED_FEATURES
    if [[ "$CMD" != test || "${PINNED_TARGET:-}" != hana-gpu ]]; then
        features="$(merge_dev_features "$features")"
    fi
    if [[ -n "$features" ]]; then
        FEATURE_FLAGS=(--features "$(qualify_features "$PKG" "$features")")
    fi
}

parse_check_arguments() {
    local mode=$1 word check_args=()
    shift
    KEEP_GOING=()
    for word in "$@"; do
        if [[ "$word" == --keep-going ]]; then
            KEEP_GOING=(--keep-going)
        else
            check_args+=("$word")
        fi
    done
    take_features "$mode" ${check_args[@]+"${check_args[@]}"}
}

parse_lint_arguments() {
    CHECK_LINT=0
    if [[ "${1:-}" == --check ]]; then CHECK_LINT=1; shift; fi
    [[ $# -eq 0 ]] || { usage; exit 2; }
}

NEXTEST_ARGS=()
compose_nextest_args() {
    local mode=${1:-prepare} ignored_only=0 rest=() package packages="" feature
    local requested=()
    PKG="${ARGS[0]:-}"
    set -- "${ARGS[@]:1}"
    TARGET=""
    FILTERS=()
    # --filter, as often as named, and --features in any order; a target
    # takes no filter.
    while [[ $# -gt 0 ]]; do
        if [[ "$1" == --test && -z "$TARGET" && ${#FILTERS[@]} -eq 0 && "$ignored_only" == 0 && -n "${2:-}" ]]; then
            TARGET=$2
            shift 2
        elif [[ "$1" == "--filter" && -z "$TARGET" \
              && "${2:-}" =~ ^[A-Za-z0-9_:]+$ ]]; then
            FILTERS+=("$2")
            shift 2
        elif [[ "$1" == --run-ignored && "${2:-}" == only && -z "$TARGET" ]]; then
            ignored_only=1
            shift 2
        else
            rest+=("$1")
            shift
        fi
    done
    take_features "$mode" ${rest[@]+"${rest[@]}"}
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then
        IFS=", " read -r -a requested <<< "${REQUESTED_FEATURES//[[:space:]]/ }"
        for feature in ${requested[@]+"${requested[@]}"}; do
            if [[ "$feature" != */* ]]; then
                echo 'verify.sh: use --features package/feature for several packages.' >&2
                exit 2
            fi
        done
    fi
    [[ "$mode" != validate ]] || return 0
    require_member "$PKG"
    # --no-fail-fast: nextest cancels every remaining test after the first
    # failure, so one broken test silently hides the rest of the suite. A
    # phase gate has to report the whole result, not the first stop.
    # Keep workspace feature resolution. Match each selected package by name.
    packages="${PKG:+package($PKG)}"
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then
        for package in "${VERIFY_TEST_PACKAGES[@]}"; do
            packages+="${packages:+ | }package(=$package)"
        done
        packages="($packages)"
        PKG=$VERIFY_PACKAGE
    fi
    if [[ ${#FILTERS[@]} -gt 0 ]]; then
        # Any of the names: & binds tighter than |, so a union of two or
        # more goes in parentheses.
        FILTER="test(${FILTERS[0]})"
        for name in "${FILTERS[@]:1}"; do
            FILTER+=" | test($name)"
        done
        if [[ ${#FILTERS[@]} -gt 1 ]]; then
            FILTER="($FILTER)"
        fi
        TEST_FILTER="${packages:+$packages & }$FILTER"
    else
        TEST_FILTER="$packages"
    fi
    if [[ -n "${GPU_TEST_SELECTION:-}" ]]; then
        TEST_FILTER="${TEST_FILTER:+$TEST_FILTER & }$GPU_TEST_SELECTION"
    fi
    # Build only the targets this package's tests live in
    # (verify_metadata.py): --lib, which cannot be narrowed to one member
    # under --workspace and is left out for a package without a lib,
    # and the package's own bins and test-enabled targets. --bins
    # --tests linked every member's test executables, 78 in hana, to
    # run one package's; this links 4 (2026-10-04). The integration
    # tests stay in so a phase runs the package's integration tests
    # alongside its unit tests. The lint half's clippy checks all
    # workspace targets with all features.
    if [[ -n "$TARGET" ]]; then
        NEXTEST_ARGS=(--no-fail-fast --workspace --test "$TARGET")
    else
        take_test_targets
        NEXTEST_ARGS=(--no-fail-fast --workspace "${TEST_SELECTION[@]}")
    fi
    if [[ -n "$TEST_FILTER" ]]; then NEXTEST_ARGS+=(-E "$TEST_FILTER"); fi
    NEXTEST_ARGS+=("${FEATURE_FLAGS[@]}")
    if [[ "$ignored_only" == 1 ]]; then
        NEXTEST_ARGS+=(--run-ignored only)
    fi
    # Filters and ignored-test selections must match tests.
    if [[ -z "$TARGET" && ${#FILTERS[@]} -eq 0 && "$ignored_only" == 0 ]]; then
        NEXTEST_ARGS+=(--no-tests=warn)
    fi
}

validate_verify_step_list() (
    local length offset=0 targets=()
    # Resolve the interpreter without caching its path. Keep imports read-only.
    export CLAUDE_PYTHON="${CLAUDE_PYTHON:-python3}" CLAUDE_DISABLE_DATACLASS_CODE_CACHE=1
    export PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0
    for length in "${VERIFY_STEP_LENGTHS[@]}"; do
        set -- "${VERIFY_STEP_WORDS[@]:offset:length}"
        CMD=$1
        shift
        parse_routing_arguments "$@"
        parse_command_arguments "${ARGS[@]}"
        case "$CMD" in
            check) parse_check_arguments validate ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"} ;;
            test) compose_nextest_args validate ;;
            lint) parse_lint_arguments ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"} ;;
            doc) take_features validate ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"} ;;
        esac
        if [[ -n "$PINNED_TARGET" && "$PINNED_TARGET" != natedev ]]; then
            targets+=("$PINNED_TARGET")
        fi
        offset=$((offset + length))
    done

    if (( ${#targets[@]} )); then
        VERIFY_PY_HELPER=VERIFY_STEP_TARGETS "$PY" -c '
import sys
with open(sys.argv[1]) as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.build_targets import target_config

try:
    for target in sys.argv[2:]:
        target_config.configured_ssh_target(target)
except target_config.ConfigError as error:
    print(f"verify.sh: {error}", file=sys.stderr)
    sys.exit(2)
' "$VERIFY_START_DIR/../lib/package_root.py" "${targets[@]}" || exit 2
    fi
)

if (( ${#VERIFY_STEP_LENGTHS[@]} )); then validate_verify_step_list; fi

# Trace the helper in its interpreter. CPU time excludes child processes.
# The normal path starts no extra interpreter.
prepare_verify_python_trace() {
    [[ -n "${VERIFY_PY_TRACE:-}" ]] || return 0
    if [[ "$VERIFY_PY_TRACE" != /* ]]; then export VERIFY_PY_TRACE="$PWD/$VERIFY_PY_TRACE"; fi
    export VERIFY_TRACE_REAL_PY="$PY"
    PY="${VERIFY_PY_TRACE}.$$.runner"
    cat > "$PY" <<'VERIFY_TRACE_RUNNER'
#!/usr/bin/env bash
options=()
while [[ "${1:-}" == -S || "${1:-}" == -u ]]; do
    options+=("$1"); shift
done
VERIFY_PY_ENTRY="${VERIFY_PY_ENTRY:-${1:--c}}" exec "$VERIFY_TRACE_REAL_PY" "${options[@]}" -c '
import atexit, os, signal, sys, time, types
started = float(sys.argv[1])
arguments = sys.argv[2:]
helper = os.environ.get("VERIFY_PY_HELPER", "") or os.path.basename(arguments[0])
if helper == "-c": helper = "INLINE_PY"
if helper == "-": helper = "STDIN_PY"
process = os.getpid()
recorded = False

def record_trace():
    global recorded
    if recorded or os.getpid() != process:
        return
    recorded = True
    with open(os.environ["VERIFY_PY_TRACE"], "a") as trace:
        trace.write(f"{helper}\t{round((time.time() - started) * 1000)}\t{round(time.process_time() * 1000)}\n")

def terminate_trace(signum, _frame):
    record_trace()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)

signal.signal(signal.SIGTERM, terminate_trace)
atexit.register(record_trace)
sys.addaudithook(lambda event, _arguments: record_trace() if event == "os.exec" else None)
if arguments[0] == "-c":
    helper = helper or "INLINE_PY"
    source, filename = arguments[1], "<string>"
    sys.argv = ["-c", *arguments[2:]]
elif arguments[0] == "-":
    helper = helper or "STDIN_PY"
    source, filename = sys.stdin.read(), "<stdin>"
    sys.argv = arguments
else:
    filename = arguments[0]
    helper = os.path.basename(filename)
    with open(filename, "rb") as script:
        source = script.read()
    sys.argv = arguments
module = types.ModuleType("__main__")
module.__file__ = filename
sys.modules["__main__"] = module
exec(compile(source, filename, "exec"), module.__dict__)
' "${EPOCHREALTIME:-$(date +%s)}" "$@"
VERIFY_TRACE_RUNNER
    chmod +x "$PY"
}
# Read-only queries run before environment setup and build admission.
if [[ "${VERIFY_QUERY_ARGS[0]:-}" == final-pass ]]; then
    command_help final >&2
    exit 2
fi
VERIFY_FINAL_QUERY=0
if [[ "${VERIFY_QUERY_ARGS[0]:-}" == final && " ${VERIFY_QUERY_ARGS[*]} " == *" --saved "* ]]; then
    if [[ -n "${VERIFY_REPLACE_ARGS[0]:-}" ]]; then
        echo 'verify.sh: --replace needs a run. A saved result query starts no run.' >&2
        exit 2
    fi
    CMD=final
    parse_command_arguments "${VERIFY_QUERY_ARGS[@]:1}"
    export CLAUDE_PYTHON="${CLAUDE_PYTHON:-python3}"
    if [[ -z "$GPU_TEST_MODE" ]]; then
        prepare_verify_python_trace
        exec "$PY" "$VERIFY_START_DIR/final_pass.py" query "$VERIFY_START_DIR/verify.sh" "$SAVED_TREE"
    fi
    VERIFY_FINAL_QUERY=1
fi
# A fresh index reads the working files without flags from the real index.
prepared_copy_matches_index() (
    local repo=$1 expected=${2:-} indexed working git_dir temporary
    indexed=$(git -C "$repo" write-tree) || return
    [[ -z "$expected" || "$indexed" == "$expected" ]] || return 1
    git_dir=$(git -C "$repo" rev-parse --absolute-git-dir) || return
    temporary=$(mktemp -d "$git_dir/verify-index.XXXXXX") || return
    trap 'rm -f -- "$temporary/index" "$temporary/index.lock"; rmdir -- "$temporary"' EXIT
    export GIT_INDEX_FILE="$temporary/index"
    local -a index_git=(git -C "$repo" -c core.sparseCheckout=false -c core.splitIndex=false)
    "${index_git[@]}" read-tree "$indexed" || return
    "${index_git[@]}" add -A -- . || return
    working=$("${index_git[@]}" write-tree) || return
    [[ "$working" == "$indexed" ]]
)

prepare_verify_environment() {
    VERIFY_REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
    if [[ "${BUILDLOG_PREPARED_COPY:-}" == "$VERIFY_REPO_ROOT" ]] &&
            ! prepared_copy_matches_index "$VERIFY_REPO_ROOT" 2>/dev/null; then
        printf '%s\n' 'verify.sh: the prepared copy has edits outside the index. Stage or commit them first.' >&2
        exit 2
    fi
    if [[ ! -f "$VERIFY_REPO_ROOT/Cargo.toml" ]]; then
        printf 'verify.sh: %s has no Cargo.toml; verify.sh checks Cargo repositories only\n' "$VERIFY_REPO_ROOT" >&2
        if [[ -f "$VERIFY_REPO_ROOT/scripts/copies/copies.py" ]]; then
            printf '%s\n' 'claude_commands: From the worktree root, run ~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- ./scripts/lib/py scripts/production/gate.py --affected' >&2
        fi
        exit 2
    fi
    # A removed build folder is made again from the checkout's record before any queue wait.
    # The temporary parent can be in it.
    if [[ -L "$VERIFY_REPO_ROOT/target" && ! -e "$VERIFY_REPO_ROOT/target" ]]; then
        "$VERIFY_START_DIR/../lib/py" "$VERIFY_START_DIR/verify_temp.py" restore-output "$VERIFY_REPO_ROOT" || exit 2
    fi
    # Create the inherited temporary parent before environment commands use it.
    VERIFY_INVOKE_DIR="${BASH_SOURCE[0]%/*}"
    [[ "$VERIFY_INVOKE_DIR" != "${BASH_SOURCE[0]}" ]] || VERIFY_INVOKE_DIR=.
    source "$VERIFY_INVOKE_DIR/../lint/invoke.sh" --prepare-temp || exit 2
    # Load the environment once through the shared helper, before tool setup or records.
    if [[ -n "${VERIFY_NIX_ENV_REEXEC:-}" ]]; then
        if [[ -n "${IN_NIX_SHELL:-}" ]]; then
            printf '%s\n' 'verify.sh: not in the nix shell; re-running under nix_env.py exec' >&2
        elif [[ -n "${NIX_ENV_ENVRC:-}" ]]; then
            printf '%s\n' 'verify.sh: nix_env.py re-exec still has no nix shell (IN_NIX_SHELL unset)' >&2
            exit 1
        fi
    elif [[ -z "${IN_NIX_SHELL:-}" ]] ||
            { [[ -f "$VERIFY_REPO_ROOT/flake.nix" ]] &&
              ! "$PY" -S -c 'import sys; from scripts.lib.nix_env import inherited_flake_shell; sys.exit(not inherited_flake_shell(sys.argv[1]))' "$VERIFY_REPO_ROOT"; }; then
        prepare_verify_python_trace
        VERIFY_NIX_SCRIPT_DIR="${BASH_SOURCE[0]%/*}"
        [[ "$VERIFY_NIX_SCRIPT_DIR" != "${BASH_SOURCE[0]}" ]] || VERIFY_NIX_SCRIPT_DIR=.
        VERIFY_NIX_SCRIPT_DIR="$(cd -- "$VERIFY_NIX_SCRIPT_DIR" && pwd -P)"
        export VERIFY_NIX_ENV_REEXEC=1
        if [[ -f "$VERIFY_REPO_ROOT/flake.nix" ]]; then
            VERIFY_NIX_ENV_REEXEC="$VERIFY_REPO_ROOT"
        fi
        VERIFY_NIX_COMMAND=("$PY" -S "${VERIFY_NIX_SCRIPT_DIR%/*}/lib/nix_env.py"
            exec "$VERIFY_NIX_SCRIPT_DIR/${BASH_SOURCE[0]##*/}" "$@" ${VERIFY_REPLACE_ARGS[@]+"${VERIFY_REPLACE_ARGS[@]}"})
        if [[ -z "$VERIFY_OWNED_PIN" ]]; then exec "${VERIFY_NIX_COMMAND[@]}"; fi

        # Keep the owner shell until the launcher and its command have ended.
        VERIFY_NIX_PRIOR_JOB=${!:-}
        VERIFY_NIX_CHILD=""
        stop_verify_nix_launcher() {
            local status="$1" child="${VERIFY_NIX_CHILD:-${!:-}}"
            trap '' INT TERM HUP
            if [[ -n "$child" && "$child" != "$VERIFY_NIX_PRIOR_JOB" ]] && kill -TERM "$child" 2>/dev/null; then
                wait "$child" || true
            fi
            exit "$status"
        }
        trap 'stop_verify_nix_launcher 130' INT
        trap 'stop_verify_nix_launcher 143' TERM
        trap 'stop_verify_nix_launcher 129' HUP
        "${VERIFY_NIX_COMMAND[@]}" <&0 &
        VERIFY_NIX_CHILD=$!
        VERIFY_NIX_STATUS=0
        wait "$VERIFY_NIX_CHILD" || VERIFY_NIX_STATUS=$?
        exit "$VERIFY_NIX_STATUS"
    fi
    unset VERIFY_NIX_ENV_REEXEC
}
if (( ! VERIFY_FINAL_QUERY )); then prepare_verify_environment "$@"; fi

BUILD_OVERRIDE_GUARD_DIR="${BASH_SOURCE[0]%/*}"
[[ "$BUILD_OVERRIDE_GUARD_DIR" != "${BASH_SOURCE[0]}" ]] || BUILD_OVERRIDE_GUARD_DIR=.
source "$BUILD_OVERRIDE_GUARD_DIR/../build_hold/override_guard.sh" || exit 2
build_override_refusal "${BASH_SOURCE[0]}" direct/verify.sh || exit 2
if (( ${#VERIFY_STEP_LENGTHS[@]} )); then
    for (( offset=0; offset<${#gpu_step_options[@]}; offset+=2 )); do
        read_gpu_test_config "${gpu_step_options[offset]}" "${gpu_step_options[offset+1]}"
    done
elif [[ -n "$GPU_TEST_MODE" ]]; then
    read_gpu_test_config "$GPU_TEST_MODE" "$GPU_TEST_PIN"
fi
prepare_verify_python_trace
if (( VERIFY_FINAL_QUERY )); then
    export VERIFY_STATE_DIR="${VERIFY_STATE_DIR:-$HOME/.local/state/verify}/gpu-tests-$GPU_TEST_MODE-$GPU_TEST_KEY"
    exec "$PY" "$VERIFY_START_DIR/final_pass.py" query "$VERIFY_START_DIR/verify.sh" "$SAVED_TREE"
fi

BUILD_HELPER_ROOT="$(build_helper_root "${BASH_SOURCE[0]}")" || exit 2
UNIT_ENV_SHIM="${BASH_SOURCE[0]%/*}/../lib/unit_env.sh"
[[ ! -r "$UNIT_ENV_SHIM" ]] || source "$UNIT_ENV_SHIM"

# python3 goes through the repo shim, which picks an interpreter by VERSION
# rather than by path: the python3 on PATH is Apple 3.9 on the Mac, and this
# repo needs >= 3.12.
if [[ -n "${VERIFY_PY_TRACE:-}" ]]; then
    export VERIFY_TRACE_REAL_PY="$VERIFY_START_DIR/../lib/py"
else
    PY="$VERIFY_START_DIR/../lib/py"
fi

# Remote launches and probes use the live scripts.
VERIFY_LIVE_HELPER_ROOT="$BUILD_HELPER_ROOT"
VERIFY_LIVE_SCRIPTS="${VERIFY_START_DIR%/*}"
VERIFY_LIVE_PY="$PY"
VERIFY_LIVE_REAL_PY="$VERIFY_START_DIR/../lib/py"
if [[ -n "${VERIFY_SCRIPT_PIN:-}" ]]; then
    VERIFY_LIVE_SCRIPTS="$VERIFY_SCRIPT_REPO/scripts"
    VERIFY_LIVE_HELPER_ROOT="$(build_helper_root "$VERIFY_LIVE_SCRIPTS/direct/verify.sh")" || exit 2
    VERIFY_LIVE_REAL_PY="$VERIFY_LIVE_SCRIPTS/lib/py"
    [[ -n "${VERIFY_PY_TRACE:-}" ]] || VERIFY_LIVE_PY="$VERIFY_LIVE_REAL_PY"
fi

exec_verify_live_python() {
    unset VERIFY_SCRIPT_PIN VERIFY_SCRIPT_REPO VERIFY_SCRIPT_COMMIT VERIFY_SCRIPT_PIN_IDENTITY
    if [[ "${1:-}" == -c ]]; then
        export VERIFY_PY_ENTRY="${3:--c}"
    fi
    if [[ -n "${VERIFY_PY_TRACE:-}" ]]; then
        export VERIFY_TRACE_REAL_PY="${VERIFY_LIVE_REAL_PY:-$VERIFY_TRACE_REAL_PY}"
    fi
    exec "${VERIFY_LIVE_PY:-$PY}" "$@"
}

# Send <signal> to child <pid>, then collect the child.
# A trapped signal that arrives while Bash collects a child can lose that exit
# status. The job table then shows the child as running, and wait never returns.
# A child that Bash has not collected stays as a zombie, and kill still finds it.
# So a failed kill means the child is gone, and no wait follows.
collect_child() {
    kill -s "$2" "$1" 2>/dev/null || return 0
    local child_status=0
    wait "$1" 2>/dev/null || child_status=$?
    # The new shell has no job record for a child from before exec.
    if [[ "${VERIFY_RESUMED:-0}" == 1 && "$child_status" == 127 ]]; then
        "$BASH" "$VERIFY_START_DIR/../lib/wait.sh" --interval 0.05 --pid "$1" || true
    fi
}

# Stop the helper before a new helper or final cleanup uses its lock path.
stop_verify_helper() {
    if [[ -n "${VERIFY_HELPER_PID:-}" ]]; then
        local killed=0
        kill -KILL "$VERIFY_HELPER_PID" 2>/dev/null && killed=1
        wait "$VERIFY_HELPER_PID" 2>/dev/null || true
        if [[ "${1:-}" == --close-status && "$killed" == 1 && -t "${VERIFY_EXIT_STDERR_FD:-2}" ]]; then
            printf '\n' >&2 || true
        fi
    fi
    exec 70>&- 71<&-
    VERIFY_HELPER_INPUT="" VERIFY_HELPER_OUTPUT="" VERIFY_HELPER_PID="" VERIFY_HELPER_STARTED=0
}

# Remove the lock file of the helper and its signal marker.
remove_verify_helper_lock() {
    [[ -n "${VERIFY_HELPER_LOCK:-}" ]] || return 0
    # The helper can write a signal marker until it stops.
    stop_verify_helper
    rm -f -- "$VERIFY_HELPER_LOCK" "$VERIFY_HELPER_LOCK.signal"
}

# Remove the files that a killed run left beside its tool folder. Each name holds the process id of its run.
remove_ended_verify_files() {
    # Match only the names that mktemp makes, so a file of a person stays.
    local file form='/verify-(plan|helper|exit|result)\.([0-9]+)\.[A-Za-z0-9]{6}(\.signal)?$'
    [[ -n "${LINT_TEMP_PARENT:-}" ]] || return 0
    for file in "$LINT_TEMP_PARENT"/verify-{plan,helper,exit,result}.*; do
        [[ -f "$file" && ! -L "$file" && "$file" =~ $form ]] || continue
        kill -0 "${BASH_REMATCH[2]}" 2>/dev/null || rm -f -- "$file" || true
    done
}

# Remove the tool folder $2 with build_folders.py remove. An empty $2 does nothing.
# $1 names the removal in the line that a failure prints.
# Status 1 means that another process holds the lock. The folder stays for collection.
# Status 2 means that build_folders.py printed its error. Neither status prints a line here.
# A higher status prints one line. Return 0, so the step status stays the exit status of the call.
remove_tool_folder() {
    local what=$1 folder=$2 status=0
    [[ -n "$folder" ]] || return 0
    verify_helper "$BUILD_FOLDERS_SCRIPT" remove "$folder" || status=$?
    (( status <= 2 )) || printf 'verify.sh: cleanup failed: %s (status %s)\n' "$what" "$status" >&2
    return 0
}

# shellcheck disable=SC2329 # The EXIT trap calls this function.
finish_verify_verb_list() {
    local status=$1 child=${!:-}
    # Use the interrupted status when Bash reports no signal status to EXIT.
    if (( status == 0 )) && [[ "$2" != exit && "$2" != "exit "* ]]; then status=128; fi
    if [[ -n "$child" && "$child" != "$VERIFY_VERB_PREVIOUS_JOB" ]]; then collect_child "$child" TERM; fi
    if [[ -n "${VERIFY_PLAN_PROGRESS:-}" ]]; then
        if [[ -s "$VERIFY_PLAN_PROGRESS" && -n "${BUILDLOG_RUN:-}" && -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" end-step-plan --run "$BUILDLOG_RUN" || true
        fi
        rm -f -- "$VERIFY_PLAN_PROGRESS"
    fi
    finish_verify_run "$status"
    finish_verify_script_pin
    exit "$status"
}

verify_step_count() {
    local count=0
    case "$1" in
        lint)
            if lint_config_enabled mend; then count=$((count + 1)); fi
            if lint_config_enabled clippy; then count=$((count + 1)); fi
            ;;
        final) count=2 ;;
        *) count=1 ;;
    esac
    printf '%s\n' "$count"
}

run_verify_verbs() {
    local verb length offset=0 status step_list=0 plan_offset=0 plan_remaining=0 plan_total index=0 has_lint=0
    local -a session_args=() words=() counts=()
    if (( VERIFY_SESSION_TEMP_REQUESTED )); then session_args=(--session-dir "$UNIT_SESSION_DIR"); fi
    if (( ${#VERIFY_STEP_LENGTHS[@]} )); then
        step_list=1
    fi
    for verb in ${VERIFY_VERBS[@]+"${VERIFY_VERBS[@]}"}; do
        words=("$verb" ${VERIFY_COMMA_PACKAGE[@]+"${VERIFY_COMMA_PACKAGE[@]}"})
        if [[ "$verb" == test ]]; then
            words+=(${VERIFY_COMMA_GPU_ARGS[@]+"${VERIFY_COMMA_GPU_ARGS[@]}"})
        fi
        VERIFY_STEP_LENGTHS+=("${#words[@]}")
        VERIFY_STEP_WORDS+=("${words[@]}")
    done
    for length in "${VERIFY_STEP_LENGTHS[@]}"; do
        local count
        count=$(verify_step_count "${VERIFY_STEP_WORDS[offset]}")
        if [[ "${VERIFY_STEP_WORDS[offset]}" == lint ]]; then has_lint=1; fi
        counts+=("$count")
        plan_remaining=$((plan_remaining + count))
        offset=$((offset + length))
    done
    offset=0
    VERIFY_VERB_PREVIOUS_JOB=${!:-}
    trap 'finish_verify_verb_list "$?" "$BASH_COMMAND"' EXIT
    VERIFY_PLAN_PROGRESS=$(mktemp ${LINT_TEMP_PARENT:+"$LINT_TEMP_PARENT/verify-plan.$$.XXXXXX"}) || return $?
    if (( has_lint )); then start_lint_commit; fi
    plan_total=$plan_remaining
    # Keep the parent helper for plan cleanup. Each child opens its own helper.
    for length in "${VERIFY_STEP_LENGTHS[@]}"; do
        plan_remaining=$((plan_remaining - counts[index]))
        env -u UNIT_DETACHED_RECORD UNIT_DETACHED_RUN=1 VERIFY_PLAN_OFFSET="$plan_offset" VERIFY_PLAN_TOTAL="$plan_total" \
            VERIFY_PLAN_REMAINING="$plan_remaining" VERIFY_PLAN_PROGRESS="$VERIFY_PLAN_PROGRESS" \
            VERIFY_LINT_START="$$:$LINT_START_COMMIT" \
            bash "$VERIFY_START_DIR/verify.sh" \
            ${session_args[@]+"${session_args[@]}"} "${VERIFY_STEP_WORDS[@]:offset:length}" ${VERIFY_REPLACE_ARGS[@]+"${VERIFY_REPLACE_ARGS[@]}"} <&0 70>&- 71<&- &
        status=0
        wait "$!" || status=$?
        VERIFY_VERB_PREVIOUS_JOB=$!
        if (( step_list )); then
            {
                printf 'verify.sh: step result:'
                printf ' %q' "${VERIFY_STEP_WORDS[@]:offset:length}"
                printf ' exit=%d\n' "$status"
            } >&2
        fi
        (( status == 0 )) || exit "$status"
        # A request probe prepares only the first step for its caller.
        [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]] || break
        if [[ -s "$VERIFY_PLAN_PROGRESS" ]]; then read -r plan_offset plan_total < "$VERIFY_PLAN_PROGRESS"; fi
        index=$((index + 1))
        offset=$((offset + length))
        unset BUILDLOG_FIRST_STEP_ASSIGNMENT BUILDLOG_FIRST_STEP_ROUTE BUILDLOG_FIRST_STEP_SINCE
        unset BUILDLOG_FIRST_STEP_EPISODE BUILDLOG_FIRST_STEP_PID BUILDLOG_FIRST_STEP_GRANT BUILDLOG_FIRST_STEP_PEAK
    done
}

# One parent-owned helper serves command substitutions and cleanup traps.
verify_helper() {
    if [[ "${1:-}" == --start ]]; then
        [[ "${VERIFY_HELPER_STARTED:-0}" == 0 ]] || return 0
        # shellcheck source=/dev/null
        source "$VERIFY_START_DIR/file_lock.sh" || return 2
        VERIFY_HELPER_STARTED=1
        local verify_helper_script="$VERIFY_START_DIR/verify_helper.py" verify_helper_input verify_helper_output
        [[ -f "$verify_helper_script" ]] || return 0
        # A restarted helper keeps the lock file of the stopped helper.
        [[ -n "${VERIFY_HELPER_LOCK:-}" ]] ||
            VERIFY_HELPER_LOCK="$(mktemp ${LINT_TEMP_PARENT:+"$LINT_TEMP_PARENT/verify-helper.$$.XXXXXX"} 2>/dev/null)" || return 0
        coproc VERIFY_CALLS {
            # The copy owner exits when Verify closes its pipe.
            if [[ -n "${DOC_COPY_LEASE_FD:-}" ]]; then eval "exec $DOC_COPY_LEASE_FD>&-"; fi
            if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
            exec "$VERIFY_START_DIR/../lib/py" "$verify_helper_script" "$VERIFY_HELPER_LOCK"
        } 2>/dev/null
        VERIFY_HELPER_PID=${VERIFY_CALLS_PID:-}
        verify_helper_input=${VERIFY_CALLS[1]:-}
        verify_helper_output=${VERIFY_CALLS[0]:-}
        [[ -n "$verify_helper_input" && -n "$verify_helper_output" ]] || return 0
        # Bash places coprocess and process-substitution descriptors at 63 and below, so the helper uses 70-73.
        if { exec 70>&"$verify_helper_input" 71<&"$verify_helper_output"; } 2>/dev/null; then
            VERIFY_HELPER_INPUT=70
            VERIFY_HELPER_OUTPUT=71
            eval "exec $verify_helper_input>&- $verify_helper_output<&-"
        fi
        return 0
    fi
    (
    [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
    if [[ -n "${VERIFY_SCRIPT_PIN:-}" && "${1:-}" == "${BUILD_TARGETS_SCRIPT:-}" ]]; then
        case "${2:-}" in
            probe-backoff|reserve|recover-reservation|release-wait|stop-hana-gpu)
                shift
                exec_verify_live_python "$LIVE_BUILD_TARGETS_SCRIPT" "$@" ;;
        esac
    fi
    case "${1:-}" in
        --stdin|--require-helper) ;;
        *) set -- --normal "$@" ;;
    esac
    if [[ -n "${VERIFY_HELPER_INPUT:-}" && -n "${VERIFY_HELPER_OUTPUT:-}" ]]; then
        # These programs can wait, so their lines must show during the call. Plan cleanup has no wait output.
        # The helper can capture its diagnostics.
        if [[ "${3:-}" != end-step-plan ]] &&
                [[ "$2" == "${BUILDLOG_MEM_ADMIT_SCRIPT:-}" || "$2" == "${BUILDLOG_QUEUE_PLACE_SCRIPT:-}" ||
                   "$2" == "$VERIFY_START_DIR/verify_target.py" ]]; then
            # The request write redirects fd 2 while the helper can open this path.
            exec 73>&2
            export VERIFY_HELPER_STDERR_PATH="/proc/${BASHPID:-$$}/fd/73"
        fi
    fi
    local verify_helper_input="" verify_helper_mode=$1 verify_helper_status verify_helper_output
    local verify_helper_errors="" verify_helper_entry verify_helper_sent=0
    local -a verify_helper_forwarded=()
    shift
    if [[ "$verify_helper_mode" == --stdin ]]; then
        verify_helper_input="$(cat; printf '\001')"
        verify_helper_input="${verify_helper_input%$'\001'}"
    fi
    if [[ -n "${VERIFY_HELPER_INPUT:-}" && -n "${VERIFY_HELPER_OUTPUT:-}" ]]; then
        if [[ -n "${VERIFY_RESULT_ENVIRONMENT_FD:-}" ]]; then
            # The empty list's NUL terminator does not represent an environment entry.
            while IFS= read -r -d '' verify_helper_entry <&"$VERIFY_RESULT_ENVIRONMENT_FD"; do
                [[ -z "$verify_helper_entry" ]] || verify_helper_forwarded+=("$verify_helper_entry")
            done
        fi
        # Keep the form and end marker in sync with verify_helper.py.
        local -r verify_helper_form=verify-request-2 verify_helper_end="=verify-request-end"
        exec 72>"$VERIFY_HELPER_LOCK"
        # Ignore SIGPIPE only while writing to a helper that can stop at any time.
        if lock_file_descriptor 72 2>/dev/null && trap '' PIPE && {
            printf '\0%s\0' "$verify_helper_form"
            printf '%s\0' "$1" "$PWD" "$(( $# - 1 ))" "${@:2}" "$verify_helper_input"
            if (( ${#verify_helper_forwarded[@]} )); then printf '%s\0' "${verify_helper_forwarded[@]}"; fi
            printf '\0'
            command env -0
            printf '\0%s %s\0' "$verify_helper_end" "$?"
        } 2>/dev/null 1>&"$VERIFY_HELPER_INPUT"; then
            trap - PIPE
            # The helper has the whole request, so the call can have run.
            verify_helper_sent=1
            if IFS= read -r -d '' verify_helper_status <&"$VERIFY_HELPER_OUTPUT" \
                    && IFS= read -r -d '' verify_helper_output <&"$VERIFY_HELPER_OUTPUT" \
                    && IFS= read -r -d '' verify_helper_errors <&"$VERIFY_HELPER_OUTPUT"; then
                if [[ "$verify_helper_status" =~ ^[0-9]+$ ]]; then
                    exec 72>&-
                    printf '%s' "$verify_helper_output"
                    printf '%s' "$verify_helper_errors" >&2
                    return "$verify_helper_status"
                fi
                # The helper returns fallback only when the program did not start.
                [[ "$verify_helper_status" != fallback ]] || verify_helper_sent=0
            fi
        else
            trap - PIPE
        fi
        exec 72>&-
    fi
    if [[ "$verify_helper_sent" == 1 ]]; then
        # A second run can repeat a change, and its error hides the first error.
        printf 'verify.sh: the Python helper stopped during %s %s; the call was not run again\n' \
            "${1##*/}" "${2:-}" >&2
        printf '%s' "$verify_helper_errors" >&2
        return 2
    fi
    if [[ "$verify_helper_mode" == --require-helper ]]; then
        printf 'verify.sh: the Python helper could not run %s %s\n' "${1##*/}" "${2:-}" >&2
        return 2
    fi
    exec 73>&-
    if [[ -n "${VERIFY_RESULT_ENVIRONMENT_FD:-}" && ${#verify_helper_forwarded[@]} -gt 0 ]]; then
        exec 73< <(printf '%s\0' "${verify_helper_forwarded[@]}")
        export VERIFY_RESULT_ENVIRONMENT_FD=73
    fi
    if [[ "$verify_helper_mode" == --stdin ]]; then
        printf '%s' "$verify_helper_input" | "$PY" "$@"
    else
        "$PY" "$@"
    fi
    )
}

hash_stream() {
    local hash
    if command -v sha256sum >/dev/null 2>&1; then
        hash="$(sha256sum)" || return 1
    else
        hash="$(shasum -a 256)" || return 1
    fi
    printf '%s\n' "${hash%% *}"
}

# shellcheck source=/dev/null
source "${BASH_SOURCE[0]%/*}/../lib/conf_record.sh"

FIX_RETURN_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../mac_test/fix_return.py"
STEP_COPIES_SCRIPT="$VERIFY_START_DIR/../copies/copies.py"

# Sets LINT_CODE_FILES: the code and config files that a recorded result depends
# on, in addition to the tree. A change to one of them makes the record stale.
# fix_return.py places the lint copy, and that place can decide whether lint passes.
lint_code_files() {
    LINT_CODE_FILES=("${VERIFY_ENTRY_SCRIPT:-${BASH_SOURCE[0]}}" "$BUILD_HELPER_ROOT/lint/invoke.sh"
        "$BUILD_HELPER_ROOT/lint/prebuild.py" "$BUILD_HELPER_ROOT/lib/dev_shell.py" "${FIX_RETURN_SCRIPT:-}"
        "${CONF_DIR:-$HOME/.claude/config}/lint.conf")
}

lint_code_key() {
    local file hash LINT_CODE_FILES
    lint_code_files
    hash="$(
        set -o pipefail
        {
            for file in "${LINT_CODE_FILES[@]}"; do
                if [[ -f "$file" ]]; then
                    printf 'present\0'
                    case "$file" in *.conf) stem="${file##*/}"; conf_record "${stem%.conf}" ;; esac
                    cat -- "$file" || exit 1
                else
                    printf 'absent\0'
                fi
                printf '\0'
            done
        } | hash_stream
    )" || hash=""
    printf '%s\n' "$hash"
}
LINT_LOADED_CODE_KEY="$(lint_code_key)"
# Read the live runner before invoke.sh: its memory_gate.sh sets BUILD_TARGETS_SCRIPT to the script copy.
# The script copy has no config/ folder, so a runner in the copy cannot read copies.conf.
LIVE_BUILD_TARGETS_SCRIPT="${BUILD_TARGETS_SCRIPT:-$VERIFY_LIVE_HELPER_ROOT/build_targets/build_targets.py}"

# The single bottom layer: run(), lint.conf gating, fmt_cargo, run_nextest,
# invoke_clippy_fix, invoke_clippy, and sandbox-failure detection come from here.
# shellcheck source=/dev/null
source "$BUILD_HELPER_ROOT/lint/invoke.sh" || {
    printf 'verify.sh: cannot load admission and hold checks; step refused\n' >&2
    exit 2
}
# The queue selects the host before the local hold check.
LINT_QUEUE_PLACEMENT=1
BUILD_TARGETS_SCRIPT="${BUILD_TARGETS_SCRIPT:-$BUILD_HELPER_ROOT/build_targets/build_targets.py}"
LOCAL_RELEASE_WAIT_SCRIPT="${VERIFY_LOCAL_RELEASE_WAIT_SCRIPT:-$BUILD_HELPER_ROOT/direct/local_release_wait.py}"
STEP_RECORD_SCRIPT="$BUILD_HELPER_ROOT/direct/step_record.py"
FINAL_PASS_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/final_pass.py"
# The commit that lint judges, the files that an earlier step of the call changed
# in it, and the files that lint changed. LINT_ALSO_FAILED means a second reason to fail.
LINT_START_COMMIT=""
LINT_START_FILES=""
LINT_CHANGED_FILES=""
LINT_ALSO_FAILED=0

# Print the content hash and the name of each tracked file that differs from commit $1.
changed_commit_files() {
    local name
    git --no-optional-locks -C "$VERIFY_REPO_ROOT" diff -z --name-only --no-renames --no-relative "$1" -- |
        while IFS= read -r -d '' name; do
            printf '%s %s\n' "$(git -C "$VERIFY_REPO_ROOT" hash-object -- "$name" 2>/dev/null || echo unreadable)" "$name"
        done
}

# Record the commit that lint judges when no tracked file has a change. Then a repair
# of a tracked file proves a fault of the commit, also when an untracked file exists.
# With a change in a tracked file, the writer commits the repaired files.
# A verb list calls this before its first step and gives the commit to each step in
# VERIFY_LINT_START, so an earlier step cannot hide the commit from lint.
# The value counts only with the process id of the list and the commit of the worktree.
start_lint_commit() {
    local state commit
    LINT_START_COMMIT=""
    LINT_START_FILES=""
    state="$(git --no-optional-locks -C "$VERIFY_REPO_ROOT" status --porcelain=v2 --branch --untracked-files=no)" || {
        echo 'verify.sh: Git cannot read the state of the worktree. This call stops before lint.' >&2
        exit 2
    }
    # A branch with no commit has "(initial)" as its id.
    [[ "$state" == '# branch.oid '[0-9a-f]* ]] || return 0
    commit=${state%%$'\n'*}
    commit=${commit#'# branch.oid '}
    # Each line that is not a header names a change.
    if [[ "$state" == *$'\n'[!#]* ]]; then
        [[ "${VERIFY_LINT_START:-}" == "$PPID:$commit" ]] || return 0
        LINT_START_FILES="$(changed_commit_files "$commit")" || {
            echo 'verify.sh: Git cannot compare the files with the commit. This call stops before lint.' >&2
            exit 2
        }
    fi
    LINT_START_COMMIT=$commit
}

# A commit whose files lint changed has a lint fault, so its lint cannot pass.
# Each way out of lint calls this before it records a pass or a failure.
judge_lint_commit() {
    local files file
    if (( EXIT_STATUS != 0 )); then LINT_ALSO_FAILED=1; fi
    if ! files="$(changed_commit_files "$LINT_START_COMMIT")"; then
        echo 'verify.sh: Git cannot compare the files with the commit; lint gives no result.' >&2
        if (( EXIT_STATUS == 0 )); then EXIT_STATUS=2; fi
        return 0
    fi
    LINT_CHANGED_FILES=""
    while IFS= read -r file; do
        if [[ -n "$file" && $'\n'"$LINT_START_FILES"$'\n' != *$'\n'"$file"$'\n'* ]]; then
            LINT_CHANGED_FILES+="  ${file#* }"$'\n'
        fi
    done <<< "$files"
    if [[ -n "$LINT_CHANGED_FILES" ]] && (( EXIT_STATUS == 0 )); then EXIT_STATUS=1; fi
}

report_lint_commit() {
    local kind=repaired
    # Another writer can also change a file before a stop.
    if (( EXIT_STATUS == TREE_CHANGED_STATUS || EXIT_STATUS >= 128 )); then
        kind=changed
        echo 'verify.sh: lint did not finish. These files changed during lint:'
    else
        echo 'verify.sh: FAIL: the tested files have a lint fault. Lint changed these files:'
    fi
    printf '%s' "$LINT_CHANGED_FILES"
    if [[ "$kind" == changed ]]; then
        echo 'verify.sh: a repair by lint in these files shows a lint fault of the tested files.'
    elif [[ "$LINT_ALSO_FAILED" == 1 ]]; then
        echo 'verify.sh: lint also failed for another reason. Repair that error first.'
    fi
    if [[ "${COPIES_STEP_SOURCE:-}" == "$VERIFY_REPO_ROOT" || "${BUILDLOG_PREPARED_COPY:-}" == "$VERIFY_REPO_ROOT" ]]; then
        printf 'verify.sh: the %s files are only in the numbered copy %s, and the next run in that copy removes them.\n' "$kind" "$VERIFY_REPO_ROOT"
        echo 'verify.sh: run lint in the source worktree, then commit the repaired files.'
    elif [[ "$kind" == changed ]]; then
        echo 'verify.sh: the changed files are in the worktree. Read them, then commit the repairs.'
    else
        echo 'verify.sh: the repaired files are in the worktree. Commit them.'
    fi
}

FINAL_PASS_START=""
finish_verify_run() {
    if [[ -n "$FINAL_PASS_START" ]]; then
        (
            [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
            exec env -u BUILDLOG_CALL_ID "$PY" "$FINAL_PASS_SCRIPT" finish "${VERIFY_ENTRY_SCRIPT:-${BASH_SOURCE[0]}}" "$FINAL_PASS_START" "$1" "${FINAL_FEATURES:-}"
        ) || true
        FINAL_PASS_START=""
    fi
    if [[ -n "${UNIT_DETACHED_RECORD:-}" ]]; then
        verify_helper "$DETACHED_RUNS_SCRIPT" record-exit "$UNIT_DETACHED_RECORD" "$1" --pid "$$" || true
    fi
    remove_verify_helper_lock
    if [[ -n "${LINT_CHANGED_FILES:-}" ]]; then report_lint_commit; fi
}
STEP_RECORD_ACTIVE=0
STEP_RECORD_PATH=""
STEP_STATE_PATH=""
STEP_RECORD_TEXT=""
STEP_MAC_DISK_EXCLUSIONS=""
STEP_RUNS_ON=natedev_only
STEP_TARGET_TABLE=""
HOLD_LINT=0

# A stop during a Mac fix return leaves a record in the git folder (fix_return.py).
# The next run in the worktree finishes it. Only a left record costs a Python call.
finish_mac_fix() {
    local record
    # An admission request writes no file.
    [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]] || return 0
    record="$(git rev-parse --git-path mac-fix.json 2>/dev/null)" || return 0
    [[ -e "$record" ]] || return 0
    verify_helper "$VERIFY_START_DIR/../mac_test/fix_return.py" finish --repo-root "$(git rev-parse --show-toplevel)"
}

VERIFY_ORIGINAL_ARGS=("$@")
VERIFY_SESSION_TEMP_INPUT=""
VERIFY_SESSION_TEMP_PID=""
VERIFY_SESSION_TEMP_PENDING=0
VERIFY_SESSION_TEMP_PREVIOUS_JOB=""
VERIFY_SESSION_TEMP_FD=""
VERIFY_SESSION_STEP_TEMP=""

first_free_fd() {
    local fd=$1
    while [[ -e "/dev/fd/$fd" || -L "/dev/fd/$fd" ]]; do
        fd=$((fd + 1))
    done
    printf '%s\n' "$fd"
}

open_verify_wait_gate() {
    local path=$1
    verify_helper "$VERIFY_START_DIR/verify_wait_state.py" create-fifo "$path" || return $?
    VERIFY_WAIT_GATE_WRITE=$(first_free_fd 74)
    if ! eval "exec $VERIFY_WAIT_GATE_WRITE<> "'"$path"'; then
        rm -f -- "$path"
        VERIFY_WAIT_GATE_WRITE=""
        return 1
    fi
    VERIFY_WAIT_GATE_READ=$(first_free_fd 74)
    if ! eval "exec $VERIFY_WAIT_GATE_READ< "'"$path"'; then
        eval "exec $VERIFY_WAIT_GATE_WRITE>&-"
        rm -f -- "$path"
        VERIFY_WAIT_GATE_WRITE="" VERIFY_WAIT_GATE_READ=""
        return 1
    fi
    rm -f -- "$path"
}

release_verify_wait_gate() {
    [[ -n "${VERIFY_WAIT_GATE_WRITE:-}" ]] || return 0
    printf '\n' >&"$VERIFY_WAIT_GATE_WRITE" || true
    eval "exec $VERIFY_WAIT_GATE_WRITE>&-"
    VERIFY_WAIT_GATE_WRITE=""
}

finish_verify_temp_allocation() {
    local latest_job=${!:-} pid=${VERIFY_SESSION_TEMP_PID:-} pending=${VERIFY_SESSION_TEMP_PENDING:-0}
    if [[ -z "$pid" && "$pending" == 1 && "$latest_job" != "$VERIFY_SESSION_TEMP_PREVIOUS_JOB" ]]; then
        pid=$latest_job
    fi
    if [[ -n "${VERIFY_SESSION_TEMP_INPUT:-}" ]]; then
        eval "exec $VERIFY_SESSION_TEMP_INPUT>&-"
        VERIFY_SESSION_TEMP_INPUT=""
    fi
    if [[ -n "$pid" ]]; then
        if [[ "$pending" == 1 ]]; then kill -TERM "$pid" 2>/dev/null || true; fi
        wait "$pid" 2>/dev/null || true
        VERIFY_SESSION_TEMP_PID=""
    fi
    VERIFY_SESSION_TEMP_PENDING=0
}

close_verify_session_temp() {
    finish_verify_temp_allocation
    if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then
        if [[ -n "$VERIFY_SESSION_STEP_TEMP" ]]; then
            "$PY" "$BUILD_HELPER_ROOT/direct/verify_temp.py" remove "$VERIFY_SESSION_STEP_TEMP" <&"$VERIFY_SESSION_TEMP_FD" || true
        fi
        eval "exec $VERIFY_SESSION_TEMP_FD<&-"
        VERIFY_SESSION_TEMP_FD=""
    fi
}

# Do not use "wait -f". Job control is off at each call, so -f adds nothing.
# In bash 5.3, a trap can delete the job record while the child record still
# reads alive. "wait -f" then calls wait_for again and again in C. Each call
# prints "wait_for: No record of process", and one core spins with no forks.
# A plain wait prints that line once and returns 127.
wait_for_verify_child() {
    local completed status
    while :; do
        status=0
        wait -p completed "$1" || status=$?
        # An interrupted wait returns a signal status without a completed child.
        if [[ -n "${completed:-}" ]] || (( status <= 128 )); then
            return "$status"
        fi
    done
}

wait_for_verify_step_group() {
    local status
    while [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; do
        (
            eval "exec $VERIFY_SESSION_TEMP_FD<&-"
            exec "$PY" "$BUILD_HELPER_ROOT/direct/verify_temp.py" wait-group "$1"
        ) &
        status=0
        wait_for_verify_child "$!" || status=$?
        # A signal stops only the helper, so start it again. A helper error ends the wait.
        (( status > 128 )) && continue
        (( status == 0 )) || printf 'verify.sh: the step group wait for group %s failed with status %s\n' "$1" "$status" >&2
        return "$status"
    done
}

open_verify_session_temp() {
    [[ -z "$VERIFY_SESSION_STEP_TEMP" ]] || return 0
    local output="" reply="" folder="" fd reason="the helper did not report a temporary folder"
    VERIFY_SESSION_TEMP_PREVIOUS_JOB=${!:-}
    VERIFY_SESSION_TEMP_PENDING=1
    coproc VERIFY_TEMP_LEASE {
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec 70>&- 71<&-
        exec "$PY" "$BUILD_HELPER_ROOT/direct/verify_temp.py" allocate "$VERIFY_REPO_ROOT"
    }
    VERIFY_SESSION_TEMP_PID=${VERIFY_TEMP_LEASE_PID:-}
    VERIFY_SESSION_TEMP_INPUT=${VERIFY_TEMP_LEASE[1]:-}
    output=${VERIFY_TEMP_LEASE[0]:-}
    if [[ -n "$output" ]] && IFS= read -r -u "$output" reply; then
        eval "exec $output<&-"
        case "$reply" in
            'ready '*)
                folder=${reply#ready }
                # Take the shell's lock before the allocator releases its lock.
                fd=$(first_free_fd 74)
                if eval "exec $fd<\"\$folder.lock\"" 2>/dev/null; then
                    VERIFY_SESSION_TEMP_FD=$fd
                    if "$PY" "$BUILD_HELPER_ROOT/direct/verify_temp.py" claim "$folder" <&"$fd"; then
                        VERIFY_SESSION_STEP_TEMP=$folder
                        VERIFY_SESSION_TEMP_PENDING=0
                        finish_verify_temp_allocation
                        return 0
                    fi
                    eval "exec $fd<&-"
                    VERIFY_SESSION_TEMP_FD=""
                fi
                reason="the temporary folder lock changed"
                ;;
            'fallback '*) reason=${reply#fallback }; VERIFY_SESSION_TEMP_PENDING=0 ;;
        esac
    fi
    finish_verify_temp_allocation
    local fallback
    fallback="$(verify_helper "$BUILD_FOLDERS_SCRIPT" run-temp-path "$UNIT_SESSION_DIR")" || fallback=""
    if [[ -n "$fallback" ]] && { [[ -d "$fallback" ]] || verify_helper "$BUILD_FOLDERS_SCRIPT" stable --run-temp "$UNIT_SESSION_DIR" >/dev/null 2>&1; }; then
        VERIFY_SESSION_STEP_TEMP=$fallback
    else
        VERIFY_SESSION_STEP_TEMP=${TMPDIR:-/tmp}
    fi
    printf 'verify.sh: using TMPDIR %s: %s\n' "$VERIFY_SESSION_STEP_TEMP" "$reason" >&2
}

# A flag, not an env prefix, so a call stays one plain command that the
# settings.json allow rule matches.
VERIFY_SESSION_TEMP_REQUESTED=0
if [[ "${1:-}" == "--session-dir" ]]; then
    export UNIT_SESSION_DIR="${2:?verify.sh --session-dir <dir> <command> ...}"
    shift 2
    VERIFY_SESSION_TEMP_REQUESTED=1
fi

CMD="${1:-}"
case "$CMD" in
    check|test|lint|doc|build|example|final|example-test) ;;
    *,*) ;;
    *) usage; exit 2 ;;
esac

# A native worker's command dies with its turn, and a worker that waits on
# one spends a model call per wait. A session stop (a move, a restart) ends
# every command in a Claude session's shell. So a call detaches: detached_runs.py
# runs this same call under a supervisor outside the caller's process group,
# returns at once, and sends the result to the caller as its next message (List 1079).
# A Claude call detaches only when its session typed it (--session-call); a call
# from another program, such as a Python gate, runs attached.
# Exit 3 means the caller is not a worker, unit director or showrunner, or the
# Claude session did not type the call; this call then runs attached.
# The detached run sets UNIT_DETACHED_RUN, so it does not detach again.
# A build call with --attached does not detach: its caller reads the binary line inline.
DETACHED_RUNS_SCRIPT="${VERIFY_DETACHED_RUNS_SCRIPT:-$BUILD_HELPER_ROOT/agents/detached_runs.py}"
# A pinned call whose copy went to the supervisor ends with the detach status.
finish_verify_detach() {
    local status="$1"
    if [[ -n "${VERIFY_SCRIPT_PIN:-}" && ! -f "$VERIFY_SCRIPT_PIN/.verify-owner" ]]; then
        exit "$status"
    fi
    case "$status" in
        0|125|126) exit "$status" ;;
        3) ;;
        *) echo "verify.sh: detached_runs.py could not detach this run (exit $status); running attached" >&2 ;;
    esac
}
remove_ended_verify_files
# A call can end before its run starts: it detaches, or its arguments are wrong. The traps of the run replace this one.
trap 'remove_verify_helper_lock; finish_verify_script_pin' EXIT
verify_helper --start
if [[ -z "${UNIT_DETACHED_RUN:-}" && -n "${CODEX_THREAD_ID:-}${CLAUDE_CODE_SESSION_ID:-}" && " ${*:2} " != *" --attached "* ]]; then
    VERIFY_SELF="$VERIFY_START_DIR/${BASH_SOURCE[0]##*/}"
    if [[ -n "${VERIFY_SCRIPT_REPO:-}" ]]; then VERIFY_SELF="$VERIFY_SCRIPT_REPO/scripts/direct/verify.sh"; fi
    DETACH_STATUS=0
    detach_item_args=()
    if [[ "${BUILDLOG_ITEM_SOURCE:-}" == SUBMITTED ]]; then detach_item_args+=(--item "$BUILDLOG_ITEM"); fi
    verify_helper "$DETACHED_RUNS_SCRIPT" start --session-call "$$" --label "verify.sh ${VERIFY_ORIGINAL_ARGS[*]-}" "${detach_item_args[@]}" -- \
        bash "$VERIFY_SELF" ${VERIFY_ORIGINAL_ARGS[@]+"${VERIFY_ORIGINAL_ARGS[@]}"} ${VERIFY_REPLACE_ARGS[@]+"${VERIFY_REPLACE_ARGS[@]}"} || DETACH_STATUS=$?
    finish_verify_detach "$DETACH_STATUS"
fi

resolve_verify_item() {
    if [[ -n "${BUILDLOG_ITEM:-}" && "$BUILDLOG_ITEM" != MISSING ]]; then return 0; fi
    local item args=()
    if [[ -n "${UNIT_SESSION_DIR:-}" ]]; then args+=(--session-dir "$UNIT_SESSION_DIR"); fi
    item=$(verify_helper "$STEP_COPIES_SCRIPT" resolve-item "${args[@]}") || return $?
    read -r BUILDLOG_ITEM BUILDLOG_ITEM_SOURCE <<< "$item"
    export BUILDLOG_ITEM BUILDLOG_ITEM_SOURCE
}
# Set the run identity after detachment so the run owns its queue place.
# shellcheck source=/dev/null
source "$VERIFY_START_DIR/../lib/buildlog_run.sh"
buildlog_initialize_run verify_helper "$STEP_RECORD_SCRIPT"

shift
if (( ${#VERIFY_VERBS[@]} || ${#VERIFY_STEP_LENGTHS[@]} )); then
    resolve_verify_item || exit $?
    run_verify_verbs
    exit 0
fi
if [[ "$CMD" == example-test ]]; then
    echo 'verify.sh: example-test is removed: examples carry no tests (user, 2026-10-04).' >&2
    exit 2
fi


# Status 101 permits repairs for lint findings and compile errors.
# A kill or a lint hold prevents repairs.
first_judgment_permits_repair() {
    [[ "$HOLD_LINT" == 0 && "$1" == 101 && "${RUN_LAST_ATTEMPT_KILLED:-0}" == 0 \
        && "${CLIPPY_DIAGNOSTICS_INCOMPLETE:-0}" == 0 ]] && ! grep -qE "process didn.t exit successfully:.*signal:" "$2"
}

publish_step_state() {
    local temporary
    if ! printf '%s' "$STEP_RECORD_TEXT" | cmp -s - "$STEP_RECORD_PATH"; then
        printf 'step record: cannot update step record: record missing or changed; step refused\n' >&2
        return 2
    fi
    temporary="${STEP_STATE_PATH%/*}/.step-${STEP_STATE_PATH##*/}-$RANDOM"
    if ! { printf '%s\n' "$*" > "$temporary" && mv -f -- "$temporary" "$STEP_STATE_PATH"; }; then
        rm -f -- "$temporary"
        return 2
    fi
}

step_state() {
    [[ "$STEP_RECORD_ACTIVE" == 1 ]] || return 0
    if [[ "${STEP_WRITES_TREE:-0}" == 1 ]]; then
        publish_step_state writes_tree "$@" || exit 2
    else
        publish_step_state "$@" || exit 2
    fi
}

remove_step_record() {
    if [[ "$STEP_RECORD_ACTIVE" == 1 ]]; then
        rm -f -- "$STEP_RECORD_PATH" "$STEP_STATE_PATH" "${STEP_STATE_PATH%/*}/.step-${STEP_STATE_PATH##*/}-"* || true
        STEP_RECORD_ACTIVE=0
    fi
}

# One classifier preserves signal retries and checks the failed crate for silent exits.
memory_kill_in_journal() {
    local started=$1 ended=$2 log=$3
    if [[ -n "${VERIFY_HELPER_INPUT:-}" ]]; then
        verify_helper "$VERIFY_START_DIR/memory_kill.py" "$started" "$ended" "$log"
    else
        "$PY" "$VERIFY_START_DIR/memory_kill.py" "$started" "$ended" "$log"
    fi
}

step_was_killed_for_memory() {
    local log=$1 started=$2 ended=$3
    memory_kill_in_journal "$started" "$ended" "$log"
}

step_writes_tree() {
    # The Mac fix pass writes the tree only through its key check in offload.py.
    [[ "${LINT_MAC_FIX:-0}" == 0 ]] || return 1
    if [[ "${1:-}" == env ]]; then
        shift
        while [[ "${1:-}" == *=* || "${1:-}" == -u ]]; do
            if [[ "$1" == -u ]]; then shift 2; else shift; fi
        done
    fi
    [[ "${1:-}" == cargo ]] || return 1
    shift
    if [[ "${1:-}" == +* ]]; then shift; fi
    case "${1:-}" in
        fmt) return 0 ;;
        mend|clippy)
            shift
            while (( $# )); do
                [[ "$1" != -- ]] || break
                [[ "$1" != --fix ]] || return 0
                shift
            done
            ;;
    esac
    return 1
}

finish_step_token() {
    local held_before=$1 status=$2
    if [[ "${TOKEN_USED:-0}" == 1 ]]; then
        sync_token_state
        if [[ "$held_before" == 0 ]] && ! release_token; then
            (( status != 0 )) || status=1
        fi
    fi
    return "$status"
}

run() {
    if [[ "${TOKEN_USED:-0}" == 1 ]]; then sync_token_state; fi
    local held_before=${TOKEN_HELD:-0} status=0 resume_coverage=0
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
        held_before=$VERIFY_WAIT_HELD_BEFORE
        if [[ -n "${VERIFY_COVERAGE_TARGET:-}" ]]; then resume_coverage=1; fi
    fi
    run_step "$@" || status=$?
    if (( resume_coverage )); then
        finish_coverage_watch
        record_coverage_result "$status"
        VERIFY_COVERAGE_TARGET=""
        VERIFY_COVERAGE_SOURCE_KEY=$VERIFY_COVERAGE_PARENT_KEY
        VERIFY_COVERAGE_OWNS_WATCH=$VERIFY_COVERAGE_PARENT_OWNS_WATCH
    fi
    finish_step_token "$held_before" "$status" || status=$?
    if [[ "${STEP_RECORD_ACTIVE:-0}" == 1 ]] && step_writes_tree "$@"; then
        step_state local_noncompiling
    fi
    if [[ "$status" != 0 && -n "${BUILDLOG_CHECK_FAILED_FILE:-}" && -f "$BUILDLOG_CHECK_FAILED_FILE" ]]; then
        exit "$status"
    fi
    # The EXIT trap reads this status: a return with it is a step failure.
    LAST_STEP_STATUS=$status
    return "$status"
}

run_step() {
    finish_local_step_wait() {
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
            cancel_tree_run
            : > "$TREE_WATCH_DIR/state.tree_changed.workload"
        fi
        if [[ -z "${RUN_STEP_SUPERVISOR_PID:-}" ]]; then wait_for_verify_step_group "$RUN_STEP_PID"; fi
        RUN_STEP_PID=""
        if [[ -n "$1" && "${CMD:-}" != doc ]]; then
            VERIFY_COPY_EXECUTED_TREE=$2
        fi
        if [[ -n "${PLACEMENT_GRANT_FILE:-}" && -e "$PLACEMENT_GRANT_FILE.outcome" ]]; then apply_placement_outcome; fi
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then cancel_tree_run; fi
        step_state local_noncompiling
    }
    run_local_step_child() {
        local step_log=$1
        shift
        if [[ -n "${VERIFY_SESSION_STEP_TEMP:-}" ]]; then
            export TMPDIR="$VERIFY_SESSION_STEP_TEMP"
        fi
        if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then
            eval "exec $VERIFY_SESSION_TEMP_FD<&-"
        fi
        # The step and all of its children use the run output streams.
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        set +m
        # Only the shell with the EXIT trap can use the completion pipe.
        if (
            if [[ ${verify_completion_fd:-} =~ ^[0-9]+$ ]]; then eval "exec $verify_completion_fd<&-"; fi
            step_token_before=${TOKEN_HELD:-0}
            if (( LINT_REPAIR_REUSED_GRANT )) || [[ "${LINT_MEND_WAIT:-0}" == 1 ]]; then
                BUILDLOG_PRELAUNCH_OUTCOME=abandon
            fi
            # The pipeline shell owns tokens taken during memory admission.
            trap 'status=$?; finish_step_token "$step_token_before" "$status"; exit $?' EXIT
            run_once "$@"
        ) 2>&1 | (
            if [[ ${verify_completion_fd:-} =~ ^[0-9]+$ ]]; then eval "exec $verify_completion_fd<&-"; fi
            tee "$step_log" ${CLIPPY_LOG:+"$CLIPPY_LOG"} ${MEND_LOG:+"$MEND_LOG"}
        ); then
            exit 0
        else
            exit "${PIPESTATUS[0]}"
        fi
    }
    save_verify_step_context() {
        VERIFY_WAIT_STEP=$(declare -p command cargo_index BUILDLOG_VERIFY_POSITION linux_coverage coverage_candidate \
            VERIFY_WAIT_DIR PINNED_TARGET HANA_GPU_LOCAL_LINT \
            BUILDLOG_VERIFY_VERB BUILDLOG_VERIFY_CALL BUILDLOG_VERIFY_TOTAL \
            attempt started step_log monitor LINT_REPAIR_REUSED_GRANT RUN_MEMORY_KILL_RETRY STEP_WRITES_TREE)
    }
    local verify_can_handoff=0
    if [[ -n "${VERIFY_STEP_CONTINUATION:-}" && -n "${VERIFY_ENTRY_SCRIPT:-}" &&
        ( "${FUNCNAME[1]:-}" == run || -n "${VERIFY_COVERAGE_TARGET:-}" ) && "$BASH_SUBSHELL" == 0 ]]; then
        verify_can_handoff=1
    fi
    local resumed_local_step=0
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
        local VERIFY_COPY_SOURCE=$VERIFY_COPY_SOURCE VERIFY_COPY_TREE=$VERIFY_COPY_TREE VERIFY_COPY_HEAD=$VERIFY_COPY_HEAD
        local -x BUILDLOG_STEP_PLAN=$BUILDLOG_STEP_PLAN
        local VERIFY_STEP_NUMBERED=$VERIFY_STEP_NUMBERED HANA_GPU_COST_ACTIVE=$HANA_GPU_COST_ACTIVE
        local -a HANA_GPU_COST_ARGS=("${HANA_GPU_COST_ARGS[@]}")
        eval "$VERIFY_WAIT_STEP"
        if [[ "$VERIFY_WAIT_KIND" == local-step ]]; then
            VERIFY_WAIT_RESTORING=0
            resumed_local_step=1
        fi
    else
        local -a command=("$@")
        local cargo_index=0 BUILDLOG_VERIFY_POSITION=1
        local linux_coverage=0 coverage_candidate=0
        local VERIFY_WAIT_DIR=${HOLD_WAIT_DIR:-}
        local PINNED_TARGET=${PINNED_TARGET:-} HANA_GPU_COST_ACTIVE=0
        local HANA_GPU_LOCAL_LINT=0
        local -a HANA_GPU_COST_ARGS=()
        STEP_PASSED_MAC_TARGET=""
        if [[ "${command[0]:-}" == env ]]; then
            cargo_index=1
            while :; do
                case "${command[cargo_index]:-}" in
                    -u) (( cargo_index += 2 )) ;;
                    *=*) (( cargo_index += 1 )) ;;
                    *) break ;;
                esac
            done
        fi
        if [[ "${command[cargo_index]:-}" == cargo ]]; then
            (( cargo_index += 1 ))
            if [[ "${command[cargo_index]:-}" == +* ]]; then (( cargo_index += 1 )); fi
            case "${CMD:-}:${command[cargo_index]:-}" in
                check:check|lint:clippy|lint:mend)
                    coverage_candidate=1
                    if [[ "${VERIFY_NATEDEV_FOLLOWUP:-0}" == 1 || -s "${NATEDEV_FOLLOWUP_FILE:-}" ]]; then linux_coverage=1; fi ;;
            esac
            case "${CMD:-}:${command[cargo_index]:-}" in
                final:nextest) BUILDLOG_VERIFY_POSITION=2 ;;
                lint:clippy) BUILDLOG_VERIFY_POSITION=${VERIFY_STEP_COUNT:-1} ;;
            esac
            case "${CMD:-}:${command[cargo_index]:-}" in
                lint:mend|lint:clippy|lint:fmt)
                    if [[ -n "$VERIFY_WAIT_DIR" ]]; then
                        VERIFY_WAIT_DIR="$HOLD_WAIT_DIR/wait-${command[cargo_index]}"
                    fi ;;
            esac
        fi
        if [[ "$CMD" == lint && "$PINNED_TARGET" == hana-gpu ]] &&
            { [[ "${command[cargo_index]:-}" == mend ]] ||
                { [[ "${command[cargo_index]:-}" == clippy ]] && step_writes_tree "$@"; }; }; then
            HANA_GPU_LOCAL_LINT=1
            coverage_candidate=0 linux_coverage=0
            local MAC_LEAVE_SETTINGS=""
        fi
        local -x BUILDLOG_VERIFY_VERB="${CMD:-}" BUILDLOG_VERIFY_CALL="${VERIFY_CALL_TEXT:-}"
        local -x BUILDLOG_VERIFY_TOTAL="${VERIFY_STEP_COUNT:-1}"
        export BUILDLOG_VERIFY_POSITION
        local -x BUILDLOG_STEP_PLAN="${BUILDLOG_STEP_PLAN:-}"
        local VERIFY_STEP_NUMBERED=0
        if [[ -n "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
            if buildlog_step_compiles "$@"; then
                local STEP_WRITES_TREE=0
                if step_writes_tree "$@"; then STEP_WRITES_TREE=1; fi
                route_compiling_step "$@"
                exit $?
            fi
            return 0
        fi
        if [[ -n "$VERIFY_WAIT_DIR" && "$VERIFY_WAIT_DIR" != "$HOLD_WAIT_DIR" ]]; then
            mkdir -p "$VERIFY_WAIT_DIR" || return $?
            local -x BUILDLOG_HOLD_WAIT_FILE="$VERIFY_WAIT_DIR/seconds"
        fi
        # A reservation for this call must not cover the next step's local waits.
        if [[ -n "${HOLD_WAIT_DIR:-}" && ( -s "$HOLD_WAIT_DIR/ssh-reservation" ||
                -s "$HOLD_WAIT_DIR/ssh-reservation.identity" ) ]]; then
            release_wait_claim || return $?
        fi
        # The second attempt after a memory stop asks the queue for room and calm pressure (List 888).
        local attempt status started ended step_log monitor=0 LINT_REPAIR_REUSED_GRANT=0 RUN_MEMORY_KILL_RETRY=0
        local STEP_WRITES_TREE=0
        local VERIFY_COPY_SOURCE="" VERIFY_COPY_TREE="" VERIFY_COPY_HEAD=""
        if [[ "${PLACEMENT_OUTCOME:-}" == unresolved ]] && buildlog_step_compiles "$@"; then
            build_check_record_failure "$PLACEMENT_CLEANUP_ERROR"
            return 2
        fi
        if step_writes_tree "$@"; then
            STEP_WRITES_TREE=1
            linux_coverage=0 coverage_candidate=0
            # Keep the call's decision for the next step.
            if [[ "${STEP_RECORD_ACTIVE:-0}" == 1 ]]; then
                step_state local_noncompiling
            fi
            # Both queue hooks must keep this step in the original tree.
            local LINT_QUEUE_LEAVE_HOOK=false BUILDLOG_MAC_IDLE_HOOK=false
            export LINT_QUEUE_LEAVE_HOOK BUILDLOG_MAC_IDLE_HOOK
        fi
        if [[ "${LINT_MEND_WAIT:-0}" == 1 && "$STEP_WRITES_TREE" == 1 && -n "$MAC_LEAVE_SETTINGS" ]] \
                && STEP_WRITES_TREE=0 step_can_retry; then
            local admission=0
            check_routing_hold || admission=$?
            if (( admission == 10 )); then
                HOLD_LINT=1
                : > "$HOLD_WAIT_DIR/lint-held"
                return "$LINT_LEFT_QUEUE_STATUS"
            fi
            (( admission == 0 )) || return "$admission"
        fi
        RUN_LAST_ATTEMPT_KILLED=0
        step_log="$(mktemp "${HOLD_WAIT_DIR:-${TMPDIR:-/tmp}}/step-output.XXXXXX")"
        if buildlog_step_compiles "$@"; then
            if [[ "$PINNED_TARGET" == hana-gpu && "$HANA_GPU_LOCAL_LINT" == 0 ]]; then HANA_GPU_COST_ACTIVE=1; fi
            if [[ "${CMD:-}" == doc && -n "${DOC_REPO_TOP:-}" && "${BUILDLOG_PREPARED_COPY:-}" != "$DOC_REPO_TOP" ]]; then
                VERIFY_COPY_SOURCE=$DOC_REPO_TOP
            elif [[ "$STEP_WRITES_TREE" == 0 && -n "${COPIES_STEP_SOURCE:-}" &&
                    "$(git rev-parse --show-toplevel)" == "$COPIES_STEP_SOURCE" ]]; then
                VERIFY_COPY_SOURCE=$COPIES_STEP_SOURCE
            fi
        fi
        attempt=1
    fi
    while :; do
        if (( resumed_local_step )); then
            resumed_local_step=0
            if [[ ! -r "$VERIFY_WAIT_STATUS_PATH" ]] || ! read -r status < "$VERIFY_WAIT_STATUS_PATH" ||
                [[ ! "$status" =~ ^[0-9]+$ ]]; then
                status=2
            fi
            rm -f -- "$VERIFY_WAIT_STEP_WORKER" "$VERIFY_WAIT_STATUS_PATH"
        else
            LINT_REPAIR_REUSED_GRANT=0
            if [[ -f "${HOLD_WAIT_DIR:-/nonexistent}/lint-held" ]]; then HOLD_LINT=1; fi
            if (( verify_can_handoff )); then
                VERIFY_WAIT_COMMAND=("$@")
                VERIFY_WAIT_HELD_BEFORE=${held_before:-0}
                save_verify_step_context
            fi
            if buildlog_step_compiles "$@"; then
                route_compiling_step "$@" || { status=$?; finish_hana_gpu_cost; rm -f "$step_log"; return "$status"; }
                finish_hana_gpu_cost
                if [[ "$STEP_RAN_ON_MAC" == 1 ]]; then
                    rm -f "$step_log"
                    if (( coverage_candidate )) && [[ "${LINT_MAC_FIX:-0}" == 0 ]] && needs_natedev_followup; then
                        local VERIFY_COVERAGE_TARGET=$BUILDLOG_TARGET
                        # The formatted lint pass can own a watch across several steps.
                        local VERIFY_COVERAGE_PARENT_KEY=${VERIFY_COVERAGE_SOURCE_KEY:-}
                        local VERIFY_COVERAGE_PARENT_OWNS_WATCH=${VERIFY_COVERAGE_OWNS_WATCH:-0}
                        step_state local_noncompiling
                        PLACEMENT_EPISODE="" PLACEMENT_OUTCOME=""
                        status=0
                        judge_coverage_tree "$MAC_COVERAGE_SOURCE_KEY" run_natedev_followup run_step "$@" || status=$?
                        record_coverage_result "$status"
                        return "$status"
                    fi
                    return 0
                fi
                if [[ "${LINT_MAC_FIX:-0}" == 1 ]]; then rm -f "$step_log"; return "$LINT_LEFT_QUEUE_STATUS"; fi
            fi
            if buildlog_step_compiles "$@"; then
                if [[ -n "${VERIFY_COVERAGE_SOURCE_KEY:-}" ]]; then require_coverage_source; fi
                if [[ "$CMD" == doc ]]; then
                    BUILDLOG_TREE="${DOC_SOURCE_KEY:-$BUILDLOG_TREE}"
                fi
                step_state on_natedev
            else
                local verify_resume_token=$verify_can_handoff
                acquire_token local || { status=$?; rm -f "$step_log"; return "$status"; }
                record_token_wait
                step_state local_noncompiling
            fi
            export BUILDLOG_TARGET=natedev
            if [[ "${VERIFY_SESSION_TEMP_REQUESTED:-0}" == 1 && "${MAC_ONLY:-0}" == 0 ]] && buildlog_step_compiles "$@"; then
                open_verify_session_temp
            fi
            started="$(date '+%Y-%m-%d %H:%M:%S %z')"
            monitor=0
            [[ $- != *m* ]] || monitor=1
            local verify_completion_fd=""
            local supervise_step=0
            if (( verify_can_handoff )) && [[ -r "$VERIFY_START_DIR/verify_wait_child.sh" ]]; then
                supervise_step=1
            elif [[ "$BASH_SUBSHELL" == 0 && -n "${VERIFY_HELPER_PID:-}" ]]; then
                # A step without a supervisor sends its own completion signal.
                if [[ -z "${VERIFY_FAST_READ_S:-}" ]]; then
                    VERIFY_FAST_READ_S=$(source "$VERIFY_START_DIR/../lib/conf.sh" && conf_value waits size.fast.seconds) || return 2
                fi
                verify_completion_fd=$(first_free_fd 74)
                eval "exec $verify_completion_fd<> <(:)"
            fi
            # The step group stays in the caller's session for guardian cleanup.
            RUN_STEP_PREVIOUS_JOB=${!:-}
            RUN_STEP_LAUNCHING=1
            local step_worker="" step_result="" step_ready_fd="" step_stdout_fd step_stderr_fd
            local RUN_STEP_SUPERVISOR_PID=""
            local VERIFY_WAIT_GATE_READ="" VERIFY_WAIT_GATE_WRITE=""
            if (( supervise_step )); then
                step_worker=$(mktemp "$HOLD_WAIT_DIR/step-worker.XXXXXX") || return $?
                step_result=$step_worker.status
                if ! open_verify_wait_gate "$step_worker.start"; then
                    rm -f -- "$step_worker"
                    return 2
                fi
                if ! save_verify_wait_state "$step_worker" ||
                    ! printf 'set -euo pipefail\nIFS= read -r -u %s _ || exit 2\nexec %s<&-\n' \
                        "$VERIFY_WAIT_GATE_READ" "$VERIFY_WAIT_GATE_READ" >> "$step_worker" ||
                    ! printf 'exec %s>&- 70>&- 71<&-\nunset VERIFY_HELPER_INPUT VERIFY_HELPER_OUTPUT\n' \
                        "$VERIFY_WAIT_GATE_WRITE" >> "$step_worker" ||
                    ! printf 'SECONDS=%q\nrun_local_step_child ' "$SECONDS" >> "$step_worker" ||
                    ! printf '%q ' "$step_log" "$@" >> "$step_worker" ||
                    ! printf '\n' >> "$step_worker"; then
                    eval "exec $VERIFY_WAIT_GATE_READ<&- $VERIFY_WAIT_GATE_WRITE>&-"
                    rm -f -- "$step_worker"
                    return 2
                fi
                step_stdout_fd=$(first_free_fd 74)
                eval "exec $step_stdout_fd>&1"
                step_stderr_fd=$(first_free_fd 74)
                eval "exec $step_stderr_fd>&2"
                step_ready_fd=$(first_free_fd 74)
                set -m
                eval "exec $step_ready_fd< "'<(
                    # Replace the gate writer with a copy of the PID pipe.
                    eval "exec $VERIFY_WAIT_GATE_WRITE>&1"
                    if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
                    [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                    VERIFY_GROUP_WAIT_PY="${VERIFY_SESSION_TEMP_FD:+$PY}" \
                        VERIFY_GROUP_WAIT_SCRIPT="$BUILD_HELPER_ROOT/direct/verify_temp.py" \
                        exec "$BASH" "$VERIFY_START_DIR/verify_wait_child.sh" "$step_result" 1 \
                        "$step_stdout_fd" "$step_stderr_fd" "$BASH" "$step_worker"
                )'
                RUN_STEP_SUPERVISOR_PID=$!
                eval "exec $VERIFY_WAIT_GATE_READ<&-"
                if [[ "$monitor" == 0 ]]; then set +m; fi
                if ! IFS= read -r -u "$step_ready_fd" RUN_STEP_PID; then
                    eval "exec $step_ready_fd<&- $step_stdout_fd>&- $step_stderr_fd>&- $VERIFY_WAIT_GATE_WRITE>&-"
                    RUN_STEP_LAUNCHING=0
                    return 2
                fi
                eval "exec $step_stdout_fd>&- $step_stderr_fd>&-"
                verify_completion_fd=$step_ready_fd
                step_ready_fd=""
            else
                set -m
                (
                    if [[ -n "$verify_completion_fd" ]]; then
                        trap 'printf "\n" >&"$verify_completion_fd"' EXIT
                        exec 70>&- 71<&-
                        VERIFY_HELPER_INPUT="" VERIFY_HELPER_OUTPUT=""
                    fi
                    run_local_step_child "$step_log" "$@"
                ) &
                RUN_STEP_PID=$!
                if [[ "$monitor" == 0 ]]; then set +m; fi
            fi
            RUN_STEP_LAUNCHING=0
            if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
                printf 'group %s%s\n' "$RUN_STEP_PID" "${RUN_STEP_SUPERVISOR_PID:+ $RUN_STEP_SUPERVISOR_PID}" > "$TREE_WATCH_DIR/state.tree_changed.workload"
                cancel_tree_run
            fi
            # The Mac copy watcher reads the step group and log here.
            if [[ -n "${VERIFY_STEP_INFO_FILE:-}" ]]; then
                printf 'pgid=%s\nlog=%s\n' "$RUN_STEP_PID" "$step_log" > "$VERIFY_STEP_INFO_FILE.new"
                mv -f "$VERIFY_STEP_INFO_FILE.new" "$VERIFY_STEP_INFO_FILE"
            fi
            status=0
            if [[ -n "$RUN_STEP_SUPERVISOR_PID" ]]; then
                save_verify_step_context
                local VERIFY_WAIT_STEP_WORKER=$step_worker
                exec_verify_wait local-step "$RUN_STEP_SUPERVISOR_PID" "$step_result" || release_verify_wait_gate
                eval "exec $verify_completion_fd<&-"
                wait_for_verify_child "$RUN_STEP_SUPERVISOR_PID" || status=$?
                rm -f -- "$step_worker" "$step_result"
            else
                if [[ -n "$verify_completion_fd" ]]; then
                    IFS= read -r -t "$VERIFY_FAST_READ_S" -u "$verify_completion_fd" _ || stop_verify_helper
                    eval "exec $verify_completion_fd<&-"
                fi
                wait_for_verify_child "$RUN_STEP_PID" || status=$?
            fi
            if [[ "$BASH_SUBSHELL" == 0 && -n "${VERIFY_HELPER_LOCK:-}" ]]; then verify_helper --start; fi
        fi
        finish_local_step_wait "$VERIFY_COPY_SOURCE" "$VERIFY_COPY_TREE"
        if [[ "$status" == 0 ]]; then
            RUN_LAST_ATTEMPT_KILLED=0
            rm -f "$step_log"
            return 0
        fi
        if [[ "${PLACEMENT_OUTCOME:-}" == unresolved ]]; then
            rm -f "$step_log"
            return "$status"
        fi
        # A repairable tool failure may continue a lint pass. A failed check
        # must end the call even when that tool's caller handles failures.
        if [[ -n "${BUILDLOG_CHECK_FAILED_FILE:-}" && -f "$BUILDLOG_CHECK_FAILED_FILE" ]]; then
            rm -f "$step_log"
            return "$status"
        fi
        # A Mac copy that finished first stopped this step: no memory retry.
        if [[ -n "${VERIFY_STEP_INFO_FILE:-}" && -e "$VERIFY_STEP_INFO_FILE.stopped" ]]; then
            rm -f "$step_log"
            return "$status"
        fi
        if [[ "$status" == "$LINT_LEFT_QUEUE_STATUS" && "${LINT_MEND_WAIT:-0}" == 1 ]]; then
            HOLD_LINT=1
            : > "$HOLD_WAIT_DIR/lint-held"
            rm -f "$step_log"
            return "$status"
        fi
        if buildlog_step_compiles "$@" && { [[ "$status" == "$LINT_LEFT_QUEUE_STATUS" ]] || step_stopped_by_hold; }; then
            if [[ "$CMD" == doc ]]; then
                rm -f "$step_log"
                return "$status"
            fi
            if [[ "$status" != "$LINT_LEFT_QUEUE_STATUS" ]]; then
                echo 'verify.sh: natedev hold stopped this step; choosing its target again.' >&2
            fi
            status=0
            run "$@" || status=$?
            rm -f "$step_log"
            return "$status"
        fi
        ended="$(date '+%Y-%m-%d %H:%M:%S %z')"
        RUN_LAST_ATTEMPT_KILLED=0
        if grep -qaE 'SIGKILL|signal: 9' "$step_log"; then
            RUN_LAST_ATTEMPT_KILLED=1
        fi
        if ! step_was_killed_for_memory "$step_log" "$started" "$ended"; then
            if (( linux_coverage )); then printf 'verify.sh: %s failed on natedev (exit %s).\n' "${command[cargo_index]}" "$status" >&2; fi
            rm -f "$step_log"
            return "$status"
        fi
        RUN_LAST_ATTEMPT_KILLED=1
        if [[ -n "${MEM_KILL_FILE:-}" ]]; then
            printf x >> "$MEM_KILL_FILE"
        fi
        if (( attempt == 2 )); then
            [[ -z "${MEM_KILL_FILE:-}" ]] || : > "${MEM_KILL_FILE}.stopped"
            echo "killed for memory twice: $*" >&2
            if (( linux_coverage )); then printf 'verify.sh: %s failed on natedev (exit 137).\n' "${command[cargo_index]}" >&2; fi
            rm -f "$step_log"
            return 137
        fi
        echo "killed for memory: $*; retrying once" >&2
        : > "$step_log"
        attempt=2
        RUN_MEMORY_KILL_RETRY=1
    done
}

# Workspace members with a file that differs from HEAD: staged, unstaged,
# deleted, or new and not ignored. A phase commits nothing before its
# checkpoint, so HEAD is where the phase started and this is the whole phase's
# work, not its last edit. A file belongs to the member whose folder holds it,
# the deepest one when members nest; a file outside every member (the root
# manifest, Cargo.lock, docs/) adds none. Used only for fmt scope.
CHANGED_MEMBERS_PY='
import json
import os
import subprocess
import sys


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True)
    if result.returncode != 0:
        print("verify.sh: git " + " ".join(args) + " failed: " + result.stderr.strip(), file=sys.stderr)
        sys.exit(2)
    return result.stdout


meta = json.load(sys.stdin)
members = set(meta["workspace_members"])
roots = sorted(
    (
        (os.path.realpath(os.path.dirname(package["manifest_path"])), package["name"])
        for package in meta["packages"]
        if package["id"] in members
    ),
    key=lambda root: len(root[0]),
    reverse=True,
)
top = os.path.realpath(git("rev-parse", "--show-toplevel").strip())
paths = git("-C", top, "diff", "--name-only", "--no-renames", "-z", "HEAD").split("\0")
paths += git("-C", top, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
changed = set()
for path in filter(None, paths):
    full = os.path.join(top, path)
    for root, name in roots:
        if full.startswith(root + os.sep):
            changed.add(name)
            break
print("\n".join(sorted(changed)))
'

# The pass-record key (see the header). argv is the files whose content counts,
# then `--`, then the call's words. The tree part is HEAD's tree plus the content
# of every path that differs from it, staged, unstaged, deleted, or new and not
# ignored; it writes no git objects. Any failure prints nothing, and an empty
# key turns the record off for that run.
#
# A `test` key (argv starting `--package <name>`, cargo metadata on stdin)
# holds only the paths that package's tests are built from: its own folder and
# those of the members it depends on by path, transitively; every member's
# Cargo.toml, since workspace feature resolution reads them all; and every path
# outside the members (the root manifest, Cargo.lock, .cargo/). Each counts by
# its git mode and blob id, from HEAD or from the file when it differs, so a
# phase that edits or commits another member in the same worktree leaves the
# key alone (two phases side by side, 2026-10-17). A test that reads a file in
# an unrelated member's folder is not keyed on it.
TREE_WATCH_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tree_watch.py"

set_gate_metadata() {
    export BUILDLOG_OUTPUT_ROOTS=""
    if ! (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        cargo metadata --no-deps --format-version 1
    ) > "$GATE_METADATA_FILE"; then
        rm -f -- "$GATE_METADATA_FILE"
        return 1
    fi
    BUILDLOG_OUTPUT_ROOTS="$(verify_helper --stdin "$VERIFY_START_DIR/../buildlog/step_context.py" output-roots \
        < "$GATE_METADATA_FILE" 2>/dev/null)" || BUILDLOG_OUTPUT_ROOTS=""
}

# Read the metadata once. Later requests use the shell values.
# Validate dev features before Cargo. Find changed members after mend.
METADATA_READY=0
load_metadata() {
    [[ "$METADATA_READY" == 0 ]] || return 0
    local values features="" kind="" name="" valid=1
    local requests=() words=("${ARGS[@]:1}")
    local package="${ARGS[0]:-}" index word
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then
        for name in "${VERIFY_TEST_PACKAGES[@]}"; do
            requests+=("member:$name")
        done
        if [[ "${CHECK_UNTESTED_EXAMPLES:-0}" == 1 ]]; then
            for name in "${VERIFY_TEST_PACKAGES[@]}"; do
                requests+=("untested-examples:$name")
            done
        fi
    elif [[ "${CHECK_UNTESTED_EXAMPLES:-0}" == 1 ]]; then
        requests+=("untested-examples:$EXAMPLE_SCOPE")
    fi
    case "$CMD" in
        check|build|test|final) if [[ -n "$package" ]]; then requests+=("member:$package"); fi ;;
        lint)
            if [[ -n "$package" ]]; then requests+=("member:$package"); fi
            requests+=(workspace-root)
            ;;
        example) if [[ -n "$package" ]]; then requests+=("member:$package"); fi; if [[ -n "$EXAMPLE_NAME" ]]; then requests+=("example-features:$package:$EXAMPLE_NAME"); fi ;;
        doc) if [[ -n "$package" ]]; then requests+=("member:$package"); fi; requests+=(target-directory) ;;
    esac
    case "$CMD" in
        test)
            for ((index=0; index<${#words[@]}; index++)); do
                if [[ "${words[index]}" == --features ]]; then
                    features="${words[index+1]:-}"
                fi
            done
            features="$(merge_dev_features "$features")"
            features="$(qualify_features "$package" "$features")"
            if [[ "${VERIFY_MULTI_TEST:-0}" != 1 ]]; then requests+=("test-targets:$package:$features"); fi
            ;;
        build)
            # Match take_build_args without emitting its usage error early:
            # the existing member check still wins over malformed arguments.
            while [[ ${#words[@]} -gt 0 ]]; do
                word=${words[0]}
                case "$word" in
                    --bin|--example)
                        if [[ -n "$kind" || -z "${words[1]:-}" || "${words[1]:-}" == --* ]]; then
                            valid=0; break
                        fi
                        kind=${word#--}; name=${words[1]}; words=("${words[@]:2}")
                        ;;
                    --release) words=("${words[@]:1}") ;;
                    --features)
                        if [[ -z "${words[1]:-}" ]]; then valid=0; break; fi
                        words=("${words[@]:2}")
                        ;;
                    *) valid=0; break ;;
                esac
            done
            if [[ "$valid" == 1 ]]; then requests+=("build-targets:$package:$kind:$name"); fi
            ;;
    esac
    if [[ ! -s "$GATE_METADATA_FILE" ]]; then set_gate_metadata || exit 2; fi
    values="$(verify_helper --stdin "$VERIFY_METADATA_SCRIPT" "${requests[@]}" < "$GATE_METADATA_FILE")" || exit 2
    eval "$values"
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then
        # Each answer assigns TEST_TARGETS. Combine the flags before the next answer.
        local combined="" flag target=""
        for name in "${VERIFY_TEST_PACKAGES[@]}"; do
            values="$(verify_helper --stdin "$VERIFY_METADATA_SCRIPT" "test-targets:$name:$features" < "$GATE_METADATA_FILE")" || exit 2
            eval "$values"
            while IFS= read -r word; do
                if [[ -n "$target" ]]; then
                    flag="$target"$'\n'"$word"
                    target=""
                else
                    case "$word" in
                        --test|--bin|--bench) target=$word; continue ;;
                        *) flag=$word ;;
                    esac
                fi
                if [[ $'\n'"$combined"$'\n' != *$'\n'"$flag"$'\n'* ]]; then
                    combined+="${combined:+$'\n'}$flag"
                fi
            done <<< "$TEST_TARGETS"
        done
        TEST_TARGETS=$combined
    fi
    METADATA_READY=1
}

require_member() {
    load_metadata
}

if [[ "$CMD" == lint ]]; then
require_taplo() {
    if ! command -v taplo >/dev/null 2>&1; then
        echo "taplo is required" >&2
        exit 2
    fi
}

workspace_taplo() {
    report_workspace_taplo_files() (
        local status=$1 index file file_status
        shift
        [[ "$status" == 1 && "${1:-}" == --check ]] || return 0
        for index in "${!VERIFY_TAPLO_PATTERNS[@]}"; do
            file_status=0
            run taplo fmt "$@" -- "${VERIFY_TAPLO_PATTERNS[index]}" >/dev/null 2>&1 || file_status=$?
            if (( file_status == 1 )); then
                file=${VERIFY_TAPLO_FILES[index]}
                printf 'verify.sh: %s: TOML is invalid or not properly formatted.\n' "${file//$'\n'/\\n}" >&2
            fi
        done
        return 0
    )
    run_workspace_taplo() {
        # Explicit paths retain Taplo's include/exclude rules and omit untracked files.
        cd "$(git rev-parse --show-toplevel)" || return
        local listing file pattern character index status=0
        listing="$(mktemp "$HOLD_WAIT_DIR/toml-files.XXXXXX")" || return
        if ! git ls-files -z -- '*.toml' > "$listing"; then
            rm -f "$listing"
            return 1
        fi
        while IFS= read -r -d '' file; do
            # Taplo expands arguments as globs, even after --. Select each literal path.
            pattern=""
            for ((index=0; index<${#file}; index++)); do
                character=${file:index:1}
                case "$character" in
                    '['|']'|'*'|'?') pattern+="[$character]" ;;
                    *) pattern+="$character" ;;
                esac
            done
            VERIFY_TAPLO_FILES+=("$file")
            VERIFY_TAPLO_PATTERNS+=("$pattern")
        done < "$listing"
        rm -f "$listing"
        # No paths means a repository scan to Taplo, so skip the empty set.
        (( ${#VERIFY_TAPLO_PATTERNS[@]} )) || return 0
        # Format the copy, but judge the worktree that CI will receive.
        if [[ -n "${LINT_COPY_TREE:-}" && "${1:-}" != --check ]]; then
            cd "$LINT_COPY_TREE" || return
        fi
        run taplo fmt "$@" -- "${VERIFY_TAPLO_PATTERNS[@]}" || status=$?
        report_workspace_taplo_files "$status" "$@"
        return "$status"
    }

    workspace_taplo_status() {
        local status=$1
        if [[ "$status" != 0 && "$2" == --check ]]; then
            echo 'verify.sh: TOML check failed; files can be invalid or not properly formatted.' >&2
        fi
        if (( status != 0 )) && [[ -n "${HOLD_WAIT_DIR:-}" && -s "$HOLD_WAIT_DIR/ssh-reservation.identity" ]]; then
            CLAIM_GIVE_BACK_FAILED=1
        fi
        return "$status"
    }

    finish_resumed_workspace_taplo() {
        local status=0
        report_workspace_taplo_files "$1" "$VERIFY_TAPLO_MODE"
        cd -- "$VERIFY_TAPLO_DIRECTORY" || exit $?
        workspace_taplo_status "$1" "$VERIFY_TAPLO_MODE" || status=$?
        "$VERIFY_TAPLO_CONTINUATION" "$status"
    }

    local -a VERIFY_TAPLO_FILES=() VERIFY_TAPLO_PATTERNS=()
    local status=0
    if [[ -z "${VERIFY_STEP_CONTINUATION:-}" ]]; then
        (run_workspace_taplo "$@") || status=$?
        workspace_taplo_status "$status" "${1:-}"
        return
    fi
    local VERIFY_TAPLO_CONTINUATION=$VERIFY_STEP_CONTINUATION
    local VERIFY_TAPLO_DIRECTORY=$PWD VERIFY_TAPLO_MODE=${1:-}
    local VERIFY_STEP_CONTINUATION=finish_resumed_workspace_taplo
    local VERIFY_STEP_RESTORE=${VERIFY_STEP_RESTORE:-} variable
    for variable in TOKEN_HELD TOKEN_WAITED TOKEN_FIRST_WAIT_DONE TOKEN_WAIT_ENTRY \
        STEP_PASSED_MAC_TARGET BUILDLOG_TARGET RUN_LAST_ATTEMPT_KILLED LAST_STEP_STATUS; do
        VERIFY_STEP_RESTORE+=$'\n'$(declare -p "$variable" 2>/dev/null || printf 'unset %s' "$variable")
    done
    local TOKEN_HELD=${TOKEN_HELD:-0} TOKEN_WAITED=${TOKEN_WAITED:-0}
    local TOKEN_FIRST_WAIT_DONE=${TOKEN_FIRST_WAIT_DONE:-0} TOKEN_WAIT_ENTRY=${TOKEN_WAIT_ENTRY:-}
    local STEP_PASSED_MAC_TARGET=${STEP_PASSED_MAC_TARGET:-} BUILDLOG_TARGET=${BUILDLOG_TARGET:-}
    local RUN_LAST_ATTEMPT_KILLED=${RUN_LAST_ATTEMPT_KILLED:-0} LAST_STEP_STATUS=${LAST_STEP_STATUS:-0}
    run_workspace_taplo "$@" || status=$?
    cd -- "$VERIFY_TAPLO_DIRECTORY" || exit $?
    workspace_taplo_status "$status" "$VERIFY_TAPLO_MODE"
}

fi

if [[ "$CMD" == example ]]; then
example_features() {
    load_metadata
    printf '%s\n' "$EXAMPLE_FEATURES"
}

TEST_SELECTION=()
fi

take_test_targets() {
    local word
    load_metadata
    while IFS= read -r word; do
        if [[ -n "$word" ]]; then
            TEST_SELECTION+=("$word")
        fi
    done <<< "$TEST_TARGETS"
}

# Qualify each feature name in a comma list with the package, leaving names
# that already carry a `/` (dep/feature, member/feature) as written. Under
# --workspace an unqualified name turns the feature on in every selected member
# that defines one by that name, and test-support and test each exist in two.
qualify_features() {
    local pkg="$1" list="$2" name out=""
    local IFS=,
    for name in $list; do
        [[ -z "$name" ]] && continue
        [[ -z "$pkg" || "$name" == */* ]] || name="$pkg/$name"
        if [[ -n "${DEV_FEATURES:-}" ]]; then
            case ",$out," in *",$name,"*) continue ;; esac
        fi
        out="${out:+$out,}$name"
    done
    printf '%s' "$out"
}

# With no dev list, retain the caller's exact feature list.
merge_dev_features() {
    local list="$1" name out="" dev="${DEV_FEATURES:-}"
    if [[ -z "$dev" ]]; then
        printf '%s' "$list"
        return
    fi
    local IFS=,
    for name in ${list:+$list,}$dev; do
        [[ -z "$name" ]] && continue
        case ",$out," in *",$name,"*) continue ;; esac
        out="${out:+$out,}$name"
    done
    printf '%s' "$out"
}

# `build` arguments: at most one of --bin or --example, --release, and
# --features in any order. An example's required features join the list.
BUILD_ARGS=()
BUILD_BINARIES=()
BUILD_PROFILE_DIR=debug
BUILD_TARGET_DIR=""
if [[ "$CMD" == build ]]; then
take_build_args() {
    local kind="" name="" features="" line words
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --bin|--example)
                if [[ -n "$kind" || -z "${2:-}" || "${2:-}" == --* ]]; then
                    usage
                    exit 2
                fi
                kind=${1#--}
                name=$2
                shift 2
                ;;
            --release)
                BUILD_PROFILE_DIR=release
                shift
                ;;
            --features)
                if [[ -z "${2:-}" ]]; then
                    usage
                    exit 2
                fi
                features=$2
                shift 2
                ;;
            *)
                usage
                exit 2
                ;;
        esac
    done
    words="$BUILD_TARGETS"
    while IFS= read -r line; do
        case "$line" in
            "select "*) BUILD_ARGS+=("${line#select }") ;;
            "features "*) features="${features:+$features,}${line#features }" ;;
            "binary "*) BUILD_BINARIES+=("${line#binary }") ;;
            "target "*) BUILD_TARGET_DIR="${line#target }" ;;
        esac
    done <<< "$words"
    if [[ "$BUILD_PROFILE_DIR" == release ]]; then
        BUILD_ARGS+=(--release)
    else
        features="$(merge_dev_features "$features")"
    fi
    if [[ -n "$features" ]]; then
        BUILD_ARGS+=(--features "$(qualify_features "$PKG" "$features")")
    fi
}

# One `binary: <path>` line per binary the build made, for the caller to launch.
print_built_binaries() {
    local binary path target=$BUILD_TARGET_DIR copy=0
    # The Hana GPU box ends with its step, so no binary path stays to print.
    if [[ "${STEP_ASSIGNED_TARGET:-}" == hana-gpu || "${STEP_ASSIGNED_TARGET:-}" == cargo-aws ]]; then return 0; fi
    # A step in a numbered copy builds in the copy's own target folder.
    if [[ -s "$STEP_COPY_TARGET_FILE" ]]; then target="$(< "$STEP_COPY_TARGET_FILE")" copy=1; fi
    for binary in "${BUILD_BINARIES[@]}"; do
        path="${target}/${BUILD_PROFILE_DIR}/${binary}"
        if [[ "$STEP_RAN_ON_MAC" == 1 ]]; then
            printf 'binary: %s:%s/%s/%s\n' "$BUILDLOG_TARGET" "$REMOTE_BUILD_TARGET_DIR" "$BUILD_PROFILE_DIR" "$binary"
        elif [[ -x "$path" ]]; then
            echo "binary: $path"
            if [[ "$copy" == 1 ]]; then
                echo "verify.sh: ${path} is in a numbered copy; the next build in that copy can replace it." >&2
            fi
        else
            echo "verify.sh: cargo build passed but made no ${path}" >&2
            exit 1
        fi
    done
}

fi

# Use the same safe characters and single quotes as shlex.join.
format_verify_call() {
    local LC_ALL=C arg
    VERIFY_CALL_TEXT=verify
    if [[ "${1:-}" == --session-dir ]]; then shift 2; fi
    for arg in "$@"; do
        case "$arg" in
            ''|*[!a-zA-Z0-9_@%+=:,./-]*)
                arg="'${arg//\'/\'\"\'\"\'}'"
                ;;
        esac
        VERIFY_CALL_TEXT+=" $arg"
    done
}
format_verify_call "${VERIFY_ORIGINAL_ARGS[@]}"
VERIFY_STEP_COUNT=$(verify_step_count "$CMD")

parse_routing_arguments "$@"
report_missing_machine_pin_answer
parse_command_arguments "${ARGS[@]}"
resolve_verify_item || exit $?
set -- ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"}
if [[ "$CMD" == final && -z "$VERIFY_PACKAGE" && -z "$PINNED_TARGET" && "$MAC_ONLY" == 0 && "$LOCAL_ONLY" == 0 ]]; then
    if [[ -n "$GPU_TEST_MODE" ]]; then
        export VERIFY_STATE_DIR="${VERIFY_STATE_DIR:-$HOME/.local/state/verify}/gpu-tests-$GPU_TEST_MODE-$GPU_TEST_KEY"
    fi
    FINAL_PASS_START="$("$PY" "$FINAL_PASS_SCRIPT" start "${BASH_SOURCE[0]}")"
    trap 'final_status=$?; finish_verify_run "$final_status"; finish_verify_script_pin; exit "$final_status"' EXIT
fi
# Lint finishes a stopped Mac fix after it reads its start state, so it can name the files.
# In a list that starts at a commit, each other command leaves the fix for lint.
if [[ "$CMD" != lint && "${VERIFY_LINT_START:-}" != "$PPID:"?* ]]; then finish_mac_fix || exit 2; fi
# invoke.sh reads prebuild declarations from the same manifest.
LINT_WORKSPACE_MANIFEST="$(git rev-parse --show-toplevel 2>/dev/null || pwd)/Cargo.toml"
VERIFY_SETUP="$(verify_helper "$VERIFY_START_DIR/dev_features.py" "$LINT_WORKSPACE_MANIFEST" "$CMD")" || exit 2
DEV_FEATURES="${VERIFY_SETUP%%$'\n'*}"
VERIFY_TEST_ENVIRONMENT=()
VERIFY_USER_ENVIRONMENT=( ${VERIFY_MAC_ENVIRONMENT[@]+"${VERIFY_MAC_ENVIRONMENT[@]}"} )
if [[ "$CMD" == test || "$CMD" == final ]]; then
    {
        IFS= read -r VERIFY_RESULT_ENV_NAMES || true
        IFS= read -r VERIFY_RESULT_ENV_PREFIXES || true
        IFS= read -r VERIFY_TEST_FIXED_ENV || true
        IFS= read -r VERIFY_CLAUDE_CHECKOUT || true
    } <<< "${VERIFY_SETUP#*$'\n'}"
    for VERIFY_ENV_ENTRY in "${VERIFY_CALL_ENVIRONMENT[@]}"; do
        VERIFY_ENV_NAME=${VERIFY_ENV_ENTRY%%=*}
        VERIFY_ENV_SELECTED=0
        for VERIFY_ENV_MATCH in $VERIFY_RESULT_ENV_NAMES; do
            if [[ "$VERIFY_ENV_NAME" == "$VERIFY_ENV_MATCH" ]]; then VERIFY_ENV_SELECTED=1; fi
        done
        for VERIFY_ENV_MATCH in $VERIFY_RESULT_ENV_PREFIXES; do
            if [[ "$VERIFY_ENV_NAME" == "$VERIFY_ENV_MATCH"* ]]; then VERIFY_ENV_SELECTED=1; fi
        done
        if [[ "$VERIFY_ENV_SELECTED" == 1 ]]; then VERIFY_TEST_ENVIRONMENT+=("$VERIFY_ENV_ENTRY"); fi
    done
    for VERIFY_ENV_ENTRY in $VERIFY_TEST_FIXED_ENV; do
        VERIFY_TEST_ENVIRONMENT+=("$VERIFY_ENV_ENTRY")
    done
fi
if [[ "$CMD" == test ]]; then
    for VERIFY_ENV_ENTRY in ${VERIFY_TEST_ENVIRONMENT[@]+"${VERIFY_TEST_ENVIRONMENT[@]}"}; do export "$VERIFY_ENV_ENTRY"; done
fi
unset VERIFY_CALL_ENVIRONMENT VERIFY_ENV_ENTRY VERIFY_SETUP
VERIFY_CARGO_FOLDERS="$(verify_helper "$VERIFY_START_DIR/verify_target.py" "$VERIFY_REPO_ROOT" "$$")" || exit 2
export CARGO_TARGET_DIR="${VERIFY_CARGO_FOLDERS%%$'\n'*}"
export CARGO_BUILD_BUILD_DIR="${VERIFY_CARGO_FOLDERS#*$'\n'}"
unset VERIFY_CARGO_FOLDERS
set_claude_checkout || exit 2
unset VERIFY_CLAUDE_CHECKOUT
if [[ "$LOCAL_ONLY" -eq 1 ]]; then
    export BUILDLOG_LOCAL_REASON="$LOCAL_REASON"
else
    unset BUILDLOG_LOCAL_REASON
fi

# Every step run() runs below carries this call's id, which buildlog joins to
# the call record note_event writes.
export BUILDLOG_CALLER=verify
BUILDLOG_CALL_ID="v$(date -u +%Y%m%dT%H%M%S)-$$-$RANDOM"
# Children carry this id only after its live record exists.
export -n BUILDLOG_CALL_ID
# The newest call wins a Mac copy (copy_watch.py); bash 3.2 has no EPOCHREALTIME.
VERIFY_CALL_STARTED="${EPOCHREALTIME:-$(date +%s)}"
export BUILDLOG_HOLD_PID=$$
export BUILDLOG_HOLD_WAIT_S=0
HOLD_WAIT_DIR=""
HOLD_WAITER_PID=""
RUN_STEP_PID=""
ROUTING_WAIT_STARTED=""

# Each blocked resource interval has its own recorder id. Files carry ids from
# step subshells to the parent cleanup, which also ends interrupted waits.
PHASE_WAIT_SESSION="${UNIT_RUN_DIR:-${UNIT_SESSION_DIR:-}}"
PHASE_WAIT_RECORDER="$(cd "${BASH_SOURCE[0]%/*}" && pwd)/progress_history.py"
PHASE_TOKEN_OBSERVATION=""
PHASE_TOKEN_HOLDER=""
phase_wait_holder_flags() {
    local record_script="${STEP_RECORD_SCRIPT:-$PHASE_WAIT_RECORDER}"
    VERIFY_PY_HELPER=PHASE_WAIT_HOLDER verify_helper "${record_script%/*}/phase_wait_holder.py" "$1" "${2:-}" \
        "${BOARD_DIR:-$PHASE_WAIT_SESSION}" "${BUILD_HOLD_DIR-$HOME/.local/state/build-hold}" "${DOC_REPO_TOP:-$PWD}"
}
phase_wait_target_busy() {
    local holder
    holder="$(phase_wait_holder_flags target "$1")" || return 1
    [[ -n "$holder" ]]
}
phase_wait_start() {
    local key=$1 reason=$2 id file holder="" holder_file previous="" flag
    [[ "${CLAUDE_PROBE_SESSION:-}" != 1 && -n "$PHASE_WAIT_SESSION" \
        && -f "$PHASE_WAIT_SESSION/progress_history_state.json" && -n "$HOLD_WAIT_DIR" ]] || return 0
    local pid=${BASHPID:-$$}
    if [[ "$key" == token ]]; then pid=${TOKEN_WAIT_PHASE_PID:-$pid}; fi
    file="$HOLD_WAIT_DIR/phase-wait.$pid.$key"
    holder_file="$HOLD_WAIT_DIR/phase-holder.$pid.$key"
    if [[ "$key" == memory && -z "${3:-}" ]]; then
        local pending
        for pending in "$HOLD_WAIT_DIR"/phase-close.*.memory.*; do
            [[ -s "$pending" ]] || continue
            read -r id < "$pending"
            verify_helper "$PHASE_WAIT_RECORDER" finish-wait --session-dir "$PHASE_WAIT_SESSION" --wait-id "$id" \
                || printf 'verify.sh: wait history NotRecorded: cannot close %s\n' "$id" >&2
            rm -f "$pending"
        done
    fi
    local holder_kind=$key payload="${3:-}" observation="" slot="" holder_pid=""
    if [[ "$key" == token ]]; then
        if [[ -f "$BOARD_DIR/locks/cargo.d/holder" ]]; then
            IFS= read -r slot < "$BOARD_DIR/locks/cargo.d/holder" || true
        fi
        if [[ -f "$BOARD_DIR/locks/cargo.d/holder_pid" ]]; then
            IFS= read -r holder_pid < "$BOARD_DIR/locks/cargo.d/holder_pid" || true
        fi
        observation="$slot:$holder_pid"
        if [[ -z "$slot" || "$slot" == unknown ]]; then
            PHASE_TOKEN_OBSERVATION="" PHASE_TOKEN_HOLDER=""
        elif [[ "${PHASE_TOKEN_OBSERVATION:-}" == "$observation" && -n "${PHASE_TOKEN_HOLDER:-}" ]]; then
            holder="${PHASE_TOKEN_HOLDER:-}"
        else
            if ! holder="$(phase_wait_holder_flags token "$slot")"; then
                printf 'verify.sh: wait history NotRecorded: %s\n' "$reason" >&2
                return 0
            fi
            PHASE_TOKEN_OBSERVATION=$observation
            PHASE_TOKEN_HOLDER=$holder
        fi
    elif [[ "${4:-}" == supplied ]]; then
        holder=$payload
    elif [[ "$key" != memory || -n "$payload" ]]; then
        if [[ "$reason" == "Mac busy" ]]; then holder_kind=mac; fi
        if ! holder="$(phase_wait_holder_flags "$holder_kind" "$payload")"; then
            printf 'verify.sh: wait history NotRecorded: %s\n' "$reason" >&2
            return 0
        fi
    fi
    local holder_args=()
    if [[ -n "$holder" ]]; then
        while IFS= read -r flag; do holder_args+=("$flag"); done <<< "$holder"
    fi
    if [[ -f "$file" ]]; then
        [[ -s "$file" ]] || return 0
        previous=$(< "$holder_file")
        if [[ "$holder" == "$previous" && ! ( "$key" == memory && -n "$payload" ) ]]; then return 0; fi
        read -r id < "$file"
        if verify_helper "$PHASE_WAIT_RECORDER" wait-holder --session-dir "$PHASE_WAIT_SESSION" \
            --wait-id "$id" ${holder_args[@]+"${holder_args[@]}"}; then
            printf '%s' "$holder" > "$holder_file"
        else
            printf 'verify.sh: wait history NotRecorded: cannot update %s holder\n' "$id" >&2
        fi
        return 0
    fi
    local args=(start-wait --session-dir "$PHASE_WAIT_SESSION"
        --kind WaitingForMemoryOrSlot --reason "$reason")
    local owner="${CODEX_THREAD_ID:-${CLAUDE_CODE_SESSION_ID:-}}"
    args+=(--owner-session "$owner")
    if [[ -n "${UNIT_PHASE_ID:-}" ]]; then
        args+=(--verify-phase-id "$UNIT_PHASE_ID")
    elif [[ -n "${CODEX_THREAD_ID:-}" ]]; then
        args+=(--worker-thread-id "$owner")
    else
        args+=(--director)
    fi
    if id="$(verify_helper "$PHASE_WAIT_RECORDER" "${args[@]}" ${holder_args[@]+"${holder_args[@]}"})"; then
        if [[ -n "$id" ]]; then
            printf '%s' "$holder" > "$holder_file"
            printf '%s\n' "$id" > "$file"
        else
            : > "$file"
            printf 'verify.sh: wait history NotRecorded: %s\n' "$reason" >&2
        fi
    else
        printf 'verify.sh: wait history NotRecorded: %s\n' "$reason" >&2
    fi
}
phase_wait_finish() {
    local pid=${BASHPID:-$$} id
    if [[ "$1" == token ]]; then
        PHASE_TOKEN_OBSERVATION="" PHASE_TOKEN_HOLDER=""
        pid=${TOKEN_WAIT_PHASE_PID:-$pid}
    fi
    local file="$HOLD_WAIT_DIR/phase-wait.$pid.$1" holder_file="$HOLD_WAIT_DIR/phase-holder.$pid.$1"
    if [[ ! -s "$file" ]]; then
        rm -f "$file" "$holder_file"
        return 0
    fi
    read -r id < "$file"
    if verify_helper "$PHASE_WAIT_RECORDER" finish-wait --session-dir "$PHASE_WAIT_SESSION" --wait-id "$id"; then
        rm -f "$file" "$holder_file"
    else
        printf 'verify.sh: wait history NotRecorded: cannot close %s\n' "$id" >&2
        if [[ "$1" == memory ]]; then
            printf '%s\n' "$id" > "$HOLD_WAIT_DIR/phase-close.${BASHPID:-$$}.memory.$id"
            rm -f "$file" "$holder_file"
        fi
    fi
}
phase_wait_finish_all() {
    local file id status=0
    [[ -n "$HOLD_WAIT_DIR" ]] || return 0
    for file in "$HOLD_WAIT_DIR"/phase-wait.* "$HOLD_WAIT_DIR"/phase-close.*; do
        [[ -s "$file" ]] || continue
        read -r id < "$file"
        if verify_helper "$PHASE_WAIT_RECORDER" finish-wait --session-dir "$PHASE_WAIT_SESSION" --wait-id "$id"; then
            rm -f -- "$file"
        else
            status=1
            printf 'verify.sh: wait history NotRecorded: cannot close %s\n' "$id" >&2
        fi
    done
    return "$status"
}

# Record only blocked admission. An immediate grant creates no wait.
PHASE_RESOURCE_WAIT=""
PLACEMENT_WAIT_MEMORY=0
PLACEMENT_RETRY_NOTICE_SHOWN=0
announce_routing_hold_wait() {
    local path="$HOLD_WAIT_DIR/routing-diagnostic" previous="$HOLD_WAIT_DIR/last-routing-diagnostic"
    local diagnostic
    [[ -s "$path" ]] || return 0
    if cmp -s "$path" "$previous"; then return 0; fi
    cat "$path" >&2
    cp "$path" "$previous" || return $?
    IFS= read -r diagnostic < "$path" || true
    printf '%s; waiting (tests that can run on the Mac keep running there).\n' "${diagnostic%.}" >&2
}

buildlog_memory_event() {
    case "$1" in
        first)
            collect_routing_wait
            PLACEMENT_WAIT_MEMORY=1
            phase_wait_start memory "memory admission" ;;
        holder\ *)
            PLACEMENT_WAIT_MEMORY=1
            phase_wait_start memory "memory admission" "${1#holder }" ;;
        disk\ *)
            local exclusions=${1#disk }
            if [[ "$exclusions" != "$STEP_MAC_DISK_EXCLUSIONS" ]]; then
                STEP_RECORD_TEXT="$(printf '%s' "$STEP_RECORD_TEXT" | verify_helper --stdin "$STEP_RECORD_SCRIPT" \
                    disk-exclusions --call-id "$BUILDLOG_CALL_ID" --targets "$exclusions")" || return $?
                STEP_MAC_DISK_EXCLUSIONS=$exclusions
            fi
            ;;
        memory-seconds\ *)
            if [[ -n "$HOLD_WAIT_DIR" ]]; then
                printf '%s\n' "${1#memory-seconds }" >> "${VERIFY_WAIT_DIR:-$HOLD_WAIT_DIR}/memory-seconds"
            fi
            ;;
        retry\ *)
            if [[ "$PLACEMENT_RETRY_NOTICE_SHOWN" == 0 ]]; then
                printf '%s\n' "${1#retry }" >&2
                PLACEMENT_RETRY_NOTICE_SHOWN=1
            fi
            ;;
        provider\ *)
            local diagnostic target holder name eligibility reason settings platform
            diagnostic="$(phase_wait_holder_flags provider "${1#provider }")" || return $?
            target=${diagnostic%%$'\n'*}
            holder=${diagnostic#*$'\n'}
            while IFS=$'\t' read -r name eligibility reason settings platform; do
                if [[ "$name" == "$target" && "$platform" == macos ]]; then
                    if [[ "$BUILDLOG_MAC_HOLDER" == 'mirror processes: '* &&
                        "$holder" == "$MAC_VERB ${PKG:-workspace} (kept for cleanup)" ]]; then
                        break
                    fi
                    BUILDLOG_MAC=declined BUILDLOG_MAC_REASON=busy BUILDLOG_MAC_S=0
                    BUILDLOG_MAC_HOLDER=$holder
                    break
                fi
            done <<< "$STEP_TARGET_TABLE"
            ;;
        resource\ *)
            PLACEMENT_WAIT_MEMORY=0
            start_routing_wait
            local evidence resource reason holder
            evidence="$(phase_wait_holder_flags resource "${1#resource }")" || return $?
            resource=${evidence%%$'\n'*}
            evidence=${evidence#*$'\n'}
            reason=${evidence%%$'\n'*}
            holder=""
            [[ "$evidence" != *$'\n'* ]] || holder=${evidence#*$'\n'}
            if [[ "$resource:$reason" == natedev:blocked ]]; then
                reason="build hold"
            fi
            if [[ "$PHASE_RESOURCE_WAIT" != "$resource:$reason" ]]; then
                phase_wait_finish resource
                PHASE_RESOURCE_WAIT="$resource:$reason"
            fi
            phase_wait_start resource "$reason" "$holder" supplied
            if [[ "$PHASE_RESOURCE_WAIT" == "natedev:build hold" ]]; then announce_routing_hold_wait; fi
            ;;
        done|left)
            collect_routing_wait
            PLACEMENT_WAIT_MEMORY=0
            phase_wait_finish memory
            phase_wait_finish resource
            PHASE_RESOURCE_WAIT="" ;;
    esac
}

collect_routing_wait() {
    phase_wait_finish hold
    if [[ -n "$ROUTING_WAIT_STARTED" ]]; then
        buildlog_now
        local now=$BUILDLOG_NOW elapsed
        [[ "$now" == *.* ]] || now+=.000000
        elapsed=$(( 10#${now/./} - 10#${ROUTING_WAIT_STARTED/./} ))
        (( elapsed >= 0 )) || elapsed=0
        printf '%d.%06d\n' "$(( elapsed / 1000000 ))" "$(( elapsed % 1000000 ))" >> "$BUILDLOG_HOLD_WAIT_FILE"
        ROUTING_WAIT_STARTED=""
    fi
}

collect_hold_wait() {
    collect_routing_wait
    if [[ -n "${BUILDLOG_HOLD_WAIT_FILE:-}" && -f "$BUILDLOG_HOLD_WAIT_FILE" ]]; then
        BUILDLOG_HOLD_WAIT_S="$(awk '{ total += $1 } END { printf "%.6f", total }' "$BUILDLOG_HOLD_WAIT_FILE")"
        export BUILDLOG_HOLD_WAIT_S
    fi
}

# Replace the helper when an interrupted request can leave a reply in its pipe.
restart_verify_helper() {
    stop_verify_helper --close-status
    verify_helper --start
}

interrupt_hold_wait() {
    local waiter_pid=$HOLD_WAITER_PID last_job_pid=${!:-}
    if [[ "${PLACEMENT_CLIENT_ACTIVE:-0}" == 1 ]]; then
        # A signal can arrive after Bash starts the job and before Verify saves its PID.
        if [[ -z "$waiter_pid" && -n ${placement_previous_job_pid+x} &&
                "$last_job_pid" != "$placement_previous_job_pid" ]]; then
            waiter_pid=$last_job_pid
        fi
        if [[ -n "$waiter_pid" ]]; then
            "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" \
                "$waiter_pid" TERM 2>/dev/null || {
                [[ $? == 3 ]] || printf 'verify.sh: process group helper failed for pid %s\n' "$waiter_pid" >&2
            }
        fi
        # The placement request keeps the helper busy, so cleanup needs a new helper.
        restart_verify_helper
        PLACEMENT_CLIENT_ACTIVE=0
    elif [[ -n "$waiter_pid" ]]; then
        kill -TERM "$waiter_pid" 2>/dev/null || true
    fi
    HOLD_WAITER_PID=""
    if [[ -n "${BUILDLOG_HOLD_WAITER_FILE:-}" && -f "$BUILDLOG_HOLD_WAITER_FILE" ]]; then
        verify_helper "$BUILD_TARGETS_SCRIPT" interrupt-local --call-id "$BUILDLOG_CALL_ID" >/dev/null 2>&1 || true
    fi
}

finish_hold_wait() {
    local phase_status=0
    phase_wait_finish_all || phase_status=$?
    collect_hold_wait
    if [[ -n "${TOKEN_WAIT_ENTRY:-}" ]]; then rm -f -- "$TOKEN_WAIT_ENTRY" "$TOKEN_WAIT_ENTRY.superseded"; fi
    if [[ -n "$HOLD_WAIT_DIR" ]]; then
        if (( ${1:-0} == 0 && phase_status == 0 )); then
            remove_tool_folder "hold-wait folder removal" "$HOLD_WAIT_DIR"
            if [[ ! -e "$HOLD_WAIT_DIR" ]]; then VERIFY_WAIT_FOLDER_CLOSED=1; fi
        elif [[ -z "${VERIFY_WAIT_RECOVERY_FILE:-}" ]]; then
            find "$HOLD_WAIT_DIR" -mindepth 1 -maxdepth 1 \
                ! -name ssh-reservation ! -name ssh-reservation.identity -exec rm -rf -- {} + || true
        fi
        HOLD_WAIT_DIR=""
    fi
}

# Pass records (see the header): on for `test` and `lint` in a
# worker session. --no-cache turns off the lookup; its result is still
# recorded, so a flake hunt that passes clears a recorded lint failure.
CACHE_SESSION_DIR="${UNIT_RUN_DIR:-${UNIT_SESSION_DIR:-}}"
CACHE_DIR=""
if [[ -n "${CACHE_SESSION_DIR}" && ( "$CMD" == test || "$CMD" == lint ) ]]; then
    CACHE_DIR="${CACHE_SESSION_DIR}/verify_cache"
fi
if [[ ${#MAC_ENV_NAMES[@]} -gt 0 || "$MAC_FETCH_GIVEN" == 1 ]]; then CACHE_DIR=""; fi
if [[ "$CMD" == test ]]; then
    for VERIFY_ENV_ENTRY in ${VERIFY_TEST_ENVIRONMENT[@]+"${VERIFY_TEST_ENVIRONMENT[@]}"}; do
        MAC_ENV_NAMES+=("${VERIFY_ENV_ENTRY%%=*}")
        VERIFY_MAC_ENVIRONMENT+=("$VERIFY_ENV_ENTRY")
    done
    export VERIFY_TEST_ENV_NAMES="${MAC_ENV_NAMES[*]}"
fi
RUN_LOG=""
LAST_STEP_STATUS=""
RUN_LOG_PIDS=()
RUN_LOG_STDERR=""
VERDICT_KEY=""
VERDICT_TREE_KEY=""
CLIPPY_FIX_LIMIT_REACHED=0
LINT_FIX_INCOMPLETE=0
# Mend, Taplo or Clippy failed. Each one reads the full workspace in each lint.
LINT_WORKSPACE_FAILED=0
# The machine where a held clippy failed; only a pass there clears the failure.
LINT_HELD_CLIPPY_TARGET=""
LINT_USED_REMOTE_MEND=0
# The remote target where the last clippy judgment passed; empty for natedev.
LINT_CLIPPY_HOST=""
LINT_USED_DUAL_JUDGMENT=0
LINT_NATEDEV_FOLLOWUP_STATUS=0
PLACEMENT_FAILED=0
CLAIM_GIVE_BACK_FAILED=0
RUN_STARTED=0
CALL_NOTED=0
TOKEN_WAIT_S=0
TOKEN_WAIT_FILE=""
LOOKUP_KEY=""
# What a plain lint record covers. No package name starts with a hyphen.
LINT_RECORD_SCOPE=""
if [[ "$CMD" == lint && ${#ARGS[@]} -eq 1 ]]; then LINT_RECORD_SCOPE=".${ARGS[0]:---all}"; fi
LOOKUP_STATUS=0
EXIT_STATUS=0
FILTER_RUN=0
BUILDLOG_MAC=""
BUILDLOG_MAC_HOLDER=""
BUILDLOG_MAC_REASON=""
BUILDLOG_MAC_S=""
# The Mac copy of a natedev run (copy_watch.py): the last outcome word, the
# copies started and the seconds they held the Mac across leave-hook passes,
# and how long natedev's step had run when the call's result was decided.
BUILDLOG_MAC_COPY=""
BUILDLOG_MAC_COPY_S=""
BUILDLOG_MAC_COPY_COUNT=""
BUILDLOG_MAC_COPY_NATEDEV_S=""
export BUILDLOG_TARGET=""
if [[ "$CMD" == test && ( -n "$GPU_TEST_MODE" || " ${ARGS[*]} " == *" --filter "* || " ${ARGS[*]} " == *" --run-ignored "* ) ]]; then
    FILTER_RUN=1
fi
if [[ "$CMD" == test && "$LOCAL_ONLY" -eq 1 ]]; then
    BUILDLOG_MAC=declined
    BUILDLOG_MAC_REASON=local_flag
fi

tree_key() {
    local words=("$CMD" "${ARGS[@]}") names=() name scope=() key_options=() scripts=()
    local option content=0 LINT_CODE_FILES
    local metadata_input=/dev/null
    if [[ -r "${GATE_METADATA_FILE:-}" ]]; then metadata_input=$GATE_METADATA_FILE; fi
    for option in "$@"; do
        if [[ "$option" == --tree-content ]]; then content=1; else key_options+=("$option"); fi
    done
    if [[ "$content" == 0 ]]; then
        lint_code_files
        scripts=("${LINT_CODE_FILES[@]}")
    fi
    if [[ "$CMD" == lint ]]; then
        if [[ ${#ARGS[@]} -eq 1 ]]; then words=(lint); fi
    elif [[ "${FILTER_RUN}" -eq 1 ]]; then
        # The filter names go last, sorted, each once (see the header).
        words=("$CMD")
        set -- "${ARGS[@]}"
        while [[ $# -gt 0 ]]; do
            if [[ "$1" == --filter && $# -gt 1 ]]; then
                names+=("$2")
                shift 2
            else
                words+=("$1")
                shift
            fi
        done
        while IFS= read -r name; do
            if [[ -n "$name" ]]; then words+=(--filter "$name"); fi
        done < <(printf '%s\n' "${names[@]}" | LC_ALL=C sort -u)
    fi
    if [[ "$CMD" == test ]]; then
        if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then words+=("$VERIFY_PACKAGE"); fi
        if [[ -n "${GPU_TEST_MODE:-}" ]]; then
            words+=(--gpu-tests "$GPU_TEST_MODE" --gpu-test-filter "$GPU_TEST_SELECTION" --gpu-test-targets "$GPU_TEST_TARGETS")
        fi
        for name in ${VERIFY_USER_ENVIRONMENT[@]+"${VERIFY_USER_ENVIRONMENT[@]}"}; do
            words+=(--env "${name%%=*}")
        done
        if [[ -n "${CLAUDE_CHECKOUT_KEY:-}" ]]; then words+=(--claude-checkout "$CLAUDE_CHECKOUT_KEY"); fi
        # Keyed on the package's own build, read from the call's metadata.
        if [[ -n "${ARGS[0]}" ]]; then scope=(--package "${ARGS[0]}"); fi
    fi
    if [[ "$CMD" == lint && ( "$content" == 1 || -z "${CACHE_DIR:-}" ) ]]; then
        key_options+=(--without-lint-versions)
    fi
    VERIFY_RESULT_ENVIRONMENT_FD=3 \
    VERIFY_TEST_BUILD_INPUTS_FILE="${HOLD_WAIT_DIR:+$HOLD_WAIT_DIR/test-build-inputs}" \
    verify_helper --stdin "$TREE_WATCH_SCRIPT" --key ${key_options[@]+"${key_options[@]}"} ${scope[@]+"${scope[@]}"} ${scripts[@]+"${scripts[@]}"} -- "${words[@]}" \
        3< <(printf '%s\0' ${VERIFY_USER_ENVIRONMENT[@]+"${VERIFY_USER_ENVIRONMENT[@]}"}) \
        < "$metadata_input" 2>/dev/null || true
}

set_verdict_keys() {
    local keys
    keys="$(tree_key --with-tree-content "$@")"
    VERDICT_KEY="${keys%%$'\n'*}"
    VERDICT_TREE_KEY=""
    if [[ "$keys" == *$'\n'* ]]; then
        VERDICT_TREE_KEY="${keys#*$'\n'}"
    fi
}

TREE_CHANGED_STATUS=77
TREE_WATCH_PID=""
TREE_WATCH_DIR=""

after_tree_change() {
    [[ -n "$TREE_WATCH_DIR" && -s "$TREE_WATCH_DIR/state.tree_changed" ]]
}

stop_tree_watch() {
    if [[ -n "$TREE_WATCH_PID" ]]; then
        collect_child "$TREE_WATCH_PID" TERM
        TREE_WATCH_PID=""
    fi
}

find_mac_runner_pid() {
    # Set the caller's runner_pid without a subshell, which would lose job state.
    local latest_job=${!:-}
    runner_pid=$MAC_RUNNER_PID
    if [[ -z "$runner_pid" && -n "${mac_ready_fd:-}" ]]; then
        IFS= read -r -u "$mac_ready_fd" runner_pid || true
    fi
    if [[ -z "$runner_pid" && "$MAC_RUNNER_LAUNCHING" == 1 && "$latest_job" != "$MAC_RUNNER_PRIOR_JOB" ]]; then
        runner_pid=$latest_job
    fi
}

stop_assigned_gpu_unit() {
    if [[ -n "${PLACEMENT_ASSIGNMENT_FILE:-}" ]]; then
        verify_helper "$BUILD_TARGETS_SCRIPT" stop-hana-gpu --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" || true
    fi
}

finish_hana_gpu_cost() {
    [[ "${HANA_GPU_COST_ACTIVE:-0}" == 1 ]] || return 0
    HANA_GPU_COST_ACTIVE=0
    declare -g HANA_GPU_COST_ACTIVE=0
    local cost
    if [[ ${#HANA_GPU_COST_ARGS[@]} == 0 ]]; then
        cost='0 USD, no box launched'
    elif ! cost=$(verify_helper "$BUILD_TARGETS_SCRIPT" hana-gpu-cost "${HANA_GPU_COST_ARGS[@]}"); then
        cost='unknown (the ledger reader failed)'
    fi
    printf 'verify.sh: %s cost: %s\n' "${BOX_COST_TARGET:-hana-gpu}" "$cost" || true
}

cancel_tree_run() {
    after_tree_change || return 0
    local runner_pid status=$TREE_CHANGED_STATUS
    find_mac_runner_pid
    stop_tree_watch
    if [[ "${PLACEMENT_CLIENT_ACTIVE:-0}" == 1 ]]; then interrupt_hold_wait; fi
    if [[ -n "$runner_pid" ]]; then
        # offload.py's TERM handler stops the remote run and releases its claim.
        collect_child "$runner_pid" TERM
        MAC_RUNNER_PID=""
    fi
    if [[ "${STEP_ASSIGNED_TARGET:-}" == hana-gpu || "${STEP_ASSIGNED_TARGET:-}" == cargo-aws ]]; then stop_assigned_gpu_unit; fi
    # Board release also stops a step's separately owned process group.
    if declare -F release_token >/dev/null; then release_token || true; fi
    if [[ -n "${RUN_STEP_PID:-}" ]]; then
        "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" "$RUN_STEP_PID" KILL 2>/dev/null || { [[ $? == 3 ]] || printf 'verify.sh: process group helper failed for pid %s\n' "$RUN_STEP_PID" >&2; }
        wait_for_verify_child "${RUN_STEP_SUPERVISOR_PID:-$RUN_STEP_PID}" 2>/dev/null || true
        # Cleanup goes on after a failed group wait. The exit status reports the failure.
        wait_for_verify_step_group "$RUN_STEP_PID" || status=$?
        RUN_STEP_PID=""
    fi
    # Reacquisition creates .again in the step's subshell. Both names belong
    # to this call, even when the parent never saw TOKEN_WAIT_ENTRY change.
    if [[ -n "${TOKEN_WAITER_FILE:-}" ]]; then
        rm -f -- "$TOKEN_WAITER_FILE" "$TOKEN_WAITER_FILE.superseded" "${TOKEN_WAITER_FILE}.again"
    fi
    if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
    [[ -z "${MAC_LOG_FILE:-}" ]] || rm -f "$MAC_LOG_FILE"
    [[ -z "${MAC_RESULT_FILE:-}" ]] || rm -f "$MAC_RESULT_FILE"
    local changed_path=""
    if [[ -s "$TREE_WATCH_DIR/state.tree_changed.path" ]]; then
        changed_path=$(< "$TREE_WATCH_DIR/state.tree_changed.path")
        if [[ -n "$changed_path" ]]; then changed_path=" ($changed_path)"; fi
    fi
    if [[ -n "${VERIFY_COVERAGE_SOURCE_KEY:-}" ]]; then
        printf 'verify.sh: the tree changed between the Mac and natedev runs%s.\n' "$changed_path" >&2
    else
        printf 'verify.sh: cancelled — the tree changed while %s ran%s, so this result would be stale. Resubmit the %s when your edits are done.\n' "$CMD" "$changed_path" "$CMD" >&2
    fi
    note_event cancelled "${RUN_STARTED}" "$(( SECONDS - RUN_STARTED ))" "" 0 "$TREE_CHANGED_STATUS"
    finish_hana_gpu_cost
    exit "$status"
}

remove_tree_watch() {
    local folder="$TREE_WATCH_DIR"
    TREE_WATCH_DIR=""
    remove_tool_folder "tree-watch folder removal" "$folder"
}

start_tree_watch() {
    [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]] || return 0
    [[ -z "$TREE_WATCH_PID" ]] || return 0
    TREE_WATCH_DIR="$(verify_helper "$BUILD_FOLDERS_SCRIPT" tool --tool verify-tree --owner-pid "$$" --parent "$LINT_TEMP_PARENT")"
    set_verdict_keys --watch-start "$TREE_WATCH_DIR/start"
    [[ -s "$TREE_WATCH_DIR/start" ]] || { remove_tree_watch; return 0; }
    local scope=() metadata_input=/dev/null
    if [[ -r "${GATE_METADATA_FILE:-}" ]]; then
        cp -- "$GATE_METADATA_FILE" "$TREE_WATCH_DIR/metadata" || { remove_tree_watch; return 0; }
        metadata_input="$TREE_WATCH_DIR/metadata"
    fi
    if [[ "$CMD" == test ]]; then if [[ -n "${ARGS[0]}" ]]; then scope=(--package "${ARGS[0]}"); fi; fi
    (
        if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec "${TREE_WATCH_SCRIPT%.py}.sh" --wait "$PY" "$TREE_WATCH_SCRIPT" \
            "$TREE_WATCH_DIR/start" "$TREE_WATCH_DIR/state.tree_changed" "$$" "$metadata_input" \
            ${scope[@]+"${scope[@]}"} --
    ) >/dev/null 2>&1 &
    TREE_WATCH_PID=$!
}

finish_tree_watch() {
    stop_tree_watch
    cancel_tree_run
    remove_tree_watch
}

# Match the checkout selection for Python on standard input.
doc_staged_helper() {
    local folder script="$VERIFY_START_DIR/doc_step.py"
    folder=$(pwd -P) || return
    while :; do
        if [[ -f "${folder%/}/scripts/lib/py" ]]; then
            if [[ "$folder" != "${VERIFY_SCRIPT_REPO:-${VERIFY_START_DIR%/*/*}}" ]]; then
                (
                    [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                    VERIFY_PY_HELPER=DOC_STEP_PY exec "$PY" - "$script" "$@" < "$script"
                )
                return
            fi
            break
        fi
        [[ "$folder" != / ]] || break
        folder=${folder%/*}
        folder=${folder:-/}
    done
    verify_helper "$script" "$@"
}

# Read the staged tree through the copy owner's private index.
doc_tree() {
    doc_staged_helper "${1:-tree}" "$DOC_REPO_TOP"
}

doc_checkout() {
    local top=$1 tree=$2 ssh_caller=${3:-} ssh_git_dir=${4:-} writer reader status=0 lease_fd monitor=0
    local ssh_source_py='
from pathlib import Path
import sys
with open(Path(sys.argv[1]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.copies import copies
from scripts.lib import nix_env
from scripts.mac_test.offload import trusted_linux_source

trust = copies.SshSourceTrust(trusted_caller=trusted_linux_source, trusted_root=nix_env.trusted_root,
                             registered_worktree=nix_env.registered_worktree)
git_dir = Path(sys.argv[5]) if sys.argv[5] else None
with copies.remote_step_source(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), trust,
                               caller_git_dir=git_dir) as checkout:
    print(checkout, flush=True)
    sys.stdin.read(1)
'
    DOC_COPY_STATUS_FILE=$(mktemp "$HOLD_WAIT_DIR/checkout-status.XXXXXX") || return $?
    [[ $- != *m* ]] || monitor=1
    set -m
    coproc DOC_COPY {
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        set +m
        (
            if [[ -n "$ssh_caller" ]]; then
                VERIFY_PY_HELPER=SSH_SOURCE_PY exec_verify_live_python -c "$ssh_source_py" \
                    "$VERIFY_LIVE_SCRIPTS/copies/copies.py" "$top" "$tree" "$ssh_caller" "$ssh_git_dir"
            fi
            exec "$PY" "$STEP_COPIES_SCRIPT" hold --repo "$top" --tree "$tree" --scratch
        ) || status=$?
        printf '%d\n' "$status" > "$DOC_COPY_STATUS_FILE" || true
        exit "$status"
    }
    DOC_COPY_OWNER_PID=$!
    if [[ "$monitor" == 0 ]]; then set +m; fi
    writer=${DOC_COPY[1]:-}
    reader=${DOC_COPY[0]:-}
    if [[ -z "$writer" || -z "$reader" ]]; then
        step_close_checkout || status=$?
        if (( status != 0 )); then return "$status"; fi
        return 2
    fi
    lease_fd=$(first_free_fd 74)
    # Open the pipe again so Bash keeps it open across exec.
    if ! eval "exec $lease_fd>\"/dev/fd/$writer\""; then
        step_close_checkout stop
        return 2
    fi
    DOC_COPY_LEASE_FD=$lease_fd
    eval "exec $writer>&-"
    if ! IFS= read -r MAC_SOURCE_ROOT <&"$reader"; then
        step_close_checkout stop
        return 2
    fi
}

step_close_checkout() {
    local owner=${DOC_COPY_OWNER_PID:-} status=0
    if [[ -n "$owner" ]]; then
        if [[ -n "${DOC_COPY_LEASE_FD:-}" ]]; then
            eval "exec $DOC_COPY_LEASE_FD>&-"
            DOC_COPY_LEASE_FD=""
        fi
        if [[ "${1:-}" == stop ]]; then
            if [[ -n "${DOC_COPY_STATUS_FILE:-}" ]]; then
                "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" \
                    "$owner" TERM 2>/dev/null || true
                wait "$owner" 2>/dev/null || true
            else
                collect_child "$owner" TERM
            fi
        else
            wait "$owner" 2>/dev/null || status=$?
            if [[ "${VERIFY_RESUMED:-0}" == 1 && "$status" == 127 && -n "${DOC_COPY_STATUS_FILE:-}" ]]; then
                "$BASH" "$VERIFY_START_DIR/../lib/wait.sh" --interval 0.05 --pid "$owner" || return $?
                if ! read -r status < "$DOC_COPY_STATUS_FILE" || [[ ! "$status" =~ ^[0-9]+$ ]]; then
                    printf 'verify.sh: the copy owner did not record an exit status\n' >&2
                    status=2
                fi
            fi
        fi
        DOC_COPY_OWNER_PID=""
    fi
    if [[ -n "${DOC_COPY_STATUS_FILE:-}" ]]; then
        rm -f -- "$DOC_COPY_STATUS_FILE"
        DOC_COPY_STATUS_FILE=""
    fi
    MAC_SOURCE_ROOT=""
    return "$status"
}

doc_record() {
    doc_staged_helper record "$DOC_REPO_TOP" "$DOC_TREE" "$BUILDLOG_CALL_ID"
}

# note_event OUTCOME WAIT WALL BUILD SAVED STATUS: this call's one record in
# the build log (see the header), the first time it is called. OUTCOME is ran,
# failed, interrupted, cancelled, reused or replayed; an empty STATUS or BUILD is unknown.
# record.py adds the repo, worktree, branch and commit. A record that cannot be
# written is lost, never the result.
note_event() {
    [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]] || return 0
    [[ "${CALL_NOTED}" -eq 0 ]] || return 0
    CALL_NOTED=1
    collect_hold_wait
    [[ -f "${BUILDLOG_RECORD:-}" ]] || return 0
    local outcome=$1 wait=$2 wall=$3 build=$4 saved=$5 status=$6 cached=0
    if [[ -n "${CACHE_DIR}" ]]; then
        cached=1
    fi
    local mem_kills=0
    if [[ -n "${MEM_KILL_FILE:-}" && -f "$MEM_KILL_FILE" ]]; then
        mem_kills=$(wc -c < "$MEM_KILL_FILE")
    fi
    local mem_kill_stopped=0
    if [[ -n "${MEM_KILL_FILE:-}" && -f "${MEM_KILL_FILE}.stopped" ]]; then
        mem_kill_stopped=1
    fi
    BUILDLOG_WAIT_DIR="$HOLD_WAIT_DIR" \
        BUILDLOG_TOKEN_WAIT_FILE="${TOKEN_WAIT_FILE:-}" BUILDLOG_TOKEN_WAIT_S="${TOKEN_WAIT_S:-0}" \
        BUILDLOG_TOKEN_WAIT_DIR="${VERIFY_WAIT_DIR:-$HOLD_WAIT_DIR}" \
        BUILDLOG_MEM_KILLS="$mem_kills" BUILDLOG_MEM_KILL_STOPPED="$mem_kill_stopped" BUILDLOG_MAC="$BUILDLOG_MAC" BUILDLOG_MAC_HOLDER="$BUILDLOG_MAC_HOLDER" BUILDLOG_MAC_REASON="$BUILDLOG_MAC_REASON" BUILDLOG_MAC_S="$BUILDLOG_MAC_S" \
        BUILDLOG_MAC_COPY="$BUILDLOG_MAC_COPY" BUILDLOG_MAC_COPY_S="$BUILDLOG_MAC_COPY_S" \
        BUILDLOG_MAC_COPY_COUNT="$BUILDLOG_MAC_COPY_COUNT" BUILDLOG_MAC_COPY_NATEDEV_S="$BUILDLOG_MAC_COPY_NATEDEV_S" BUILDLOG_PACKAGE="${VERIFY_PACKAGE:-}" \
        verify_helper "$BUILDLOG_RECORD" call "$outcome" "$status" "$cached" "$wait" "$wall" \
        "$build" "$saved" "${SECONDS}" "$CMD" ${VERIFY_PACKAGE:+"$VERIFY_PACKAGE"} ${COMMAND_ARGS[@]+"${COMMAND_ARGS[@]}"} \
        </dev/null >/dev/null 2>&1 || true
}

MAC_RUNNER="${VERIFY_MAC_RUNNER:-$VERIFY_LIVE_HELPER_ROOT/mac_test/offload.py}"
MAC_TEST_SCRIPT="${VERIFY_MAC_TEST_SCRIPT:-$VERIFY_LIVE_HELPER_ROOT/mac_test/mac_test.py}"
export BUILDLOG_MAC_IDLE_HOOK=""
MAC_COPY_WATCH="${VERIFY_MAC_COPY_WATCH:-$(dirname "$MAC_RUNNER")/copy_watch.py}"
COPY_WATCH_PID=""
COPY_WATCH_DIR=""
VERIFY_STEP_INFO_FILE=""
COPY_WORD="" COPY_MAC="" COPY_REASON="" COPY_SECONDS="" COPY_RUNNER_STATUS="" COPY_STOPPED=""
MAC_RESULT_FILE=""
MAC_LOG_FILE=""
MAC_RUNNER_PID=""
MAC_RUNNER_LAUNCHING=0
MAC_RUNNER_PRIOR_JOB=""
# The queue owns host selection and retry deadlines.
step_can_retry() {
    [[ "${STEP_WRITES_TREE:-0}" == 0 && "${LOCAL_ONLY:-0}" == 0 && "$STEP_RUNS_ON" == any_target ]]
}

MAC_LEAVE_SETTINGS=""
MAC_VERB=nextest
MAC_SOURCE_ROOT=""
MAC_VERB_ARGS=()
MAC_FINISH_CALL=1
MAC_PASSED=0
STEP_RAN_ON_MAC=0
# LINT_MAC_FIX=1 sends mend --fix to the Mac as one fix pass (run_mac_lint_fix).
LINT_MAC_FIX=0
MAC_FIX_RESULT=""
# The local lint fix pass runs on a private copy in a repository that cargo-berth
# configures (lint_copy_begin). LINT_COPY_MODE is empty until the first pass asks.
LINT_COPY_MODE="" LINT_COPY_DIR="" LINT_COPY_TREE="" LINT_COPY_TARGET="" LINT_COPY_REPO=""
LINT_COPY_ALLOCATION="" LINT_COPY_IDENTITY=""
LINT_COPY_ARGS=()

forward_mac_runner_signal() {
    local signal_name=$1 exit_status=$2 stop_context=${3:-attached} runner_pid
    # TERM stops the child even while Bash ignores INT.
    if [[ "$signal_name" == INT ]]; then signal_name=TERM; fi
    find_mac_runner_pid
    stop_tree_watch
    remove_tree_watch
    if [[ "$stop_context" == resumed ]]; then
        trap '' INT TERM HUP
    else
        trap - INT TERM HUP
    fi
    if [[ -n "$runner_pid" ]]; then
        collect_child "$runner_pid" "$signal_name"
        if [[ -n "${MAC_RUNNER_SUPERVISOR_PID:-}" ]]; then
            wait "$MAC_RUNNER_SUPERVISOR_PID" 2>/dev/null || true
        fi
    fi
    if [[ "${STEP_ASSIGNED_TARGET:-}" == hana-gpu || "${STEP_ASSIGNED_TARGET:-}" == cargo-aws ]]; then stop_assigned_gpu_unit; fi
    if [[ -n "$MAC_RESULT_FILE" ]]; then
        if [[ -d "$MAC_RESULT_FILE" ]]; then
            rmdir "$MAC_RESULT_FILE" 2>/dev/null || true
        else
            rm -f "$MAC_RESULT_FILE"
        fi
    fi
    if [[ -n "$MAC_LOG_FILE" ]]; then
        if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
        rm -f "$MAC_LOG_FILE"
    fi
    # The wait exec removed the original EXIT trap.
    if [[ "$stop_context" == resumed ]]; then verify_interrupted "$((exit_status - 128))"; fi
    note_event interrupted "$SECONDS" 0 "" 0 "$exit_status"
    finish_hana_gpu_cost
    exit "$exit_status"
}

remote_step_kind() {
    if [[ "$CMD" != final ]]; then printf '%s\n' "$CMD"; return; fi
    local verb kind
    while IFS=$'\t' read -r verb kind; do
        if [[ "$verb" == "$MAC_VERB" ]]; then printf '%s\n' "$kind"; return; fi
    done < "$HOLD_WAIT_DIR/remote-step-kinds"
}

try_mac_test() {
    record_remote_wait() {
        if [[ "$selected_is_mac" == 1 ]]; then
            step_state waiting_mac
        elif [[ -z "${PINNED_TARGET:-}" && ( "$selected_target" == hana-gpu || "$selected_target" == cargo-aws ) &&
                "$LAST_TARGET_REASON" != busy && "$LAST_TARGET_REASON" != blocked ]]; then
            # The queue does not offer this AWS target again after the refusal.
            step_state waiting_hold
        else
            step_state waiting_ssh "$selected_target"
        fi
    }

    exec_mac_runner() {
        eval "exec $runner_stdout_fd>&- $runner_stderr_fd>&-"
        if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        if [[ -n "$MAC_SOURCE_ROOT" && "$runner_root" == "$MAC_SOURCE_ROOT" ]]; then
            if [[ "$runner" != /* ]]; then runner=$PWD/$runner; fi
            # Keep Cargo's start folder when the runner uses a staged checkout.
            local prefix
            prefix=$(git rev-parse --show-prefix) || exit $?
            cd -- "$runner_root/$prefix" || exit $?
        fi
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 && "${TOKEN_HELD:-0}" == 1 ]]; then
            export VERIFY_STEP_OWNER_SOURCE="$STEP_OWNER_PY" VERIFY_PROCESS_GROUP_LIB="$VERIFY_LIVE_SCRIPTS/lib"
            VERIFY_PY_HELPER=STEP_OWNER_PY exec_verify_live_python -c "$STEP_OWNER_PY" \
                "$BOARD_DIR/locks/cargo.d" "${TOKEN_OWNER_PID:-$$}" "${VERIFY_LIVE_PY:-$PY}" "$runner" "${runner_args[@]}"
        elif [[ -z ${VERIFY_MAC_ENVIRONMENT[0]+set} ]]; then
            exec_verify_live_python "$runner" "${runner_args[@]}"
        else
            VERIFY_PY_HELPER=VERIFY_MAC_ENV_PY exec_verify_live_python -c "$VERIFY_MAC_ENV_PY" "$runner" "${runner_args[@]}" \
                3< <(printf '%s\0' "${VERIFY_MAC_ENVIRONMENT[@]}")
        fi
    }
    write_mac_log() {
        local result=$1 status=0
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        if [[ -z "$result" ]]; then exec tee -a "/dev/fd/$MAC_LOG_FD"; fi
        tee -a "/dev/fd/$MAC_LOG_FD" || status=$?
        if printf '%d\n' "$status" > "$result.new"; then mv -f -- "$result.new" "$result" || true; fi
        return "$status"
    }

    finish_mac_log() {
        local pid=$1 result=$2 status=0
        wait "$pid" 2>/dev/null || status=$?
        if [[ "${VERIFY_RESUMED:-0}" == 1 && "$status" == 127 && -n "$result" ]]; then
            "$BASH" "$VERIFY_START_DIR/../lib/wait.sh" --interval 0.05 --pid "$pid" || return $?
            if [[ ! -r "$result" ]] || ! read -r status < "$result" || [[ ! "$status" =~ ^[0-9]+$ ]]; then
                status=2
            fi
        fi
        return "$status"
    }

    finish_mac_runner_wait() {
        local runner_status=$1
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
            : > "$TREE_WATCH_DIR/state.tree_changed.workload"
            cancel_tree_run
        fi
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 && -n "${MEND_LOG:-}" ]]; then
            finish_mac_log "$runner_stdout_pid" "$mac_tee_stdout_status" || true
            finish_mac_log "$runner_stderr_pid" "$mac_tee_stderr_status" || true
            cat "$MAC_LOG_FILE" >> "$MEND_LOG" || true
        elif [[ "$selected_target" == hana-gpu && "$MAC_VERB" == clippy && "$runner_status" == 101 && -n "${CLIPPY_LOG:-}" ]]; then
            # Drain both streams before the repair check reads the diagnostics.
            if ! finish_mac_log "$runner_stdout_pid" "$mac_tee_stdout_status" ||
                ! finish_mac_log "$runner_stderr_pid" "$mac_tee_stderr_status" || ! cat "$MAC_LOG_FILE" >>"$CLIPPY_LOG"; then
                CLIPPY_DIAGNOSTICS_INCOMPLETE=1
            fi
        fi
        if [[ "$mac_owns_watch" == 1 ]]; then finish_tree_watch; fi
        trap - INT TERM HUP
        eval "$caller_traps"
        MAC_RUNNER_PID=""
        release_wait_claim || return $?
    }
    local runner_status=0 result_status result_text="" result_word="" result_reason=""
    local result_seconds="" result_holder="" result_fetch=failed result_usable=0
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 && "$VERIFY_WAIT_KIND" == mac-runner ]]; then
        VERIFY_WAIT_RESTORING=0
        eval "$VERIFY_WAIT_MAC"
        if [[ ! -r "$VERIFY_WAIT_STATUS_PATH" ]] || ! read -r runner_status < "$VERIFY_WAIT_STATUS_PATH" ||
            [[ ! "$runner_status" =~ ^[0-9]+$ ]]; then
            runner_status=2
        fi
        rm -f -- "$mac_worker" "$VERIFY_WAIT_STATUS_PATH" || true
    else
        local selected_target selected_is_mac=0
        LAST_TARGET_OUTCOME="" LAST_TARGET_REASON=""
        selected_target=$(target_for_settings "$1")
        if [[ "$(target_platform "$selected_target")" == macos ]]; then selected_is_mac=1; fi
        if [[ "$selected_is_mac" == 1 ]]; then step_state waiting_mac; else step_state waiting_ssh "$selected_target"; fi
        MAC_PASSED=0
        local caller_traps
        caller_traps="$(trap -p INT TERM HUP)"
        trap 'forward_mac_runner_signal INT 130' INT
        trap 'forward_mac_runner_signal TERM 143' TERM
        trap 'forward_mac_runner_signal HUP 129' HUP
        REMOTE_BUILD_TARGET_DIR=""
        local mac_owns_watch=0 name
        MAC_FIX_RESULT=""
        local runner_root=${STEP_REMOTE_REPO_ROOT:-${DOC_REPO_TOP:-$(git rev-parse --show-toplevel)}}
        local runner_args=(run --repo-root "$runner_root"
            --package "$PKG" --call-id "$BUILDLOG_CALL_ID" --settings "$1"
            --assignment-file "$PLACEMENT_ASSIGNMENT_FILE")
        if [[ -n "${BUILDLOG_RUN:-}" ]]; then runner_args+=(--run-id "$BUILDLOG_RUN"); fi
        if [[ -s "$HOLD_WAIT_DIR/ssh-reservation" ]]; then
            local reserved_target reserved_settings
            IFS=$'\t' read -r reserved_target reserved_settings < "$HOLD_WAIT_DIR/ssh-reservation"
            if [[ "$reserved_target" != "$selected_target" || "$reserved_settings" != "$1" ]]; then
                return 0
            fi
            local claim_id episode attempt claim_session
            IFS=$'\t' read -r claim_id episode attempt claim_session < "$HOLD_WAIT_DIR/ssh-reservation.identity"
            runner_args+=(--claim-owner-pid $$ --claim-id "$claim_id" --episode "$episode" --attempt "$attempt"
                --claim-session "$claim_session")
        fi
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 0 ]] && declare -F release_token >/dev/null; then
            release_token || return $?
        fi
        if [[ "$MAC_VERB" != nextest ]]; then runner_args+=(--verb "$MAC_VERB"); fi
        local remote_kind
        remote_kind=$(remote_step_kind)
        runner_args+=(--kind "$remote_kind")
        if [[ "$CMD" == doc && -n "$MAC_SOURCE_ROOT" ]]; then
            runner_args+=(--source-root "$MAC_SOURCE_ROOT")
        fi
        if [[ "${2:-}" == busy || "${2:-}" == blocked ]]; then
            runner_args+=(--last-decline "$2")
        fi
        local MAC_ENV_NAMES=( ${MAC_ENV_NAMES[@]+"${MAC_ENV_NAMES[@]}"} )
        local VERIFY_MAC_ENVIRONMENT=( ${VERIFY_MAC_ENVIRONMENT[@]+"${VERIFY_MAC_ENVIRONMENT[@]}"} )
        if [[ "$CMD" == final && "$MAC_VERB" == nextest ]]; then
            for name in ${VERIFY_TEST_ENVIRONMENT[@]+"${VERIFY_TEST_ENVIRONMENT[@]}"}; do
                MAC_ENV_NAMES+=("${name%%=*}")
                VERIFY_MAC_ENVIRONMENT+=("$name")
            done
        fi
        for name in ${MAC_ENV_NAMES[@]+"${MAC_ENV_NAMES[@]}"}; do runner_args+=(--env "$name"); done
        if [[ "$MAC_FETCH_GIVEN" == 1 ]]; then runner_args+=(--fetch "$MAC_FETCH"); fi
        MAC_RESULT_FILE="$(mktemp "$HOLD_WAIT_DIR/mac-result.XXXXXX")"
        runner_args+=(--result "$MAC_RESULT_FILE")
        if [[ "$FILTER_RUN" -eq 1 ]]; then
            runner_args+=(--filter-run)
        fi
        if [[ "$MAC_VERB" == nextest ]]; then
            runner_args+=(-- "${NEXTEST_ARGS[@]}")
        else
            runner_args+=(-- "${MAC_VERB_ARGS[@]}")
        fi

        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 ]]; then
            export BUILDLOG_TARGET=natedev
        else
            export BUILDLOG_TARGET="$selected_target"
        fi
        # A Mac pass is recorded like a natedev one, judged on the tree as it was
        # when the Mac run began, with the output it printed.
        if [[ "$CMD" == test && -z "$TREE_WATCH_PID" ]]; then
            start_tree_watch
            mac_owns_watch=1
        elif [[ -n "${CACHE_DIR}" && -z "$TREE_WATCH_PID" ]]; then
            set_verdict_keys
        fi
        MAC_LOG_FILE="$(mktemp "$HOLD_WAIT_DIR/mac-output.XXXXXX")"
        # Both tee processes inherit this descriptor before a signal removes the file.
        # A free descriptor keeps an inherited lease descriptor open; a fixed number can close it.
        MAC_LOG_FD=$(first_free_fd 74)
        eval "exec $MAC_LOG_FD>>"'"$MAC_LOG_FILE"'
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 ]]; then step_state on_natedev
        elif [[ "$selected_is_mac" == 1 ]]; then step_state on_mac
        else step_state on_ssh "$selected_target"; fi
        # Apply forwarded values in Python. Bash can make these names readonly or arrays.
        # The pipe preserves bytes and keeps values outside argv.
        local VERIFY_MAC_ENV_PY='
import os
import runpy
import sys

with open(3, "rb") as handoff:
    for entry in handoff.read().split(b"\0"):
        if entry:
            name, value = entry.split(b"=", 1)
            os.environb[name] = value
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'
        local runner="$MAC_RUNNER"
        if [[ "$selected_target" == hana-gpu || "$selected_target" == cargo-aws ]]; then
            runner="${LIVE_BUILD_TARGETS_SCRIPT:-$BUILD_TARGETS_SCRIPT}"
            if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 0 ]]; then
                BOX_COST_TARGET=$selected_target
                HANA_GPU_COST_ACTIVE=1
                HANA_GPU_COST_ARGS+=(--assignment "$PLACEMENT_EPISODE" "$PLACEMENT_ATTEMPT")
            fi
            runner_args=(run-hana-gpu --assignment-file "$PLACEMENT_ASSIGNMENT_FILE"
                --repo-root "$runner_root" --package "$PKG"
                --result-file "$MAC_RESULT_FILE" --kind "$remote_kind"
                ${GPU_RUN_FLAGS[@]+"${GPU_RUN_FLAGS[@]}"} -- "${PLACEMENT_COMMAND[@]}")
        fi
        local runner_stdout_fd runner_stderr_fd runner_stdout_pid runner_stderr_pid
        local mac_tee_stdout_status="" mac_tee_stderr_status=""
        if [[ "${verify_can_handoff:-0}" == 1 && ( -n "${MEND_LOG:-}" || -n "${CLIPPY_LOG:-}" ) ]]; then
            mac_tee_stdout_status=$MAC_LOG_FILE.stdout
            mac_tee_stderr_status=$MAC_LOG_FILE.stderr
        fi
        runner_stdout_fd=$(first_free_fd 74)
        eval "exec $runner_stdout_fd> "'>(write_mac_log "$mac_tee_stdout_status")'
        runner_stdout_pid=${!:-}
        runner_stderr_fd=$(first_free_fd 74)
        eval "exec $runner_stderr_fd> "'>(
            eval "exec $runner_stdout_fd>&-"
            write_mac_log "$mac_tee_stderr_status" >&2
        )'
        runner_stderr_pid=${!:-}
        MAC_RUNNER_PRIOR_JOB=${!:-}
        MAC_RUNNER_LAUNCHING=1
        local mac_wait_file="" mac_worker=""
        local MAC_RUNNER_SUPERVISOR_PID="" mac_ready_fd=""
        if [[ "${verify_can_handoff:-0}" == 1 && -r "$VERIFY_START_DIR/verify_wait_child.sh" ]]; then
            mac_worker=$(mktemp "$HOLD_WAIT_DIR/mac-worker.XXXXXX") || return $?
            mac_wait_file="$mac_worker.status"
            local mac_pipe_fd
            mac_pipe_fd=$(first_free_fd 74)
            {
                printf 'set -euo pipefail\n'
                declare -p runner_stdout_fd runner_stderr_fd runner_root runner runner_args VERIFY_MAC_ENVIRONMENT \
                    VERIFY_LIVE_SCRIPTS STEP_OWNER_PY BOARD_DIR TOKEN_OWNER_PID MAC_SOURCE_ROOT VERIFY_SESSION_TEMP_FD \
                    VERIFY_EXIT_STDERR_FD MAC_LOG_FILE HANA_GPU_LOCAL_LINT TOKEN_HELD VERIFY_MAC_ENV_PY VERIFY_LIVE_PY \
                    VERIFY_LIVE_REAL_PY PY VERIFY_PY_TRACE VERIFY_TRACE_REAL_PY 2>/dev/null || true
                declare -f exec_mac_runner exec_verify_live_python close_verify_exit_stderr
                printf 'exec %s>&-\nexec_mac_runner\n' "$mac_pipe_fd"
            } > "$mac_worker" || return $?
            local -a owner_watch=()
            if [[ "$selected_target" == cargo-aws ]]; then
                VERIFY_WAIT_OWNER_START=$(verify_wait_owner_start "$$") || return $?
                owner_watch=(--watch-owner "$$" "$VERIFY_WAIT_OWNER_START")
            fi
            mac_ready_fd=$mac_pipe_fd
            eval "exec $mac_ready_fd< "'<(
                if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
                [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                eval "exec $mac_ready_fd>&1"
                exec "$BASH" "$VERIFY_START_DIR/verify_wait_child.sh" "${owner_watch[@]}" "$mac_wait_file" 0 \
                    "$runner_stdout_fd" "$runner_stderr_fd" "$BASH" "$mac_worker"
            )'
            MAC_RUNNER_SUPERVISOR_PID=$!
            IFS= read -r -u "$mac_ready_fd" MAC_RUNNER_PID || return $?
            local verify_completion_fd=$mac_ready_fd
            mac_ready_fd=""
        else
            (exec_mac_runner) >&"$runner_stdout_fd" 2>&"$runner_stderr_fd" &
            MAC_RUNNER_PID=$!
        fi
        MAC_RUNNER_LAUNCHING=0
        eval "exec $runner_stdout_fd>&- $runner_stderr_fd>&-"
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
            printf 'child %s%s\n' "$MAC_RUNNER_PID" "${MAC_RUNNER_SUPERVISOR_PID:+ $MAC_RUNNER_SUPERVISOR_PID}" > "$TREE_WATCH_DIR/state.tree_changed.workload"
            cancel_tree_run
        fi
        if [[ -n "$MAC_RUNNER_SUPERVISOR_PID" ]]; then
            local VERIFY_WAIT_MAC
            VERIFY_WAIT_MAC=$(declare -p selected_target selected_is_mac caller_traps mac_owns_watch \
                runner_stdout_pid runner_stderr_pid mac_tee_stdout_status mac_tee_stderr_status mac_worker)
            if [[ ! -s "$mac_wait_file" ]]; then
                exec_verify_wait mac-runner "$MAC_RUNNER_SUPERVISOR_PID" "$mac_wait_file" || true
            fi
            eval "exec $verify_completion_fd<&-"
            wait "$MAC_RUNNER_SUPERVISOR_PID" || runner_status=$?
            rm -f -- "$mac_worker" "$mac_wait_file" || true
        elif wait "$MAC_RUNNER_PID"; then
            runner_status=0
        else
            runner_status=$?
        fi
    fi
    finish_mac_runner_wait "$runner_status" || return $?

    if result_text="$(verify_helper "$VERIFY_START_DIR/runner_result.py" \
        "$MAC_RESULT_FILE" "$runner_status" "$selected_is_mac")"; then
        result_usable=1
        {
            IFS= read -r result_word || true
            IFS= read -r result_reason || true
            IFS= read -r result_seconds || true
            IFS= read -r result_holder || true
            IFS= read -r result_fetch || true
            IFS= read -r MAC_FIX_RESULT || true
            IFS= read -r REMOTE_BUILD_TARGET_DIR || true
        } <<< "$result_text"
    else
        result_status=$?
        if [[ "$result_status" != 1 ]]; then
            printf 'verify.sh: runner_result.py failed (status %s); the Mac result is not used\n' "$result_status" >&2
        fi
    fi
    if [[ -d "$MAC_RESULT_FILE" ]]; then
        rmdir "$MAC_RESULT_FILE" 2>/dev/null || true
    else
        rm -f "$MAC_RESULT_FILE"
    fi
    MAC_RESULT_FILE=""

    if [[ "$selected_target" == cargo-aws && "$result_usable" == 0 ]]; then
        local saved_exit
        if saved_exit=$(verify_helper "$BUILD_TARGETS_SCRIPT" recover-cargo-result --assignment-file "$PLACEMENT_ASSIGNMENT_FILE"); then
            case "$saved_exit" in
                0) result_word=passed result_usable=1 runner_status=0 ;;
                100|101) result_word=failed result_usable=1 runner_status=$saved_exit ;;
            esac
        fi
    fi
    if [[ "$selected_is_mac" == 1 && "$result_usable" == 0 ]]; then
        local launch
        launch=$(verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" placement-status --launch-only \
            --episode "$PLACEMENT_EPISODE" --attempt "$PLACEMENT_ATTEMPT") || launch=unknown
        # not_started: the runner reported a settled refusal: nothing of the step runs. The Mac claim can stay.
        if [[ "$launch" != available && "$launch" != not_started ]]; then
            result_word=lost result_reason=cleanup_unconfirmed result_usable=1
        fi
    fi
    if [[ "$result_usable" == 0 ]]; then
        BUILDLOG_MAC=declined
        BUILDLOG_MAC_REASON=runner
        BUILDLOG_MAC_S=""
        BUILDLOG_MAC_HOLDER=""
        if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
        rm -f "$MAC_LOG_FILE"
        MAC_LOG_FILE=""
        export BUILDLOG_TARGET=""
        LAST_TARGET_OUTCOME=declined LAST_TARGET_REASON=runner
        if [[ "$selected_is_mac" == 0 ]]; then
            BUILDLOG_MAC="" BUILDLOG_MAC_REASON="" BUILDLOG_MAC_S="" BUILDLOG_MAC_HOLDER=""
        fi
        record_remote_wait
        return
    fi

    LAST_TARGET_OUTCOME="$result_word" LAST_TARGET_REASON="$result_reason"
    if [[ "$CMD" == lint && "${HANA_GPU_LOCAL_LINT:-0}" == 0 && "$MAC_VERB" == mend-* &&
            ( "$result_word" == passed || "$result_word" == failed ) ]]; then
        LINT_USED_REMOTE_MEND=1
    fi
    if [[ "$CMD" == lint && "${HANA_GPU_LOCAL_LINT:-0}" == 0 && "$MAC_VERB" == clippy && "$result_word" == passed ]]; then
        LINT_CLIPPY_HOST=$selected_target
    fi
    BUILDLOG_MAC="$result_word"
    BUILDLOG_MAC_REASON="$result_reason"
    BUILDLOG_MAC_S="$result_seconds"
    BUILDLOG_MAC_HOLDER=""
    if [[ "$result_word" == declined && "$result_reason" == busy ]]; then
        BUILDLOG_MAC_HOLDER="$result_holder"
    fi
    if [[ "$selected_is_mac" == 0 ]]; then
        BUILDLOG_MAC="" BUILDLOG_MAC_REASON="" BUILDLOG_MAC_S="" BUILDLOG_MAC_HOLDER=""
    fi
    if [[ ( "$selected_target" == hana-gpu || "$selected_target" == cargo-aws ) && "${HANA_GPU_LOCAL_LINT:-0}" == 0 &&
            ( "$result_word" == passed || "$result_word" == failed ) ]]; then
        HANA_GPU_COST_ARGS+=(--completed)
    fi
    case "$result_word" in
        declined|lost|hana_command_admission_refused)
            if [[ "$selected_target" == cargo-aws ]]; then finish_hana_gpu_cost; fi
            if [[ "$result_word" == declined && -n "$result_seconds" ]]; then
                printf '%s\n' "$result_seconds" >> "$BUILDLOG_HOLD_WAIT_FILE"
            fi
            if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
            rm -f "$MAC_LOG_FILE"
            MAC_LOG_FILE=""
            export BUILDLOG_TARGET=""
            if [[ "$selected_is_mac" == 1 && "$result_word" == lost \
                    && "$result_reason" == cleanup_unconfirmed ]]; then
                echo 'verify.sh: Mac cleanup is unconfirmed; stop and submit again' >&2
                exit 2
            fi
            record_remote_wait
            return
            ;;
        failed|prelaunch_failed)
            if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
            rm -f "$MAC_LOG_FILE"
            MAC_LOG_FILE=""
            if [[ "${linux_coverage:-0}" == 1 ||
                    ( ( "$selected_target" == hana-gpu || "$selected_target" == cargo-aws ) && "${HANA_GPU_LOCAL_LINT:-0}" == 0 ) ]]; then
                printf 'verify.sh: %s failed on %s (exit %s).\n' "$MAC_VERB" "$selected_target" "$runner_status" >&2
            fi
            if [[ "$MAC_FINISH_CALL" == 0 ]]; then return "$runner_status"; fi
            note_event failed "${SECONDS}" 0 "" 0 "$runner_status"
            finish_hana_gpu_cost
            exit "$runner_status"
            ;;
        passed)
            if [[ "$MAC_FETCH_GIVEN" == 1 && "$result_fetch" != fetched ]]; then
                if [[ "$FILTER_RUN" == 1 ]]; then BUILDLOG_MAC=passed_filter; else BUILDLOG_MAC=passed_full; fi
                printf 'verify.sh: FAIL: the tests passed on the Mac, but --fetch %s brought nothing back (%s).\n' "$MAC_FETCH" "$result_fetch" >&2
                if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
                rm -f "$MAC_LOG_FILE"
                MAC_LOG_FILE=""
                note_event failed "$SECONDS" 0 "" 0 2
                exit 2
            fi
            MAC_PASSED=1
            if [[ "$MAC_FINISH_CALL" == 0 ]]; then
                if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
                rm -f "$MAC_LOG_FILE"
                MAC_LOG_FILE=""
                if [[ ( "$selected_target" == hana-gpu || "$selected_target" == cargo-aws ) && "${HANA_GPU_LOCAL_LINT:-0}" == 0 ]]; then
                    printf 'verify.sh: %s passed on %s.\n' "$MAC_VERB" "$selected_target"
                fi
                return 0
            fi
            if [[ "$selected_is_mac" == 0 ]]; then
                record_remote_pass "$MAC_LOG_FILE" "$result_seconds" "$selected_target"
                echo "verify.sh: PASS on $selected_target (Linux)."
                note_event ran "${SECONDS}" 0 "" 0 0
                finish_hana_gpu_cost
                exit 0
            fi
            finish_mac_pass "$MAC_LOG_FILE" "$result_seconds"
            ;;
    esac
}

# Ends the call on a Mac pass, filtered or full. Before CI either machine
# answers a test; CI is the protection (user, 2026-10-16).
finish_mac_pass() {
    if [[ "$FILTER_RUN" -eq 1 ]]; then
        BUILDLOG_MAC=passed_filter
    else
        BUILDLOG_MAC=passed_full
    fi
    record_remote_pass "$1" "$2" mac
    echo "verify.sh: PASS on the Mac (macOS), so nothing ran on natedev."
    note_event ran "${SECONDS}" 0 "" 0 0
    exit 0
}

# Check the hold without announcing a wait before placement.
check_routing_hold() {
    local admission=0
    if build_hold_nothing_held; then
        if [[ -f "$HOLD_WAIT_DIR/last-routing-diagnostic" ]]; then
            rm -f -- "$HOLD_WAIT_DIR/last-routing-diagnostic"
        fi
        return 0
    fi
    verify_helper "$BUILD_TARGETS_SCRIPT" register-local --call-id "$BUILDLOG_CALL_ID" --pid $$ --session "${PLACEMENT_SESSION:-}" \
        2>"$HOLD_WAIT_DIR/routing-diagnostic" || admission=$?
    if (( admission != 10 )); then
        cat "$HOLD_WAIT_DIR/routing-diagnostic" >&2
    fi
    build_hold_check_result "$admission" register-local
}

initialize_step_record() {
    local answer table line name eligibility reason settings platform extra status=0 decision_reason="no eligible SSH target"
    local eligible_names="" mac_names="" mac_disk_exclusions=""
    local arguments=(constraints --new-step --probe-marks-file "$HOLD_WAIT_DIR/probe-marks" --kind "$CMD" --repo-root "$PWD")
    NATEDEV_FOLLOWUP_FILE=""
    case "$CMD" in
        check|lint)
            # Cache lookup uses this list. A Mac pass uses the current settings.
            NATEDEV_FOLLOWUP_FILE="$HOLD_WAIT_DIR/natedev-followup"
            arguments+=(--natedev-followup-file "$NATEDEV_FOLLOWUP_FILE") ;;
    esac
    if [[ "$CMD" == final ]]; then arguments+=(--remote-kinds-file "$HOLD_WAIT_DIR/remote-step-kinds"); fi
    PKG="${ARGS[0]:-}"
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then PKG=$VERIFY_PACKAGE; fi
    arguments+=(--package "$PKG")
    if [[ "$MAC_ONLY" == 1 ]]; then arguments+=(--mac); fi
    if [[ "$LOCAL_ONLY" == 1 ]]; then arguments+=(--local "$LOCAL_REASON"); fi
    if [[ -n "$PINNED_TARGET" ]]; then arguments+=(--target "$PINNED_TARGET"); fi
    if [[ "$CMD" == test && "${GPU_TEST_MODE:-}" == only ]]; then
        arguments+=(--gpu-targets)
    fi
    answer=$(verify_helper "$BUILD_TARGETS_SCRIPT" "${arguments[@]}") || status=$?
    if (( status != 0 )); then
        printf 'verify.sh: target eligibility check failed (exit %s); step refused\n' "$status" >&2
        exit "$status"
    fi
    line=${answer%%$'\n'*}
    case "$line" in
        any_target) STEP_RUNS_ON=any_target; table=${answer#*$'\n'} ;;
        natedev_only\ *) decision_reason=${line#natedev_only }; table=${answer#*$'\n'} ;;
        *)
            printf 'verify.sh: target eligibility check returned no decision; step refused\n' >&2
            exit 2 ;;
    esac
    if [[ -z "$table" || "$table" == "$line" && "$line" != *$'\t'* ]]; then
        printf 'verify.sh: target eligibility check returned no targets; step refused\n' >&2
        exit 2
    fi
    while IFS=$'\t' read -r name eligibility reason settings platform extra; do
        if [[ -z "$name" || ( "$eligibility" != eligible && "$eligibility" != excluded ) || -z "$reason" || -z "$settings" || -n "$extra" ]]; then
            printf 'verify.sh: target eligibility check returned invalid targets; step refused\n' >&2
            exit 2
        fi
        if [[ "$eligibility" == excluded && "$reason" == disk && "$platform" == macos ]]; then
            mac_disk_exclusions+="${mac_disk_exclusions:+,}$name"
        fi
        if [[ "$settings" != - && "$eligibility" == eligible ]]; then
            if [[ "$eligibility" == eligible && "$STEP_RUNS_ON" == natedev_only && "$decision_reason" != disk ]]; then
                printf 'verify.sh: target eligibility answer differs from its targets; step refused\n' >&2
                exit 2
            fi
            eligible_names+="${eligible_names:+,}$name"
            if [[ "$platform" == macos ]]; then mac_names+="${mac_names:+,}$name"; fi
        elif [[ "$eligibility" == eligible && "$settings" == - ]]; then
            eligible_names+="${eligible_names:+,}$name"
        fi
    done <<< "$table"
    STEP_TARGET_TABLE=$table
    STEP_MAC_DISK_EXCLUSIONS=$mac_disk_exclusions
    if step_can_retry; then
        while IFS=$'\t' read -r name eligibility reason settings platform; do
            if [[ "$settings" != - && "$eligibility" == eligible ]]; then
                MAC_LEAVE_SETTINGS="$settings"
                break
            fi
        done <<< "$table"
    fi
    local record_args=(write --call-id "$BUILDLOG_CALL_ID" --pid "$$"
        --repo "$(git rev-parse --show-toplevel)" --kind "$CMD"
        --runs-on "$STEP_RUNS_ON" --reason "$decision_reason" --state waiting_hold
        --mac-disk-exclusions "$mac_disk_exclusions")
    if [[ "$STEP_RUNS_ON" == any_target ]]; then
        record_args+=(--eligible-targets "$eligible_names" --mac-targets "$mac_names")
    fi
    if [[ -n "$PINNED_TARGET" ]]; then record_args+=(--pinned-target "$PINNED_TARGET"); fi
    record_args+=(--package "$PKG")
    local report
    report=$(unset BUILDLOG_CALL_ID; verify_helper "$STEP_RECORD_SCRIPT" "${record_args[@]}" --report) || exit 2
    {
        IFS= read -r VERIFY_MONOTONIC_OFFSET_US
        IFS= read -r STEP_RECORD_PATH
        IFS= read -r STEP_STATE_PATH
    } <<< "$report"
    STEP_RECORD_TEXT=$(< "$STEP_RECORD_PATH")
    STEP_RECORD_ACTIVE=1
    export BUILDLOG_MEM_WAIT_FIRST_FILE="${BUILDLOG_MEM_WAIT_FIRST_FILE:-$HOLD_WAIT_DIR/first-queued-at}"
    if [[ ! -s "$BUILDLOG_MEM_WAIT_FIRST_FILE" ]]; then
        printf '%s\n' "${BUILDLOG_MEM_WAIT_SINCE:-${EPOCHSECONDS:-$(date +%s)}}" > "$BUILDLOG_MEM_WAIT_FIRST_FILE"
    fi
    export BUILDLOG_MEM_WAIT_SINCE="$(< "$BUILDLOG_MEM_WAIT_FIRST_FILE")"
    export BUILDLOG_CALL_ID
    if [[ "$MAC_ONLY" == 1 ]]; then
        printf 'verify.sh: Mac only (%s): route movable steps to the Mac.\n' "$MAC_REASON" >&2
    fi

}

needs_natedev_followup() {
    [[ "$STEP_ASSIGNED_PLATFORM" == macos && "$MAC_ONLY" == 0 && "$LOCAL_ONLY" == 0 && -z "$PINNED_TARGET" ]] || return 1
    local decision
    decision=$(verify_helper "$BUILD_TARGETS_SCRIPT" natedev-coverage --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" \
        --settings "$STEP_ASSIGNED_SETTINGS" --repo-root "$PWD" --package "$PKG") || {
        PLACEMENT_FAILED=1
        exit 2
    }
    case "$decision" in
        not-required) return 1 ;;
        required|required\ *)
            IFS=' ' read -r _ MAC_COVERAGE_SOURCE_KEY <<< "$decision"
            LINT_USED_DUAL_JUDGMENT=1 ;;
        *)
            echo 'verify.sh: invalid Linux-only package coverage decision after the Mac pass.' >&2
            PLACEMENT_FAILED=1
            exit 2 ;;
    esac
}

current_coverage_source() {
    local repository snapshot tree key
    repository=$(git rev-parse --show-toplevel) || return $?
    if [[ "$repository" == "${COPIES_STEP_SOURCE:-}" ]]; then
        snapshot=$(verify_helper "$STEP_COPIES_SCRIPT" snapshot-tree --repo "$repository") || return $?
        read -r tree key _ <<< "$snapshot"
        printf '%s\n' "$key"
    else
        verify_helper "$BUILD_TARGETS_SCRIPT" source-key --repo-root "$repository"
    fi
}

coverage_tree_changed() {
    echo 'verify.sh: the tree changed between the Mac and natedev runs.' >&2
    exit "$TREE_CHANGED_STATUS"
}

coverage_source_unavailable() {
    echo 'verify.sh: cannot confirm the same tree for the Mac and natedev runs.' >&2
    exit "$TREE_CHANGED_STATUS"
}

require_coverage_source() {
    local current
    current=$(current_coverage_source) || coverage_source_unavailable
    [[ -n "$current" ]] || coverage_source_unavailable
    [[ "$current" == "$VERIFY_COVERAGE_SOURCE_KEY" ]] || coverage_tree_changed
}

start_coverage_watch() {
    VERIFY_COVERAGE_SOURCE_KEY=$1
    VERIFY_COVERAGE_OWNS_WATCH=0
    [[ -n "$VERIFY_COVERAGE_SOURCE_KEY" ]] || coverage_source_unavailable
    if [[ -z "$TREE_WATCH_PID" ]]; then
        start_tree_watch
        VERIFY_COVERAGE_OWNS_WATCH=1
        [[ -n "$TREE_WATCH_PID" ]] || coverage_source_unavailable
    fi
    require_coverage_source
}

finish_coverage_watch() {
    require_coverage_source
    if (( VERIFY_COVERAGE_OWNS_WATCH )); then finish_tree_watch; fi
}

judge_coverage_tree() {
    local VERIFY_COVERAGE_SOURCE_KEY VERIFY_COVERAGE_OWNS_WATCH status=0
    start_coverage_watch "$1"
    shift
    "$@" || status=$?
    finish_coverage_watch
    return "$status"
}

record_coverage_result() {
    if (( $1 == 0 )); then
        STEP_PASSED_MAC_TARGET=$VERIFY_COVERAGE_TARGET
    else
        LINT_NATEDEV_FOLLOWUP_STATUS=$1
    fi
}

run_natedev_followup() {
    local restore="" name
    for name in LOCAL_ONLY LOCAL_REASON LOCAL_FACT STEP_FORCE_MAC LINT_MEMORY_JUDGMENT BUILDLOG_LOCAL_REASON VERIFY_NATEDEV_FOLLOWUP; do
        restore+=$(declare -p "$name" 2>/dev/null || printf 'unset %s' "$name")$'\n'
    done
    local VERIFY_STEP_RESTORE=$restore${VERIFY_STEP_RESTORE:-}
    # The package has Linux-only code: any free Linux machine runs the step (L2602 part a, producer 11:22).
    local LOCAL_FACT=linux-only
    local STEP_FORCE_MAC=0 LINT_MEMORY_JUDGMENT=0 VERIFY_NATEDEV_FOLLOWUP=1
    printf 'verify.sh: %s passed on the Mac; natedev now runs it for the Linux-only code.\n' "${command[cargo_index]}" >&2
    "$@"
}

# Reuse the call's decision. A hold check supplies the only local allow.
route_compiling_step() {
    finish_route_compiling_step() {
        if [[ "$MAC_PASSED" == 1 ]]; then
            STEP_RAN_ON_MAC=1
            BUILDLOG_PLACEMENT_PREPARED=0
        fi
    }
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 && "${VERIFY_WAIT_REPAIR_GRANT:-0}" != 1 ]]; then
        route_test || return $?
        finish_route_compiling_step
        return $?
    fi
    local command=$1
    STEP_RAN_ON_MAC=0 MAC_PASSED=0
    if [[ "${LINT_REPAIR_PENDING_GRANT:-0}" == 1 ]]; then
        local token_status=0 reason
        local VERIFY_WAIT_REPAIR_GRANT=1 verify_resume_token=${verify_can_handoff:-0}
        take_local_placement || token_status=$?
        VERIFY_WAIT_REPAIR_GRANT=0
        LINT_REPAIR_PENDING_GRANT=0
        if (( token_status == 0 )); then
            if reason=$(verify_helper "$VERIFY_START_DIR/../lint/lint_repair_grant.py" \
                    "$PLACEMENT_ASSIGNMENT_FILE" "$PLACEMENT_GRANT_FILE" "$PLACEMENT_EPISODE" "$$" "${LINT_COPY_TREE:-}" "$@"); then
                # Keep the sidecar that the grant uses to find its build scope.
                local grant_peak=$BUILDLOG_PEAK
                buildlog_begin "$@" || true
                BUILDLOG_PEAK=$grant_peak
                BUILDLOG_PLACEMENT_PREPARED=1
                LINT_REPAIR_REUSED_GRANT=1
                return 0
            fi
            echo "verify.sh: cannot reuse the judgment grant: ${reason:-grant check failed}. Requesting placement again." >&2
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                --pid "$PLACEMENT_OWNER_PID" --reason "the judgment grant cannot cover the lint repair" >/dev/null || return $?
        elif (( token_status != 10 )); then
            return "$token_status"
        fi
        unset BUILDLOG_SELECTED_LOCAL_GRANT BUILDLOG_PLACEMENT_FILE
    fi
    if [[ "${PLACEMENT_OUTCOME:-}" != retry ]]; then PLACEMENT_EPISODE=""; fi
    PLACEMENT_COMMAND=("$@")
    if [[ "$PINNED_TARGET" == hana-gpu && -n "$GPU_TEST_MODE" && "$1" == cargo && "${2:-}" == nextest ]]; then
        PLACEMENT_COMMAND=(env "HANA_GPU_TEST_MODE=$GPU_TEST_MODE" "$@")
    fi
    PLACEMENT_SESSION=$(verify_helper "$BUILD_TARGETS_SCRIPT" submitting-session) || return $?
    export PLACEMENT_SESSION
    if [[ -n "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
        local request_status=0
        placement_once || request_status=$?
        PLACEMENT_EPISODE=""
        exit "$request_status"
    fi
    buildlog_begin "$@" || true
    BUILDLOG_PLACEMENT_PREPARED=1
    if [[ "${STEP_WRITES_TREE:-0}" == 0 || "${HANA_GPU_LOCAL_LINT:-0}" == 1 ]]; then
        shift
        if [[ "$command" == env ]]; then
            while [[ "${1:-}" == *=* || "${1:-}" == -u ]]; do
                if [[ "$1" == -u ]]; then shift 2; else shift; fi
            done
            command=${1:-}
            shift || true
        fi
        if [[ "${1:-}" == +* ]]; then shift; fi
        MAC_VERB=${1:-}
        shift || true
        if [[ "$MAC_VERB" == mend && "${LINT_MAC_FIX:-0}" == 1 ]]; then MAC_VERB=mend-fix
        elif [[ "$MAC_VERB" == mend ]]; then MAC_VERB=mend-check; fi
        if [[ "$MAC_VERB" == clippy ]]; then LINT_CLIPPY_HOST=""; fi
        if [[ "$command" != cargo || ( "$MAC_VERB" != check && "$MAC_VERB" != doc && "$MAC_VERB" != clippy && "$MAC_VERB" != mend-check && "$MAC_VERB" != mend-fix && "$MAC_VERB" != build && "$MAC_VERB" != nextest ) ]]; then
            build_check_stop 2 'cannot route this compiling step to the Mac'
            return 2
        fi
        MAC_VERB_ARGS=()
        while (( $# )); do
            case "$MAC_VERB:$1" in
                doc:--no-deps|clippy:--all-targets|mend-check:--all-targets|mend-check:--fail-on-warn) shift ;;
                mend-fix:--all-targets|mend-fix:--fail-on-warn|mend-fix:--fix) shift ;;
                clippy:--allow-dirty|clippy:--allow-staged|clippy:--allow-no-vcs) shift ;;
                doc:--jobs) shift 2 ;;
                *) MAC_VERB_ARGS+=("$1"); shift ;;
            esac
        done
    fi
    MAC_FINISH_CALL=0
    if [[ "$CMD" == test ]]; then MAC_FINISH_CALL=1; fi
    # Placement and memory waits hold no cargo token; a local grant takes it in route_test.
    route_test || return $?
    finish_route_compiling_step
}

step_stopped_by_hold() {
    (( status > 128 )) || return 1
    local admission=0 call_id="$BUILDLOG_CALL_ID"
    (unset BUILDLOG_CALL_ID; verify_helper "$STEP_RECORD_SCRIPT" stopped --call-id "$call_id" \
        --consumed "$HOLD_WAIT_DIR/stops") || admission=$?
    case "$admission" in 0) return 0 ;; 1) ;; *) exit "$admission" ;; esac
    admission=0
    check_routing_hold || admission=$?
    case "$admission" in 0) return 1 ;; 10) return 0 ;; *) exit "$admission" ;; esac
}

# Read destination metadata from the assigned attempt.
target_platform() {
    printf '%s\n' "${STEP_ASSIGNED_PLATFORM:-linux}"
}

target_for_settings() {
    printf '%s\n' "${STEP_ASSIGNED_TARGET:-mac}"
}

release_wait_claim() {
    [[ -n "${HOLD_WAIT_DIR:-}" ]] || return 0
    local claim_id="" episode="" attempt="" claim_session="" target="" answer="" status=0
    if [[ -s "$HOLD_WAIT_DIR/ssh-reservation.identity" ]]; then
        if ! IFS=$'\t' read -r claim_id episode attempt claim_session < "$HOLD_WAIT_DIR/ssh-reservation.identity"; then
            echo 'verify.sh: cannot read the reservation identity for give-back' >&2
            status=1
        elif [[ ! -s "$HOLD_WAIT_DIR/ssh-reservation" ]]; then
            echo 'verify.sh: the saved reservation has no target for give-back' >&2
            status=12
        elif ! IFS=$'\t' read -r target _ < "$HOLD_WAIT_DIR/ssh-reservation"; then
            echo 'verify.sh: cannot read the reservation target for give-back' >&2
            status=1
        elif [[ -z "$target" || -z "$claim_id" || -z "$episode" || -z "$attempt" ]]; then
            echo 'verify.sh: the saved reservation has an incomplete claim identity' >&2
            status=12
        else
            answer="$(verify_helper "$MAC_TEST_SCRIPT" give-back --pid $$ --claim-id "$claim_id" \
                --episode "$episode" --attempt "$attempt" --target "$target" 2>&1)" || status=$?
            if (( status == 12 )) && [[ "$answer" == "cannot give back: process $$ holds no taken-over claim" ]]; then
                status=0
            elif (( status != 0 )); then
                printf 'verify.sh: Mac claim give-back failed: %s\n' "${answer:-exit $status}" >&2
            fi
        fi
        if (( status != 0 )); then
            CLAIM_GIVE_BACK_FAILED=1
            return "$status"
        fi
        verify_helper "$BUILD_TARGETS_SCRIPT" release-wait --pid $$ --claim-id "$claim_id" \
            --episode "$episode" --attempt "$attempt" --session "$claim_session" >/dev/null 2>&1 || true
    fi
    rm -f "$HOLD_WAIT_DIR/ssh-reservation" "$HOLD_WAIT_DIR/ssh-reservation.identity"
}



try_reserved_target() {
    [[ -n "${PLACEMENT_ASSIGNMENT_FILE:-}" && -s "$PLACEMENT_ASSIGNMENT_FILE" ]] || return 2
    [[ "${PLACEMENT_PROVIDER:-local}" != local ]] || return 2
    if [[ "$STEP_ASSIGNED_TARGET" != hana-gpu && "$STEP_ASSIGNED_TARGET" != cargo-aws && ! -f "$MAC_RUNNER" ]]; then
        release_wait_claim || return $?
        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" claim-failed --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" \
            --reason runner >/dev/null || return $?
        if [[ "$STEP_ASSIGNED_PLATFORM" == macos ]]; then
            BUILDLOG_MAC=declined BUILDLOG_MAC_REASON=runner BUILDLOG_MAC_S="" BUILDLOG_MAC_HOLDER=""
        fi
        LAST_TARGET_OUTCOME=declined LAST_TARGET_REASON=runner
        return 0
    fi
    local status=0 current_tree
    if [[ "$CMD" == doc && ! ( "${VERIFY_WAIT_RESTORING:-0}" == 1 && "$VERIFY_WAIT_KIND" == mac-runner ) ]]; then
        if [[ -z "${MAC_SOURCE_ROOT:-}" ]]; then
            doc_checkout "$DOC_REPO_TOP" "$DOC_TREE" || return $?
        fi
        current_tree="$(doc_tree)" || { status=$?; step_close_checkout || true; return "$status"; }
        if [[ "$current_tree" != "$DOC_TREE" ]]; then
            step_close_checkout || true
            echo 'verify.sh: the staged tree changed before doc ran; no doc pass record was written.' >&2
            return "$TREE_CHANGED_STATUS"
        fi
    fi
    try_mac_test "$STEP_ASSIGNED_SETTINGS" "${1:-}" || status=$?
    step_close_checkout || return $?
    return "$status"
}

pinned_target_refuse() {
    local reason=$1
    [[ "$reason" != command ]] || reason="the target cannot run this command"
    if [[ "$PINNED_TARGET" == hana-gpu && "$reason" == off ]]; then
        reason='cloud gates are off (enabled.hana-gpu=off in build_targets.conf)'
    fi
    printf 'verify.sh: target %s refused: %s\n' "$PINNED_TARGET" "$reason" >&2
    note_event failed "$SECONDS" 0 "" 0 2
    finish_hana_gpu_cost
    exit 2
}



mac_only_refuse() {
    local reason=$1 text
    case "$reason" in
        blocked) text="the Mac is blocked (/build:status names the holder and when it lifts)" ;;
        unreachable) text="the Mac cannot be reached (/build:status --probe)" ;;
        backoff) text="the Mac was unreachable a short time ago (retry backoff)" ;;
        disk) text="the Mac is below its free-space floor" ;;
        off) text="Mac offload is off" ;;
        repo) text="this repository has no Mac setting" ;;
        linux_only) text="the step covers a package that is Linux only on the Mac" ;;
        state) text="the Mac claim state cannot be read" ;;
        copy) text="the tree copy to the Mac failed" ;;
        no_tests) text="no test matched on the Mac" ;;
        lost) text="the link to the Mac dropped during the run" ;;
        runner) text="the Mac runner gave no usable result" ;;
        command) text="the Mac cannot run this command" ;;
        *) text=$reason ;;
    esac
    export BUILDLOG_TARGET=""
    if [[ "$CMD" == lint ]]; then
        printf 'verify.sh: %s on the Mac refused: %s.\n' "$CMD" "$text" >&2
    else
        printf 'verify.sh: %s on the Mac refused: %s; nothing ran on natedev.\n' "$CMD" "$text" >&2
    fi
    note_event failed "$SECONDS" 0 "" 0 2
    exit 2
}

PLACEMENT_STEP_NUMBER=0
PLACEMENT_CALL_NUMBER=0
PLACEMENT_EPISODE=""
PLACEMENT_OWNER_PID=$$
PLACEMENT_ADOPTED_ASSIGNMENT=0
PLACEMENT_EVIDENCE_EPISODE=""
PLACEMENT_EPISODE_FILE=""
PLACEMENT_SEEN_LINE=""
PLACEMENT_WAIT_SHORT=0
# The recorded group signal that route_test sent again last.
PLACEMENT_SIGNAL_SENT=""
PLACEMENT_COMMAND=()
PLACEMENT_ASSIGNMENT_FILE=""
PLACEMENT_GRANT_FILE=""
PLACEMENT_PROVIDER=""
PLACEMENT_OUTCOME=""
MAC_BACKOFF_PROBED=0

apply_placement_outcome() {
    [[ -n "${PLACEMENT_GRANT_FILE:-}" && -e "$PLACEMENT_GRANT_FILE.outcome" ]] || return 0
    local episode="" outcome=""
    IFS=$'\t' read -r episode outcome < "$PLACEMENT_GRANT_FILE.outcome" || true
    rm -f -- "$PLACEMENT_GRANT_FILE.outcome" || true
    unset BUILDLOG_SELECTED_LOCAL_GRANT BUILDLOG_PLACEMENT_FILE
    if [[ "$episode" != "$PLACEMENT_EPISODE" ]]; then outcome=unresolved; fi
    case "$outcome" in
        done|abandon)
            PLACEMENT_EPISODE="" BUILDLOG_PLACEMENT_EPISODE=""
            ;;
        retry) ;;
        *)
            outcome=unresolved
            PLACEMENT_CLEANUP_ERROR="could not cancel placement episode $PLACEMENT_EPISODE during step cleanup"
            printf 'verify.sh: %s\n' "$PLACEMENT_CLEANUP_ERROR" >&2
            ;;
    esac
    PLACEMENT_OUTCOME=$outcome
}

# A placement that fails before its step starts leaves the run without a
# verdict. 78 (wait) and the left-queue status are not failures. A refusal (2)
# prints its own reason; any other status is a crash of the placement tooling.
placement_failed() {
    case "$1" in
        78|"$LINT_LEFT_QUEUE_STATUS") return 0 ;;
        2)
            LAST_TARGET_OUTCOME=refused
            if [[ -n "${VERIFY_REPLACE_ARGS[0]:-}" ]]; then
                build_check_record_failure 'The queue refused the replacement.'
            fi ;;
        *) printf 'verify.sh: step placement failed with status %s before the step started; this is a tooling failure, not a result of the tree\n' "$1" >&2 ;;
    esac
    PLACEMENT_FAILED=1
}

publish_placement_wait() {
    local pending_wait=$1
    mv -- "$pending_wait" "${pending_wait%.pending}-$PLACEMENT_CALL_NUMBER" || true
}

record_verify_step_plan() {
    if [[ -n "${VERIFY_PLAN_PROGRESS:-}" && -s "$VERIFY_PLAN_PROGRESS" ]]; then
        read -r VERIFY_PLAN_NUMBER VERIFY_PLAN_TOTAL < "$VERIFY_PLAN_PROGRESS"
    fi
    VERIFY_PLAN_NUMBER=$((${VERIFY_PLAN_NUMBER:-${VERIFY_PLAN_OFFSET:-0}} + 1))
    local steps_left=$((${VERIFY_STEP_COUNT:-1} - ${BUILDLOG_VERIFY_POSITION:-1} + ${VERIFY_PLAN_FOLLOWUP:-0}))
    if (( steps_left < 0 )); then steps_left=0; fi
    local needed_total=$((VERIFY_PLAN_NUMBER + ${VERIFY_PLAN_REMAINING:-0} + steps_left))
    if (( ${VERIFY_PLAN_TOTAL:-0} < needed_total )); then VERIFY_PLAN_TOTAL=$needed_total; fi
    BUILDLOG_STEP_PLAN="$VERIFY_PLAN_NUMBER/$VERIFY_PLAN_TOTAL"
    if [[ -n "${VERIFY_PLAN_PROGRESS:-}" ]]; then
        printf '%s %s\n' "$VERIFY_PLAN_NUMBER" "$VERIFY_PLAN_TOTAL" > "$VERIFY_PLAN_PROGRESS" || return $?
    fi
    VERIFY_STEP_NUMBERED=1
}

save_verify_wait_state() (
    # Keep the state in the private folder for this call.
    umask 077
    set +u
    local variable
    local -a variables=()
    # Use name expansion to include variables without the export attribute.
    for variable in "${!A@}" "${!B@}" "${!C@}" "${!D@}" "${!E@}" "${!F@}" "${!G@}" \
                    "${!H@}" "${!I@}" "${!J@}" "${!K@}" "${!L@}" "${!M@}" "${!N@}" \
                    "${!O@}" "${!P@}" "${!Q@}" "${!R@}" "${!S@}" "${!T@}" "${!U@}" \
                    "${!V@}" "${!W@}" "${!X@}" "${!Y@}" "${!Z@}"; do
        [[ "$variable" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
        case "$variable" in
            BASH|BASH_*|BASHOPTS|BASHPID|DIRSTACK|VERIFY_WAIT_GATE_READ|VERIFY_WAIT_GATE_WRITE|EPOCHREALTIME|EPOCHSECONDS|EUID|FUNCNAME|GROUPS|HISTCMD|LINENO|OLDPWD|OPTIND|PIPESTATUS|PPID|RANDOM|SECONDS|SHELLOPTS|SHLVL|SRANDOM|UID|WAIT_RESUME|WAIT_END|WAIT_HELD_FDS)
                continue ;;
        esac
        [[ "${!variable@a}" != *r* ]] || continue
        variables+=("$variable")
    done
    {
        printf 'verify_wait_owner=%s\n# verify_wait_start=%s\n' "$$" "${VERIFY_WAIT_OWNER_START:-}"
        declare -p exit_diagnostics "${variables[@]}"
        declare -f
    } > "$1"
)

continue_verify_wait() {
    local resume_file=$1 end=$2 status=0 continuation
    rm -f -- "$resume_file" || true
    local elapsed=$(( ${BASH_MONOSECONDS:-$EPOCHSECONDS} - VERIFY_WAIT_STARTED ))
    SECONDS=$(( VERIFY_WAIT_SECONDS + (elapsed > 0 ? elapsed : 0) ))
    if [[ -n "$VERIFY_WAIT_HELPER_INPUT" ]]; then
        exec 70>&"$VERIFY_WAIT_HELPER_INPUT" 71<&"$VERIFY_WAIT_HELPER_OUTPUT"
        eval "exec $VERIFY_WAIT_HELPER_INPUT>&- $VERIFY_WAIT_HELPER_OUTPUT<&-"
    else
        verify_helper --start
    fi
    VERIFY_RESUMED=1
    if [[ "$VERIFY_WAIT_KIND" == token-wait ]]; then
        trap 'token_wait_interrupted INT' INT
        trap 'token_wait_interrupted TERM' TERM
        trap 'token_wait_interrupted HUP' HUP
    else
        trap 'verify_interrupted 2' INT
        trap 'verify_interrupted 15' TERM
        trap 'verify_interrupted 1' HUP
    fi
    if [[ "$end" != stopped\ * && -n "${resume_signal:-}" ]]; then
        end="stopped $resume_signal"
    fi
    if [[ "$end" == stopped\ * && "$VERIFY_WAIT_KIND" == token-* ]]; then
        token_wait_interrupted "${end#stopped }"
    fi
    if [[ "$VERIFY_WAIT_KIND" == mac-runner ]]; then
        case "$end" in
            'stopped INT') forward_mac_runner_signal INT 130 resumed ;;
            'stopped HUP') forward_mac_runner_signal HUP 129 resumed ;;
            'stopped TERM') forward_mac_runner_signal TERM 143 resumed ;;
        esac
    fi
    case "$end" in
        'stopped INT') verify_interrupted 2 ;;
        'stopped HUP') verify_interrupted 1 ;;
        'stopped TERM') verify_interrupted 15 ;;
    esac
    unset WAIT_HELD_FDS
    trap 'verify_exit "$?" "$BASH_COMMAND"' EXIT
    VERIFY_WAIT_RESTORING=1
    run "${VERIFY_WAIT_COMMAND[@]}" || status=$?
    continuation=$VERIFY_STEP_CONTINUATION
    unset VERIFY_STEP_CONTINUATION
    if [[ -n "${VERIFY_STEP_RESTORE:-}" ]]; then
        eval "$VERIFY_STEP_RESTORE"
        VERIFY_STEP_RESTORE=""
    fi
    "$continuation" "$status"
    exit
}

exec_verify_wait() {
    local state_file finish stop wait_pid=$2
    local waiter="$VERIFY_START_DIR/../lib/wait.sh"
    [[ -r "$waiter" ]] || return 1
    local verify_wait_interval
    source "$VERIFY_START_DIR/verify_wait_child.sh"
    if [[ -z "${VERIFY_WAIT_OWNER_START:-}" ]]; then
        VERIFY_WAIT_OWNER_START=$(verify_wait_owner_start "$$") || return $?
    fi
    state_file=$(mktemp "$HOLD_WAIT_DIR/resume-state.XXXXXX") || return $?
    local VERIFY_WAIT_SECONDS=$SECONDS VERIFY_WAIT_STARTED=${BASH_MONOSECONDS:-$EPOCHSECONDS}
    local VERIFY_WAIT_KIND=$1 VERIFY_WAIT_STATUS_PATH=$3 VERIFY_WAIT_SAMPLE_PATH=${4:-} VERIFY_WAIT_PENDING_PATH=${5:-}
    local VERIFY_WAIT_HELPER_INPUT="" VERIFY_WAIT_HELPER_OUTPUT=""
    # Bash closes its coprocess descriptors at exec. Open a new copy of each pipe.
    if [[ "$VERIFY_WAIT_KIND" == placement-request && -n "${VERIFY_HELPER_INPUT:-}" && -n "${VERIFY_HELPER_OUTPUT:-}" ]]; then
        VERIFY_WAIT_HELPER_INPUT=$(first_free_fd 74)
        if ! eval "exec $VERIFY_WAIT_HELPER_INPUT> "'"/dev/fd/$VERIFY_HELPER_INPUT"'; then
            rm -f -- "$state_file"
            return 1
        fi
        VERIFY_WAIT_HELPER_OUTPUT=$(first_free_fd 74)
        if ! eval "exec $VERIFY_WAIT_HELPER_OUTPUT< "'"/dev/fd/$VERIFY_HELPER_OUTPUT"'; then
            eval "exec $VERIFY_WAIT_HELPER_INPUT>&-"
            rm -f -- "$state_file"
            return 1
        fi
    fi
    local child_group="" child_runner=""
    case "$VERIFY_WAIT_KIND" in
        local-step) child_group=$RUN_STEP_PID ;;
        mac-runner) child_runner=$MAC_RUNNER_PID ;;
    esac
    if ! VERIFY_WAIT_RECOVERY_FILE=$(verify_helper "$VERIFY_START_DIR/verify_wait_state.py" save \
            "$BUILDLOG_CALL_ID" "$$" "$VERIFY_WAIT_OWNER_START" "$VERIFY_WAIT_KIND" "$wait_pid" \
            "$child_group" "$child_runner" "${STEP_ASSIGNED_TARGET:-}" "${STEP_ASSIGNED_SETTINGS:-}" \
            "${VERIFY_REPO_ROOT:-$PWD}" "$HOLD_WAIT_DIR" "${PHASE_WAIT_SESSION:-}" "${TREE_WATCH_DIR:-}" \
            "${STEP_RECORD_PATH:-}" "${STEP_STATE_PATH:-}" "${TOKEN_WAITER_FILE:-}" \
            "${VERIFY_SESSION_TEMP_FD:+$VERIFY_SESSION_STEP_TEMP}" \
            "${BOARD_DIR:-}" "${BOARD_SLOT:-}" "${MAC_RESULT_FILE:-}" "$exit_diagnostics"); then
        if [[ -n "$VERIFY_WAIT_HELPER_INPUT" ]]; then
            eval "exec $VERIFY_WAIT_HELPER_INPUT>&- $VERIFY_WAIT_HELPER_OUTPUT<&-"
        fi
        rm -f -- "$state_file"
        return 1
    fi
    if [[ "$VERIFY_WAIT_KIND" == local-step || "$VERIFY_WAIT_KIND" == mac-runner ]]; then
        # The waiter must own the gate for token release and temporary folder leases.
        if [[ "$VERIFY_WAIT_KIND" == mac-runner ||
                ( "${TOKEN_HELD:-0}" == 0 && -z "${VERIFY_SESSION_TEMP_FD:-}" ) ]]; then
            # Verify owns the stop traps and the recovery record during the fast read.
            # Only the supervisor keeps the PID pipe open until it writes the status.
            release_verify_wait_gate
            IFS= read -r -t "$VERIFY_FAST_READ_S" -u "$verify_completion_fd" _ || true
            if [[ -s "$VERIFY_WAIT_STATUS_PATH" ]]; then
                rm -f -- "$state_file"
                return 0
            fi
        fi
    fi
    if [[ "$VERIFY_WAIT_KIND" != placement-request ]]; then stop_verify_helper; fi
    if ! save_verify_wait_state "$state_file"; then
        if [[ -n "$VERIFY_WAIT_HELPER_INPUT" ]]; then
            eval "exec $VERIFY_WAIT_HELPER_INPUT>&- $VERIFY_WAIT_HELPER_OUTPUT<&-"
        fi
        rm -f -- "$state_file"
        verify_helper --start
        return 1
    fi
    printf -v finish '%q ' env "WAIT_RESUME=$state_file" "$BASH" \
        "$VERIFY_START_DIR/${VERIFY_ENTRY_SCRIPT##*/}" "${VERIFY_ENTRY_ARGS[@]}"
    if [[ "$VERIFY_WAIT_KIND" == mac-runner ]]; then
        printf -v stop 'case "$WAIT_END" in "stopped HUP") kill -HUP %q ;; *) kill -TERM %q ;; esac' \
            "$MAC_RUNNER_PID" "$MAC_RUNNER_PID"
    elif [[ "$VERIFY_WAIT_KIND" == local-step ]]; then
        printf -v stop '%q ' "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" "$RUN_STEP_PID"
        stop+=' "${WAIT_END#stopped }"'
        if [[ "${TOKEN_HELD:-0}" == 1 ]]; then
            local give_back
            printf -v give_back '%q ' "$BASH" "$BOARD_HELPER" release "$BOARD_DIR" "$BOARD_SLOT" cargo \
                --pid "${TOKEN_OWNER_PID:-$$}"
            stop+="; $give_back >/dev/null"
            if [[ -n "${TOKEN_WAIT_FILE:-}" ]]; then
                local returned
                printf -v returned '%q' "$TOKEN_WAIT_FILE.given_back"
                stop+=" && : > $returned"
            fi
        fi
    else
        printf -v stop '%q ' "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" \
            "$wait_pid" TERM
    fi
    if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then
        export WAIT_HELD_FDS="$VERIFY_SESSION_TEMP_FD:$VERIFY_SESSION_STEP_TEMP.lock"
    fi
    local -a start_gate=()
    if [[ -n "${VERIFY_WAIT_GATE_WRITE:-}" ]]; then
        # Start the child after the waiter installs its signal traps.
        local gate_start fd=$VERIFY_WAIT_GATE_WRITE
        printf -v gate_start 'if [[ -z "${verify_gate_opened:-}" ]]; then printf "\n" >&%s; exec %s>&-; verify_gate_opened=1; fi' "$fd" "$fd"
        start_gate=(--step "$gate_start")
        stop="exec $fd>&-; verify_gate_opened=1; $stop"
    fi
    if [[ "$VERIFY_WAIT_KIND" == local-step || "$VERIFY_WAIT_KIND" == mac-runner ]]; then
        eval "exec $verify_completion_fd<&-"
    fi
    # Keep Verify's stop traps active until exec. wait.sh installs its traps before parsing arguments.
    # A timed read in wait.sh returns nonzero while the child is still active.
    exec env -u SHELLOPTS "$BASH" "$waiter" --interval "$verify_wait_interval" --pid "$wait_pid" "${start_gate[@]}" \
        --on-stop "{ $stop; } 2>/dev/null || true" --finish "$finish"
}

placement_once() {
    finish_placement_request() {
        local status=$1 wait_result=$2 pending_wait=$3 wait_folder_output=$4
        local reply line route=""
        HOLD_WAITER_PID=""
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
            : > "$TREE_WATCH_DIR/state.tree_changed.workload"
            cancel_tree_run
        fi
        PLACEMENT_CLIENT_ACTIVE=0
        reply=$(< "$HOLD_WAIT_DIR/placement-reply") || return $?
        (( status == 69 )) || PLACEMENT_OUTAGE_SINCE=""
        if [[ -s "$wait_result" ]]; then
            case "$status" in
                0|2|"$LINT_LEFT_QUEUE_STATUS") publish_placement_wait "$pending_wait" ;;
                78)
                    if [[ -n "$wait_folder_output" ]]; then
                        printf -v "$wait_folder_output" '%s' "$pending_wait"
                    fi ;;
            esac
        fi
        while IFS= read -r line; do
            case "$line" in
                first|holder\ *|resource\ *|memory-seconds\ *|provider\ *|retry\ *|disk\ *|done|left) buildlog_memory_event "$line" ;;
                # The reason ends after some seconds, and no episode line reports its end.
                passing) PLACEMENT_WAIT_SHORT=1 ;;
                left\ *)
                    printf '%s\n' "${line#left }"
                    buildlog_memory_event left ;;
                outage$'\t'*)
                    IFS=$'\t' read -r _ PLACEMENT_OUTAGE_SINCE PLACEMENT_OUTAGE_WAIT_S PLACEMENT_OUTAGE_NOTICED <<< "$line" ;;
                refused$'\t'*)
                    local refusal=${line#*$'\t'}
                    if [[ "$refusal" == 'retry deadline has not passed'
                            && ( "${last_decline:-}" == unreachable || "${last_decline:-}" == busy ) ]]; then
                        refusal=$last_decline
                    fi
                    if [[ ( "${MAC_ONLY:-0}" == 1 || "${PINNED_TARGET:-}" == mac )
                            && ( "$refusal" == unreachable || "$refusal" == backoff || "$refusal" == busy
                                || "$refusal" == 'retry deadline has not passed'
                                || "$refusal" == 'the Mac must answer before the run can start' ) ]]; then
                        case "$refusal" in
                            'retry deadline has not passed') refusal=busy ;;
                            'the Mac must answer before the run can start') refusal=unreachable ;;
                        esac
                        BUILDLOG_MAC=declined BUILDLOG_MAC_REASON=$refusal BUILDLOG_MAC_S=0
                        # Give a waiting Mac-only step one probe before the backoff ends.
                        if [[ "$refusal" == backoff && "$MAC_BACKOFF_PROBED" == 0 ]]; then
                            MAC_BACKOFF_PROBED=1
                            verify_helper "$BUILD_TARGETS_SCRIPT" probe-backoff --target mac || BUILDLOG_MAC_REASON=unreachable
                        fi
                        step_state waiting_mac
                        # Only this step asks the Mac again, so no episode line reports a free Mac.
                        PLACEMENT_WAIT_SHORT=1
                        return 78
                    fi
                    if [[ -n "${PINNED_TARGET:-}" ]]; then
                        pinned_target_refuse "$refusal"
                    fi
                    if [[ "${LINT_MAC_FIX:-0}" == 1 ]]; then
                        LAST_TARGET_OUTCOME=declined LAST_TARGET_REASON=$refusal
                        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                            --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the Mac refused the fix pass" >/dev/null 2>&1 || true
                        status=$LINT_LEFT_QUEUE_STATUS
                        continue
                    fi
                    if [[ "${MAC_ONLY:-0}" == 0 && "${STEP_FORCE_MAC:-0}" != 0 ]]; then
                        printf 'verify.sh: this lint step did not go to the Mac (%s).\n' "$refusal" >&2
                        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                            --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the Mac refused the lint step" >/dev/null 2>&1 || true
                        # This is no refusal of the replacement. Empty the option only here: the next step sends it again.
                        local -a VERIFY_REPLACE_ARGS=()
                        status=2
                        continue
                    fi
                    BUILDLOG_MAC=declined BUILDLOG_MAC_REASON=$refusal BUILDLOG_MAC_S=0
                    mac_only_refuse "$BUILDLOG_MAC_REASON" ;;
                *) route=$line ;;
            esac
        done <<< "$reply"
        (( status != 69 )) || return 69
        if (( status != 0 )); then
            placement_failed "$status"
            return "$status"
        fi
        IFS=$'\t' read -r PLACEMENT_PROVIDER STEP_ASSIGNED_TARGET STEP_ASSIGNED_HOST \
            PLACEMENT_EPISODE PLACEMENT_ATTEMPT <<< "$route"
        VERIFY_REPLACE_ARGS=()
        local metadata
        metadata=$(verify_helper "$BUILD_TARGETS_SCRIPT" assigned-info --assignment-file "$PLACEMENT_ASSIGNMENT_FILE") || {
            status=$?
            placement_failed "$status"
            return "$status"
        }
        IFS=$'\t' read -r STEP_ASSIGNED_SETTINGS STEP_ASSIGNED_PLATFORM PLACEMENT_SESSION <<< "$metadata"
        return 0
    }
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
        VERIFY_WAIT_RESTORING=0
        local reply_status=2
        if [[ -r "$VERIFY_WAIT_STATUS_PATH" ]] && read -r reply_status < "$VERIFY_WAIT_STATUS_PATH" &&
            [[ "$reply_status" =~ ^[0-9]+$ ]]; then
            rm -f -- "$VERIFY_WAIT_STATUS_PATH" || true
        else
            reply_status=2
            printf 'verify.sh: the placement client did not record an exit status
' >&2
        fi
        finish_placement_request "$reply_status" "$VERIFY_WAIT_SAMPLE_PATH" "$VERIFY_WAIT_PENDING_PATH" "${2:-}"
        return $?
    fi
    local repository="${DOC_REPO_TOP:-$(git rev-parse --show-toplevel)}"
    local token=none status=0 monitor=0 refresh_source=${1:-0}
    local wait_folder_output=${2:-}
    local queue_leave_hook=${LINT_QUEUE_LEAVE_HOOK:-}
    if [[ -z "${COPIES_STEP_SOURCE:-}" || "${STEP_WRITES_TREE:-0}" == 1 ]]; then queue_leave_hook=""; fi
    local parent_run=${BUILDLOG_RUN:-}
    if [[ -z "$PLACEMENT_EPISODE" ]]; then
        PLACEMENT_STEP_NUMBER=$((PLACEMENT_STEP_NUMBER + 1))
        local step_id="$BUILDLOG_CALL_ID-step-$PLACEMENT_STEP_NUMBER"
        PLACEMENT_EPISODE=$step_id
        PLACEMENT_OWNER_PID=$$
        PLACEMENT_ADOPTED_ASSIGNMENT=0
        if [[ "$refresh_source" == 0 ]]; then
            PLACEMENT_EPISODE="${BUILDLOG_FIRST_STEP_EPISODE:-$PLACEMENT_EPISODE}"
            PLACEMENT_SINCE="${BUILDLOG_FIRST_STEP_SINCE:-${BUILDLOG_MEM_WAIT_SINCE:-${EPOCHREALTIME:-$(date +%s)}}}"
        fi
        local tree="" key head="" snapshot
        if [[ -n "${DOC_SOURCE_KEY:-}" ]]; then
            tree=$DOC_TREE key=$DOC_SOURCE_KEY
        elif [[ -n "${VERIFY_COPY_SOURCE:-}" ]]; then
            snapshot=$(verify_helper "$STEP_COPIES_SCRIPT" snapshot-tree --repo "$VERIFY_COPY_SOURCE") || return $?
            read -r tree key head <<< "$snapshot"
        else
            key=$(verify_helper "$BUILD_TARGETS_SCRIPT" source-key --repo-root "$repository") || return $?
        fi
        if [[ -n "${VERIFY_COVERAGE_SOURCE_KEY:-}" ]]; then
            [[ -n "$key" ]] || coverage_source_unavailable
            [[ "$key" == "$VERIFY_COVERAGE_SOURCE_KEY" ]] || coverage_tree_changed
        fi
        VERIFY_COPY_TREE=$tree PLACEMENT_SOURCE_KEY=$key VERIFY_COPY_HEAD=$head
        # A step can still clean up after a new call reuses the wait directory.
        local placement_path="$HOLD_WAIT_DIR/placement-$step_id"
        PLACEMENT_ASSIGNMENT_FILE="$placement_path.json"
        PLACEMENT_GRANT_FILE="$placement_path.sh"
        if [[ "$refresh_source" == 0 && -n "${LINT_MEMORY_WAIT_FILE:-}" ]]; then
            mv "$LINT_MEMORY_WAIT_FILE" "$PLACEMENT_ASSIGNMENT_FILE.wait" || return $?
            LINT_MEMORY_WAIT_FILE=""
        fi
        export BUILDLOG_PLACEMENT_EPISODE="$PLACEMENT_EPISODE"
    fi
    PLACEMENT_OUTCOME=""
    # route_test released any token before placement; a local grant takes it.
    if [[ "${TOKEN_USED:-0}" == 1 ]]; then token=after-grant; fi
    local placement_args=(place-step --once --wait-events --episode "$PLACEMENT_EPISODE" --since "$PLACEMENT_SINCE"
        --pid "${BUILDLOG_FIRST_STEP_PID:-${PLACEMENT_OWNER_PID:-$$}}" --repo-root "$repository" --package "$PKG"
        --kind "$CMD" --source-key "$PLACEMENT_SOURCE_KEY" --session-id "$PLACEMENT_SESSION"
        --sidecar "${BUILDLOG_PEAK:+$BUILDLOG_PEAK.cgroup}" --token "$token"
        --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" --shell-state "$PLACEMENT_GRANT_FILE")
    placement_args+=(${VERIFY_REPLACE_ARGS[@]+"${VERIFY_REPLACE_ARGS[@]}"})
    if [[ "${BUILDLOG_ITEM_SOURCE:-}" == SUBMITTED ]]; then placement_args+=(--item "$BUILDLOG_ITEM"); fi
    if [[ "${GPU_TEST_MODE:-}" == only && ( "${PLACEMENT_COMMAND[0]:-} ${PLACEMENT_COMMAND[1]:-}" == 'cargo nextest'
            || "${PLACEMENT_COMMAND[0]:-} ${PLACEMENT_COMMAND[1]:-}" == 'env HANA_GPU_TEST_MODE=only' ) ]]; then
        placement_args+=(--gpu-targets)
    fi
    # An adopted copy replays the parent's request with its original owner.
    if [[ -n "$parent_run" && ( -z "${VERIFY_COPY_SOURCE:-}" || "${PLACEMENT_ADOPTED_ASSIGNMENT:-0}" == 0 ) ]]; then
        placement_args+=(--run "$parent_run")
    fi
    # No caller names a machine: the queue applies a producer's pin itself (L2602 part a).
    if [[ "${STEP_FORCE_MAC:-0}" != 0 || "${MAC_ONLY:-0}" == 1 ]]; then
        # The code needs macOS (a lint repair of macOS cfg code), or the queue answered a producer's Mac pin.
        # The step states the macos fact; the queue picks the macOS target (List 2602).
        placement_args+=(--needs macos)
    fi
    if [[ -n "${LOCAL_FACT:-}" ]]; then
        placement_args+=(--needs "$LOCAL_FACT")
    fi
    # The Hana GPU assignment holds capacity for local lint. It does not send the repair to the box.
    if [[ "${STEP_WRITES_TREE:-0}" == 1 && "${HANA_GPU_LOCAL_LINT:-0}" == 0 ]]; then
        placement_args+=(--writes-tree)
    fi
    [[ "${RUN_MEMORY_KILL_RETRY:-0}" == 0 ]] || placement_args+=(--memory-kill-retry)
    if [[ -n "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
        if (( ${VERIFY_STEP_NUMBERED:-1} == 0 )); then record_verify_step_plan || return $?; fi
        LINT_QUEUE_LEAVE_HOOK=$queue_leave_hook BUILDLOG_MAC_IDLE_HOOK="" \
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" "${placement_args[@]}" \
                --token none --request-file "$BUILDLOG_FIRST_STEP_REQUEST" -- "${PLACEMENT_COMMAND[@]}"
        return $?
    fi
    if [[ -n "${BUILDLOG_FIRST_STEP_ASSIGNMENT:-}" ]]; then
        PLACEMENT_ASSIGNMENT_FILE="$BUILDLOG_FIRST_STEP_ASSIGNMENT"
        local older_attempt
        IFS=$'\t' read -r PLACEMENT_PROVIDER STEP_ASSIGNED_TARGET STEP_ASSIGNED_HOST \
            PLACEMENT_EPISODE PLACEMENT_ATTEMPT older_attempt <<< "$BUILDLOG_FIRST_STEP_ROUTE"
        # An older copies.py sends one more field before the episode.
        [[ -z "$older_attempt" ]] || PLACEMENT_EPISODE=$PLACEMENT_ATTEMPT PLACEMENT_ATTEMPT=$older_attempt
        PLACEMENT_OWNER_PID="${parent_run%%:*}"
        PLACEMENT_ADOPTED_ASSIGNMENT=1
        PLACEMENT_SINCE="$BUILDLOG_FIRST_STEP_SINCE"
        export BUILDLOG_PLACEMENT_EPISODE="$PLACEMENT_EPISODE"
        if [[ "$PLACEMENT_PROVIDER" == local ]]; then
            # A held local grant keeps its reservation until this step ends (List 2714).
            if [[ -z "${BUILDLOG_FIRST_STEP_GRANT:-}" ]]; then
                echo 'verify.sh: the handed local grant has no shell grant file' >&2
                return 2
            fi
            PLACEMENT_GRANT_FILE=$BUILDLOG_FIRST_STEP_GRANT
            # The queue finds the build scope through the sidecar of the request that holds the reservation.
            if [[ -n "${BUILDLOG_FIRST_STEP_PEAK:-}" ]]; then BUILDLOG_PEAK=$BUILDLOG_FIRST_STEP_PEAK; fi
        fi
        unset BUILDLOG_FIRST_STEP_ASSIGNMENT BUILDLOG_FIRST_STEP_ROUTE BUILDLOG_FIRST_STEP_SINCE
        unset BUILDLOG_FIRST_STEP_GRANT BUILDLOG_FIRST_STEP_PEAK
        local metadata
        metadata=$(verify_helper "$BUILD_TARGETS_SCRIPT" assigned-info --assignment-file "$PLACEMENT_ASSIGNMENT_FILE") || return $?
        IFS=$'\t' read -r STEP_ASSIGNED_SETTINGS STEP_ASSIGNED_PLATFORM PLACEMENT_SESSION <<< "$metadata"
        if (( ${VERIFY_STEP_NUMBERED:-1} == 0 )); then record_verify_step_plan || return $?; fi
        return 0
    fi
    [[ -z "${PINNED_TARGET:-}" ]] || placement_args+=(--pinned-refusals)
    # In an outage the client exits 69 at once; route_test waits in the shell and calls again.
    placement_args+=(--no-retry)
    [[ -z "${PLACEMENT_OUTAGE_SINCE:-}" ]] \
        || placement_args+=(--outage-since "$PLACEMENT_OUTAGE_SINCE" --outage-noticed "$PLACEMENT_OUTAGE_NOTICED")
    # The service keeps one line for this episode, in the folder that scripts/buildlog/store.py names.
    # Read it before the ask: each change after this point, also one before the wait starts, wakes the wait.
    PLACEMENT_EPISODE_FILE="${BUILDLOG_DIR:-$HOME/.local/state/buildlog}/admission/episodes/$PLACEMENT_EPISODE"
    case "$PLACEMENT_EPISODE" in
        [!A-Za-z0-9]*|*[!A-Za-z0-9._-]*) PLACEMENT_EPISODE_FILE="" ;;
    esac
    PLACEMENT_SEEN_LINE=""
    { IFS= read -r PLACEMENT_SEEN_LINE < "$PLACEMENT_EPISODE_FILE"; } 2>/dev/null || true
    # A leave hook runs at each ask. The first ask of a token step does not report the token, so the next ask must.
    PLACEMENT_WAIT_SHORT=0
    if [[ -n "$queue_leave_hook" || ( "$token" != none && ! -e "$PLACEMENT_ASSIGNMENT_FILE.queued" ) ]]; then
        PLACEMENT_WAIT_SHORT=1
    fi
    PLACEMENT_CALL_NUMBER=$((${PLACEMENT_CALL_NUMBER:-0} + 1))
    local pending_wait="${VERIFY_WAIT_DIR:-$HOLD_WAIT_DIR}/placement-call-${BASHPID:-$$}.pending"
    local wait_result="$pending_wait/sample-$PLACEMENT_CALL_NUMBER"
    local reply_status_file="$pending_wait/status-$PLACEMENT_CALL_NUMBER" reply_status
    [[ -d "$pending_wait" ]] || mkdir -- "$pending_wait" || return $?
    # An empty file means the client did not return a measurement.
    : > "$wait_result" || return $?
    if (( ${VERIFY_STEP_NUMBERED:-1} == 0 )); then record_verify_step_plan || return $?; fi
    # A builtin wait lets the parent handle signals during a service outage.
    local placement_previous_job_pid=${!:-}
    local VERIFY_WAIT_GATE_READ="" VERIFY_WAIT_GATE_WRITE=""
    if [[ "${verify_can_handoff:-0}" == 1 ]]; then
        open_verify_wait_gate "$reply_status_file.start" || return $?
    fi
    PLACEMENT_CLIENT_ACTIVE=1
    [[ $- != *m* ]] || monitor=1
    set -m
    (
        if [[ -n "$VERIFY_WAIT_GATE_READ" ]]; then
            eval "exec $VERIFY_WAIT_GATE_WRITE>&-"
            IFS= read -r -u "$VERIFY_WAIT_GATE_READ" _ || exit 2
            eval "exec $VERIFY_WAIT_GATE_READ<&-"
        fi
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        reply_status=0
        BUILDLOG_PLACEMENT_WAIT_RESULT="$wait_result" \
            LINT_QUEUE_LEAVE_HOOK=$queue_leave_hook BUILDLOG_MAC_IDLE_HOOK="" \
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" "${placement_args[@]}" -- "${PLACEMENT_COMMAND[@]}" || reply_status=$?
        # Publish the status after the helper writes the reply.
        if printf '%d\n' "$reply_status" > "$reply_status_file.new"; then
            mv -f -- "$reply_status_file.new" "$reply_status_file" || true
        fi
        exit "$reply_status"
    ) > "$HOLD_WAIT_DIR/placement-reply" &
    HOLD_WAITER_PID=$!
    if [[ "$monitor" == 0 ]]; then set +m; fi
    if [[ -n "${TREE_WATCH_DIR:-}" ]]; then
        printf 'group %s\n' "$HOLD_WAITER_PID" > "$TREE_WATCH_DIR/state.tree_changed.workload"
        cancel_tree_run
    fi
    if [[ -n "$VERIFY_WAIT_GATE_READ" ]]; then
        eval "exec $VERIFY_WAIT_GATE_READ<&-"
        exec_verify_wait placement-request "$HOLD_WAITER_PID" "$reply_status_file" "$wait_result" "$pending_wait" ||
            release_verify_wait_gate
    fi
    wait "$HOLD_WAITER_PID" || status=$?
    if [[ -r "$reply_status_file" ]] && read -r reply_status < "$reply_status_file" && [[ "$reply_status" =~ ^[0-9]+$ ]]; then
        status=$reply_status
        rm -f -- "$reply_status_file" || true
    fi
    finish_placement_request "$status" "$wait_result" "$pending_wait" "$wait_folder_output"
}

start_routing_wait() {
    if [[ -z "$ROUTING_WAIT_STARTED" ]]; then
        buildlog_now
        ROUTING_WAIT_STARTED=$BUILDLOG_NOW
        [[ "$ROUTING_WAIT_STARTED" == *.* ]] || ROUTING_WAIT_STARTED+=.000000
    fi
}

wait_for_placement() {
    local wait_kind=${1:-resource} wait_target=${2:-hold}
    if (( $# == 0 )); then
        # Only the first empty reply of an episode wakes at the next pass.
        if [[ -z "$PHASE_RESOURCE_WAIT" && "${PLACEMENT_WAIT_MEMORY:-0}" == 0
                && "${PLACEMENT_EVIDENCE_EPISODE:-}" != "$PLACEMENT_EPISODE" ]]; then
            wait_kind=evidence
            PLACEMENT_EVIDENCE_EPISODE=$PLACEMENT_EPISODE
        fi
        if [[ "${PLACEMENT_WAIT_MEMORY:-0}" == 0 ]]; then start_routing_wait; fi
        if [[ "$PHASE_RESOURCE_WAIT" != "natedev:build hold" ]] && build_hold_nothing_held; then
            wait_target=assignment
        fi
        if [[ "${verify_can_handoff:-0}" == 1 ]]; then
            wait_for_verify_placement_release "$wait_kind" "$wait_target"
            return $?
        fi
    fi
    # No program stays open in the wait: one short check at the start and per hold change, and a shell loop between.
    # The loop compares the episode line itself, so a change of the queue that is not for this run starts no program.
    local poll=${BUILD_TARGETS_POLL_S:-15} fraction=000000 began deadline output line stamp="" status check=1
    local check_file=${HOLD_WAIT_DIR:-${TMPDIR:-/tmp}}/placement-check-$$
    local -a watch=() request=("$PY" "$LOCAL_RELEASE_WAIT_SCRIPT" "$BUILDLOG_CALL_ID" "$PLACEMENT_EPISODE"
                            "$wait_kind" "$wait_target")
    [[ "$poll" != *.* ]] || { fraction=${poll#*.}000000; fraction=${fraction:0:6}; }
    placement_wait_clock
    poll=${poll%%.*}
    began=$PLACEMENT_WAIT_NOW
    deadline=$((began + 10#${poll:-0} * 1000000 + 10#$fraction))
    while true; do
        line=""
        if [[ -n "${PLACEMENT_EPISODE_FILE:-}" ]]; then
            { IFS= read -r line < "$PLACEMENT_EPISODE_FILE"; } 2>/dev/null || true
        fi
        [[ "$line" == "${PLACEMENT_SEEN_LINE:-}" ]] || return 0
        # The caller ends the run for a changed tree, and sends a signal that the helper recorded again.
        # A signal that it sent already wakes nobody: this run ignores it.
        if [[ -n "${TREE_WATCH_DIR:-}" && -s "$TREE_WATCH_DIR/state.tree_changed" ]]; then return 0; fi
        if [[ -n "${VERIFY_HELPER_LOCK:-}" && -s "$VERIFY_HELPER_LOCK.signal" ]] \
                && read -r line < "$VERIFY_HELPER_LOCK.signal" && [[ "$line" != "${PLACEMENT_SIGNAL_SENT:-}" ]]; then
            return 0
        fi
        if (( ! check )); then
            if [[ "$(placement_wait_stamp "${watch[@]}")" == "$stamp" ]]; then
                placement_wait_clock
                (( PLACEMENT_WAIT_NOW < deadline )) || return 0
                wait_placement_step $((deadline - PLACEMENT_WAIT_NOW)) || return $?
                continue
            fi
            # Only the first change wakes an evidence wait, so the next pass can supply the evidence.
            [[ "$wait_kind" != evidence ]] || return 0
        fi
        check=0
        # A background check keeps a signal prompt: the trap stops HOLD_WAITER_PID.
        if [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]]; then
            "${request[@]}" > "$check_file" &
        else
            (
                close_verify_exit_stderr
                exec "${request[@]}" > "$check_file"
            ) &
        fi
        HOLD_WAITER_PID=$!
        status=0
        wait "$HOLD_WAITER_PID" || status=$?
        HOLD_WAITER_PID=""
        output=$(< "$check_file")
        rm -f -- "$check_file"
        (( status == 3 )) || return "$status"
        watch=() stamp=""
        while IFS= read -r line; do
            case $line in
                "watch "*) watch+=("${line#watch }") ;;
                "stamp "*) stamp+=${stamp:+$'\n'}$line ;;
                "refresh "*)
                    # Only "waiting <kind>" promises that the service changes the line when the kind changes, or when
                    # the run must ask. The next ask then only renews the estimate. With each other line, only an ask
                    # moves the run.
                    case "${PLACEMENT_WAIT_SHORT:-0} ${PLACEMENT_SEEN_LINE:-}" in
                        "0 waiting "?*) deadline=$((began + 10#${line#refresh } * 1000000)) ;;
                    esac ;;
            esac
        done <<< "$output"
    done
}

# Prints nothing where stat has no -c form (macOS), so the wait runs to its deadline there.
placement_wait_stamp() {
    stat -L -c 'stamp %n %.9Y %i' -- "$@" 2>/dev/null || true
}

# Microseconds; whole seconds where bash 3.2 has no EPOCHREALTIME.
placement_wait_clock() {
    if [[ -n "${EPOCHREALTIME:-}" ]]; then
        local now=${EPOCHREALTIME/,/.}
        PLACEMENT_WAIT_NOW=$((10#${now%.*} * 1000000 + 10#${now#*.}))
    else
        PLACEMENT_WAIT_NOW=$((SECONDS * 1000000))
    fi
}

# Sleeps one second, or the rest of the wait when that is shorter.
wait_placement_step() {
    local seconds=1
    (( $1 >= 1000000 )) || seconds=0.$(printf '%06d' "$1")
    placement_wait_sleep "$seconds"
}

# BUILDLOG_ROUTING_WAIT marks a routing wait for mac_idle.py; a background sleep keeps a signal prompt.
placement_wait_sleep() {
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        BUILDLOG_ROUTING_WAIT=$BUILDLOG_CALL_ID exec sleep "$1"
    ) &
    HOLD_WAITER_PID=$!
    local status=0
    wait "$HOLD_WAITER_PID" || status=$?
    HOLD_WAITER_PID=""
    return "$status"
}

wait_for_claim_recovery() {
    local status=0
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec sleep "${BUILD_TARGETS_POLL_S:-15}"
    ) &
    HOLD_WAITER_PID=$!
    wait "$HOLD_WAITER_PID" || status=$?
    HOLD_WAITER_PID=""
    return "$status"
}

collect_placement_release_status() {
    local release_status=$2
    HOLD_WAITER_PID="" PLACEMENT_CLIENT_ACTIVE=0
    if [[ -r "$1" ]] && read -r release_status < "$1" && [[ "$release_status" =~ ^[0-9]+$ ]]; then
        rm -f -- "$1" || true
        return "$release_status"
    fi
    return "$2"
}

wait_for_verify_placement_release() {
    local status=0 monitor=0 file="$HOLD_WAIT_DIR/placement-release-$PLACEMENT_CALL_NUMBER"
    local placement_previous_job_pid=${!:-} release
    local VERIFY_WAIT_GATE_READ="" VERIFY_WAIT_GATE_WRITE=""
    open_verify_wait_gate "$file.start" || return $?
    release=$(declare -f wait_for_placement placement_wait_stamp placement_wait_clock wait_placement_step placement_wait_sleep)
    release+=$'\n'$(printf 'HOLD_WAIT_DIR=%q PY=%q LOCAL_RELEASE_WAIT_SCRIPT=%q\n' \
        "$HOLD_WAIT_DIR" "$PY" "$LOCAL_RELEASE_WAIT_SCRIPT")
    release+=$'\n'$(printf 'BUILDLOG_CALL_ID=%q PLACEMENT_EPISODE=%q BUILD_TARGETS_POLL_S=%q\n' \
        "$BUILDLOG_CALL_ID" "$PLACEMENT_EPISODE" "${BUILD_TARGETS_POLL_S:-15}")
    release+=$'\n'$(printf 'PLACEMENT_EPISODE_FILE=%q PLACEMENT_SEEN_LINE=%q PLACEMENT_WAIT_SHORT=%q\n' \
        "${PLACEMENT_EPISODE_FILE:-}" "${PLACEMENT_SEEN_LINE:-}" "${PLACEMENT_WAIT_SHORT:-0}")
    release+=$'\n'$(printf 'TREE_WATCH_DIR=%q VERIFY_HELPER_LOCK=%q PLACEMENT_SIGNAL_SENT=%q\n' \
        "${TREE_WATCH_DIR:-}" "${VERIFY_HELPER_LOCK:-}" "${PLACEMENT_SIGNAL_SENT:-}")
    release+=$'\n''VERIFY_EXIT_STDERR_FD=""'
    release+=$'\n''IFS= read -r -u "$3" _ || exit 2'
    release+=$'\n''eval "exec $3<&-"'
    release+=$'\n''wait_for_placement "$1" "$2"'
    PLACEMENT_CLIENT_ACTIVE=1
    [[ $- != *m* ]] || monitor=1
    set -m
    (
        eval "exec $VERIFY_WAIT_GATE_WRITE>&-"
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec "$BASH" "$VERIFY_START_DIR/verify_wait_child.sh" "$file" 0 3 4 \
            "$BASH" -c "$release" placement-release "$@" "$VERIFY_WAIT_GATE_READ" 3>&1 4>&2 >/dev/null
    ) <&0 &
    HOLD_WAITER_PID=$!
    eval "exec $VERIFY_WAIT_GATE_READ<&-"
    if [[ "$monitor" == 0 ]]; then set +m; fi
    exec_verify_wait placement-release "$HOLD_WAITER_PID" "$file" || release_verify_wait_gate
    wait "$HOLD_WAITER_PID" || status=$?
    verify_helper --start
    collect_placement_release_status "$file" "$status"
}

take_local_placement() {
    if [[ "$STEP_ASSIGNED_TARGET" == natedev && "${VERIFY_WAIT_RESTORING:-0}" != 1 ]]; then
        local form_status=0
        verify_helper "$BUILD_FOLDERS_SCRIPT" require-per-unit "$STEP_ASSIGNED_TARGET" || form_status=$?
        if (( form_status != 0 )); then
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the build folder form was refused" >/dev/null || true
            return "$form_status"
        fi
    fi
    # The grant keeps its reservation while the call takes its unit's cargo token.
    local token_status=0
    TOKEN_WAIT_HOLD_CHECK=build_hold_check_local
    acquire_token local || token_status=$?
    TOKEN_WAIT_HOLD_CHECK=""
    if (( token_status == 10 )); then
        # A natedev hold started before the token came: give back the grant and place again.
        record_token_wait
        export BUILDLOG_SELECTED_LOCAL_GRANT="$PLACEMENT_GRANT_FILE"
        export BUILDLOG_PLACEMENT_FILE="$PLACEMENT_ASSIGNMENT_FILE"
        BUILDLOG_MEM_PRELAUNCH_REASON="local hold changed before execution"
        if [[ "${LINT_REPAIR_PENDING_GRANT:-0}" == 1 ]]; then
            buildlog_release_memory 10 abandon
        else
            source "$PLACEMENT_GRANT_FILE" || return $?
            buildlog_release_memory 10
        fi
        apply_placement_outcome
        if [[ "$PLACEMENT_OUTCOME" == unresolved ]]; then
            build_check_record_failure "$PLACEMENT_CLEANUP_ERROR"
            return 2
        fi
        echo 'verify.sh: natedev hold started during the cargo token wait; choosing its target again.' >&2
        return 10
    fi
    if (( token_status != 0 )); then
        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
            --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the cargo token wait ended" >/dev/null || true
        return "$token_status"
    fi
    record_token_wait
    if [[ "$CMD" == test ]]; then echo 'verify.sh: running on natedev'; fi
    export BUILDLOG_SELECTED_LOCAL_GRANT="$PLACEMENT_GRANT_FILE"
    export BUILDLOG_PLACEMENT_FILE="$PLACEMENT_ASSIGNMENT_FILE"
}

route_test() {
    local last_decline="" wait_reason="" wait_holder="" name eligibility reason settings platform refresh_source=0
    if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
        eval "$VERIFY_WAIT_ROUTE"
        if [[ "$VERIFY_WAIT_KIND" == placement-release ]]; then
            VERIFY_WAIT_RESTORING=0
            collect_placement_release_status "$VERIFY_WAIT_STATUS_PATH" 2 || return $?
        fi
    else
        while IFS=$'\t' read -r name eligibility reason settings platform; do
            if [[ "$eligibility" == excluded && "$settings" != - && "$platform" == macos && "${VERIFY_NATEDEV_FOLLOWUP:-0}" == 0 ]]; then
                BUILDLOG_MAC=declined
                if [[ "$LOCAL_ONLY" == 0 && "$MAC_ONLY" == 0 ]]; then
                    BUILDLOG_MAC_REASON=$reason
                    export BUILDLOG_LOCAL_REASON="$reason"
                fi
            fi
        done <<< "$STEP_TARGET_TABLE"
        # A placement wait holds no cargo token, also after an earlier step; a local grant takes it again.
        release_token || return $?
    fi
    while :; do
        if [[ -n "${TREE_WATCH_DIR:-}" ]]; then cancel_tree_run; fi
        local placement_status=0 admission=0 placement_wait_folder="" group_signal=""
        local resuming_token=0 resuming_mac=0
        if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
            case "$VERIFY_WAIT_KIND" in
                token-*) resuming_token=1; admission=$VERIFY_WAIT_ADMISSION ;;
                mac-runner) resuming_mac=1; admission=$VERIFY_WAIT_ADMISSION ;;
            esac
        fi
        if (( ! resuming_token && ! resuming_mac )); then
            if [[ "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
                admission=$VERIFY_WAIT_ADMISSION
            else
                # The helper writes each group signal it gets to this marker. Bash 5.3 can drop a trapped
                # signal (6 of 55 group TERMs in a placement wait), so each pass sends the signal again.
                if [[ -n "${VERIFY_HELPER_LOCK:-}" && -s "$VERIFY_HELPER_LOCK.signal" ]] \
                        && read -r group_signal < "$VERIFY_HELPER_LOCK.signal"; then
                    PLACEMENT_SIGNAL_SENT=$group_signal
                    kill -n "$group_signal" "${BASHPID:-$$}"
                fi
                check_routing_hold || admission=$?
                (( admission == 0 || admission == 10 )) || return "$admission"
            fi
            if [[ "${verify_can_handoff:-0}" == 1 ]]; then
                VERIFY_WAIT_ROUTE=$(declare -p last_decline wait_reason wait_holder refresh_source)
                VERIFY_WAIT_ADMISSION=$admission
            fi
            placement_once "$refresh_source" placement_wait_folder || placement_status=$?
            refresh_source=0
            if (( placement_status == 69 )); then
                if [[ "$BASH_SUBSHELL" == 0 ]]; then stop_verify_helper; fi
                placement_wait_sleep "${PLACEMENT_OUTAGE_WAIT_S:-1}" || placement_status=$?
                if [[ "$BASH_SUBSHELL" == 0 ]]; then verify_helper --start; fi
                (( placement_status == 69 )) || return "$placement_status"
                continue
            fi
            if (( placement_status == 78 )); then
                if [[ "${LINT_MEND_WAIT:-0}" == 1 && "$STEP_WRITES_TREE" == 1 \
                        && "$PLACEMENT_WAIT_MEMORY" == 1 && -n "$MAC_LEAVE_SETTINGS" ]] \
                        && STEP_WRITES_TREE=0 step_can_retry; then
                    verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                        --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "judge lint before local repair" >/dev/null || return $?
                    if [[ -n "$placement_wait_folder" ]]; then
                        publish_placement_wait "$placement_wait_folder"
                    fi
                    LINT_MEMORY_WAIT_FILE="$PLACEMENT_ASSIGNMENT_FILE.wait"
                    LINT_MEMORY_JUDGMENT=1
                    BUILDLOG_PLACEMENT_PREPARED=0
                    HOLD_LINT=1
                    : > "$HOLD_WAIT_DIR/lint-held"
                    return "$LINT_LEFT_QUEUE_STATUS"
                fi
                if [[ -n "$PINNED_TARGET" && "$PINNED_TARGET" != natedev ]]; then
                    step_state waiting_ssh "$PINNED_TARGET"
                fi
                if [[ "${PLACEMENT_WAIT_MEMORY:-0}" == 0 ]]; then start_routing_wait; fi
                # The first pass of an episode starts nothing on natedev, so a free remote target
                # can take the step. The next pass can grant natedev at once.
                if [[ "${TOKEN_USED:-0}" == 1 && "${PLACEMENT_TOKEN_CHECK_EPISODE:-}" != "$PLACEMENT_EPISODE" ]]; then
                    PLACEMENT_TOKEN_CHECK_EPISODE=$PLACEMENT_EPISODE
                    continue
                fi
                # Host evidence can be pending after the local hold check finds a hold.
                if (( admission == 10 )); then announce_routing_hold_wait; fi
                if [[ "${verify_can_handoff:-0}" == 1 ]]; then
                    VERIFY_WAIT_ROUTE=$(declare -p last_decline wait_reason wait_holder refresh_source)
                fi
                if [[ "$BASH_SUBSHELL" == 0 && "${verify_can_handoff:-0}" != 1 && -n "${VERIFY_HELPER_PID:-}" ]]; then
                    stop_verify_helper
                fi
                local release_status=0
                wait_for_placement || release_status=$?
                if [[ "$BASH_SUBSHELL" == 0 ]]; then verify_helper --start; fi
                (( release_status == 0 )) || return "$release_status"
                continue
            fi
            (( placement_status == 0 )) || return "$placement_status"
            if [[ "$STEP_ASSIGNED_TARGET" != hana-gpu && "$STEP_ASSIGNED_TARGET" != cargo-aws && "${PLACEMENT_COMMAND[0]:-}" == cargo
                    && "${PLACEMENT_COMMAND[1]:-}" == nextest ]]; then
                require_nextest
            fi
            collect_routing_wait
            if [[ "$MAC_ONLY" == 1 ]] && cache_lookup; then exit "$LOOKUP_STATUS"; fi
        fi
        if [[ "$PLACEMENT_PROVIDER" == local ]]; then
            if (( ! resuming_token )); then
                if [[ -n "${HOLD_WAIT_DIR:-}" && -s "$HOLD_WAIT_DIR/ssh-reservation.identity" ]]; then
                    release_wait_claim || return $?
                fi
                if [[ "$PINNED_TARGET" == hana-gpu ]]; then
                    verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                        --pid "$PLACEMENT_OWNER_PID" --reason "the Hana GPU run requires an AWS claim" || return $?
                    pinned_target_refuse 'the Hana GPU run requires an AWS claim'
                fi
                if [[ "${LINT_MAC_FIX:-0}" == 1 ]]; then
                    verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                        --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the Mac fix pass runs only on the Mac" >/dev/null || return $?
                    return "$LINT_LEFT_QUEUE_STATUS"
                fi
                if [[ "${LINT_MEMORY_JUDGMENT:-0}" == 1 ]]; then
                    LINT_REPAIR_PENDING_GRANT=1
                    return "$LINT_LEFT_QUEUE_STATUS"
                fi
            fi
            local verify_resume_token=${verify_can_handoff:-0}
            if [[ "$verify_resume_token" == 1 ]]; then
                VERIFY_WAIT_ROUTE=$(declare -p last_decline wait_reason wait_holder refresh_source)
                VERIFY_WAIT_ADMISSION=$admission
            fi
            local token_status=0
            take_local_placement || token_status=$?
            if (( token_status == 10 )); then continue; fi
            if (( token_status == 0 )) && [[ "$CMD" == doc && -n "${VERIFY_COPY_SOURCE:-}" ]] \
                    && [[ "$(doc_tree)" != "$DOC_TREE" ]]; then
                verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                    --pid "$PLACEMENT_OWNER_PID" --reason "the staged tree changed before doc" >/dev/null || return $?
                echo 'verify.sh: the staged tree changed before doc ran; no doc pass record was written.' >&2
                return "$TREE_CHANGED_STATUS"
            fi
            return "$token_status"
        fi
        local runner_status=0 TOKEN_RENEWER_PID=${TOKEN_RENEWER_PID:-}
        if (( ! resuming_mac && ! resuming_token )); then
            if [[ "${TOKEN_USED:-0}" == 1 ]]; then
                verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" report-prerequisite --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" \
                    --token after-grant >/dev/null || return $?
            fi
            local STEP_REMOTE_REPO_ROOT=${DOC_REPO_TOP:-$(git rev-parse --show-toplevel)}
            # Direct doc keeps its own repository as the runner's repo root.
            if [[ -n "${VERIFY_COPY_SOURCE:-}" && ( "$STEP_ASSIGNED_TARGET" == hana-gpu || "$STEP_ASSIGNED_TARGET" == cargo-aws || -f "$MAC_RUNNER" ) ]]; then
                if [[ "$PLACEMENT_PROVIDER" == ssh && "$STEP_ASSIGNED_PLATFORM" == linux &&
                        ( "$CMD" != doc || "$VERIFY_COPY_SOURCE" == "${COPIES_STEP_SOURCE:-}" ) ]]; then
                    doc_checkout "$VERIFY_COPY_SOURCE" "$VERIFY_COPY_TREE" "${COPIES_STEP_REPOSITORY:-$VERIFY_COPY_SOURCE}" \
                        ${COPIES_STEP_GIT_DIR:+"$COPIES_STEP_GIT_DIR"} || return $?
                    STEP_REMOTE_REPO_ROOT=$MAC_SOURCE_ROOT
                elif [[ "$CMD" != doc && "$VERIFY_COPY_TREE" != "$VERIFY_COPY_HEAD" ]]; then
                    doc_checkout "$VERIFY_COPY_SOURCE" "$VERIFY_COPY_TREE" || return $?
                    STEP_REMOTE_REPO_ROOT=$MAC_SOURCE_ROOT
                fi
            fi
            if [[ "$STEP_ASSIGNED_TARGET" != hana-gpu && "$STEP_ASSIGNED_TARGET" != cargo-aws ]]; then
                local claim_status=0
                local -a reservation_words=(--assignment-file "$PLACEMENT_ASSIGNMENT_FILE"
                    --repo-root "$STEP_REMOTE_REPO_ROOT" --package "$PKG"
                    --kind "$(remote_step_kind)" --pid $$ --reservation-file "$HOLD_WAIT_DIR/ssh-reservation"
                    --claim-identity-file "$HOLD_WAIT_DIR/ssh-reservation.identity")
                verify_helper "$BUILD_TARGETS_SCRIPT" reserve "${reservation_words[@]}" || claim_status=$?
                if (( claim_status != 0 && claim_status != 13 )); then
                    local recovered=78
                    while (( recovered == 78 )); do
                        recovered=0
                        verify_helper "$BUILD_TARGETS_SCRIPT" recover-reservation "${reservation_words[@]}" || recovered=$?
                        if (( recovered == 78 )); then wait_for_claim_recovery || return $?; fi
                    done
                    if (( recovered == 0 || recovered == 13 )); then
                        claim_status=$recovered
                    elif (( recovered != 1 )); then
                        step_close_checkout || true
                        return "$recovered"
                    fi
                fi
                if (( claim_status != 0 && claim_status != 13 )); then
                    step_close_checkout || return $?
                    local claim_reason=state
                    if (( claim_status == 11 )); then claim_reason=busy; fi
                    if (( claim_status == 10 )); then claim_reason=blocked; fi
                    verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" claim-failed --assignment-file "$PLACEMENT_ASSIGNMENT_FILE" \
                        --reason "$claim_reason" || return $?
                    if [[ -n "$PINNED_TARGET" && "$claim_reason" != busy ]]; then
                        if (( claim_status == 1 )) && [[ "$STEP_ASSIGNED_PLATFORM" == linux ]]; then
                            pinned_target_refuse 'admission changed'
                        fi
                        pinned_target_refuse "$claim_reason"
                    fi
                    continue
                fi
            fi
        fi
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 && "$resuming_mac" == 0 ]]; then
            local verify_resume_token=${verify_can_handoff:-0}
            if [[ "$verify_resume_token" == 1 ]]; then
                VERIFY_WAIT_ROUTE=$(declare -p last_decline wait_reason wait_holder refresh_source)
                VERIFY_WAIT_ADMISSION=$admission
            fi
            acquire_token local || return $?
            record_token_wait
            start_token_renewer || pinned_target_refuse 'the cargo token expired before local lint'
        fi
        if [[ "${verify_can_handoff:-0}" == 1 ]]; then
            VERIFY_WAIT_ROUTE=$(declare -p last_decline wait_reason wait_holder refresh_source)
            VERIFY_WAIT_ADMISSION=$admission
        fi
        try_reserved_target "$last_decline" || runner_status=$?
        if [[ "${HANA_GPU_LOCAL_LINT:-0}" == 1 ]]; then stop_token_renewer; fi
        if [[ -n "${HOLD_WAIT_DIR:-}" && -s "$HOLD_WAIT_DIR/ssh-reservation.identity" ]]; then
            release_wait_claim || return $?
        fi
        (( runner_status == 0 )) || return "$runner_status"
        [[ "$MAC_PASSED" != 1 ]] || return 0
        if [[ "${LAST_TARGET_REASON:-}" == mac_restarted ]]; then
            last_decline=mac_restarted
            continue
        fi
        if [[ "${LINT_MAC_FIX:-0}" == 1 && "${LAST_TARGET_REASON:-}" != busy && "${LAST_TARGET_REASON:-}" != blocked
                && "${LAST_TARGET_REASON:-}" != held && "${LAST_TARGET_REASON:-}" != unreachable ]]; then
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "the Mac fix pass did not run" >/dev/null 2>&1 || true
            return "$LINT_LEFT_QUEUE_STATUS"
        fi
        last_decline=${LAST_TARGET_REASON:-}
        if [[ "$last_decline" == held ]]; then
            printf 'verify.sh: a hold on %s stopped the %s step; it runs again after the release.\n' \
                "$STEP_ASSIGNED_TARGET" "$CMD" >&2
        fi
        if (( admission == 10 )) && [[ "$STEP_ASSIGNED_PLATFORM" == macos \
                && ( "$last_decline" == busy || "$last_decline" == blocked ) \
                && "$wait_reason" != "$last_decline" ]]; then
            printf "verify.sh: waiting for the Mac (%s) or natedev's release.\n" "$last_decline" >&2
            wait_reason=$last_decline
        fi
        # The queue can assign a target while another run takes its claim. A pinned run waits for its turn.
        # A producer's Mac pin is a Mac-only run (apply_machine_pin), so no pinned target is the Mac.
        # A held target stopped the step; the step waits for the release like a busy target.
        if [[ -n "$PINNED_TARGET" && "${LAST_TARGET_REASON:-}" != source_changed && "${LAST_TARGET_REASON:-}" != busy
                && "${LAST_TARGET_REASON:-}" != held ]]; then
            pinned_target_refuse "${LAST_TARGET_REASON:-runner}"
        fi
        if [[ "$MAC_ONLY" == 1 && "${LAST_TARGET_REASON:-}" != busy && "${LAST_TARGET_REASON:-}" != held
                && "${LAST_TARGET_REASON:-}" != unreachable ]]; then
            mac_only_refuse "${LAST_TARGET_REASON:-runner}"
        fi
        if [[ "$STEP_ASSIGNED_PLATFORM" == macos && "$last_decline" == busy \
                && -n "$BUILDLOG_MAC_HOLDER" && "$BUILDLOG_MAC_HOLDER" != "$wait_holder" ]]; then
            echo 'verify.sh: the Mac is busy.' >&2
            printf 'verify.sh: Mac holder: %s.\n' "$BUILDLOG_MAC_HOLDER" >&2
            wait_holder=$BUILDLOG_MAC_HOLDER
        fi
        if [[ "${LAST_TARGET_REASON:-}" == source_changed ]]; then
            verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" \
                --pid "${PLACEMENT_OWNER_PID:-$$}" --reason "source changed before dispatch" >/dev/null || return $?
            # A doc step refreshes and continues like every other step (L3159).
            # try_reserved_target stops it with 77 when its staged tree changed.
            PLACEMENT_EPISODE="" BUILDLOG_PLACEMENT_EPISODE=""
            refresh_source=1
        fi
    done
}

# Starts copy_watch.py beside the natedev step run() is about to start: while
# the step compiles, it may run a copy of the same test on the Mac, and the
# first result wins (see docs/as-built/mac-test-offload.md). Its folder sits in
# the run's hold folder, so the EXIT trap removes both. Both lease records name
# the run's pid, so the next run takes back a folder that a kill left.
start_copy_watch() {
    # BASHPID identifies this shell inside a subshell. Bash 3.2 needs the child shell's PPID.
    local parent_pid="${BASHPID:-$(exec sh -c 'printf "%s\n" "$PPID"')}"
    local copy_parent=()
    [[ -z "${HOLD_WAIT_DIR:-}" ]] || copy_parent=(--parent "$HOLD_WAIT_DIR")
    COPY_WATCH_DIR="$(verify_helper "$BUILD_FOLDERS_SCRIPT" tool --tool verify-copy --owner-pid "$$" "${copy_parent[@]}")"
    VERIFY_STEP_INFO_FILE="$COPY_WATCH_DIR/step"
    local watch_args=(--info "$VERIFY_STEP_INFO_FILE" --result "$COPY_WATCH_DIR/result"
        --runner "$MAC_RUNNER" --settings "$MAC_LEAVE_SETTINGS"
        --repo-root "$(git rev-parse --show-toplevel)" --package "$PKG"
        --call-id "$BUILDLOG_CALL_ID" --call-started "$VERIFY_CALL_STARTED"
        --parent-pid "$parent_pid" --parent-episode "${BUILDLOG_PLACEMENT_EPISODE:-$BUILDLOG_CALL_ID}"
        --session "${PLACEMENT_SESSION:-}")
    if [[ "$FILTER_RUN" -eq 1 ]]; then
        watch_args+=(--filter-run)
    fi
    (
        if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then eval "exec $VERIFY_SESSION_TEMP_FD<&-"; fi
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec_verify_live_python "$MAC_COPY_WATCH" "${watch_args[@]}" -- "${NEXTEST_ARGS[@]}"
    ) &
    COPY_WATCH_PID=$!
}

# Stops the watcher, which stops a copy still running, and reads its result
# into COPY_* and the call's BUILDLOG_MAC_COPY* words. Safe to call twice.
stop_copy_watch() {
    local line copy_s="" copy_count="" natedev_s=""
    COPY_WORD="" COPY_MAC="" COPY_REASON="" COPY_SECONDS="" COPY_RUNNER_STATUS="" COPY_STOPPED=""
    [[ -n "$COPY_WATCH_PID" ]] || return 0
    collect_child "$COPY_WATCH_PID" TERM
    COPY_WATCH_PID=""
    if [[ -f "$COPY_WATCH_DIR/result" ]]; then
        while IFS= read -r line; do
            case "$line" in
                copy=*) COPY_WORD="${line#copy=}" ;;
                copy_s=*) copy_s="${line#copy_s=}" ;;
                copy_count=*) copy_count="${line#copy_count=}" ;;
                natedev_s_at_end=*) natedev_s="${line#natedev_s_at_end=}" ;;
                mac=*) COPY_MAC="${line#mac=}" ;;
                reason=*) COPY_REASON="${line#reason=}" ;;
                seconds=*) COPY_SECONDS="${line#seconds=}" ;;
                runner_status=*) COPY_RUNNER_STATUS="${line#runner_status=}" ;;
                stopped_natedev=*) COPY_STOPPED="${line#stopped_natedev=}" ;;
            esac
        done < "$COPY_WATCH_DIR/result"
    fi
    remove_tool_folder "copy-watch folder removal" "$COPY_WATCH_DIR"
    COPY_WATCH_DIR="" VERIFY_STEP_INFO_FILE=""
    if [[ -n "$COPY_WORD" && "$copy_count" =~ ^[0-9]+$ && "$copy_s" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        BUILDLOG_MAC_COPY="$COPY_WORD"
        BUILDLOG_MAC_COPY_COUNT=$(( ${BUILDLOG_MAC_COPY_COUNT:-0} + copy_count ))
        BUILDLOG_MAC_COPY_S="$(LC_ALL=C awk -v total="${BUILDLOG_MAC_COPY_S:-0}" -v more="$copy_s" \
            'BEGIN { printf "%.3f", total + more }')"
        if [[ -n "$natedev_s" ]]; then
            BUILDLOG_MAC_COPY_NATEDEV_S="$natedev_s"
        fi
    else
        COPY_WORD=""
    fi
}

# The Mac copy finished first and stopped the natedev step: end the call as
# try_mac_test ends it for a Mac result. The run log holds both machines'
# output; a pass keeps it as the Mac's pass record.
finish_copy_win() {
    local log="$RUN_LOG"
    BUILDLOG_MAC="$COPY_MAC"
    BUILDLOG_MAC_REASON="$COPY_REASON"
    BUILDLOG_MAC_S="$COPY_SECONDS"
    BUILDLOG_MAC_HOLDER=""
    export BUILDLOG_TARGET=mac
    RUN_LOG=""
    if [[ "$COPY_MAC" == failed ]]; then
        [[ -z "$log" ]] || rm -f "$log"
        note_event failed "${SECONDS}" 0 "" 0 "$COPY_RUNNER_STATUS"
        exit "$COPY_RUNNER_STATUS"
    fi
    if [[ -z "$log" ]]; then
        log="$(mktemp "$HOLD_WAIT_DIR/mac-pass.XXXXXX")"
    fi
    finish_mac_pass "$log" "$COPY_SECONDS"
}

# Run the assigned test and retain the speculative first-result rule.
run_local_test() {
    local status=0
    export BUILDLOG_TARGET=natedev
    if [[ "$PINNED_TARGET" == hana-gpu ]]; then
        local -a profile=()
        if [[ -n "${NEXTEST_PROFILE:-}" ]]; then profile=(--profile "$NEXTEST_PROFILE"); fi
        run cargo nextest run "${profile[@]}" "${NEXTEST_ARGS[@]}" || status=$?
    else
        run_nextest "${NEXTEST_ARGS[@]}" || status=$?
    fi
    finish_local_test "$status"
}

finish_local_test() {
    local status=$1
    if [[ -n "${COPY_WATCH_PID:-}" ]]; then
        stop_copy_watch
        if [[ "$COPY_WORD" == won && "$COPY_STOPPED" == 1 && "$status" != 0 \
              && ( "$COPY_MAC" == failed || "$COPY_MAC" == passed ) ]]; then
            finish_copy_win
        fi
    fi
    return "$status"
}

# Succeeds, after printing the record, when this call already passed on this
# tree, or (lint) already failed on it; LOOKUP_STATUS is the status to exit
# with. Sets LOOKUP_KEY either way, --no-cache included.
cache_lookup() {
    [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]] || return 1
    # A shared lint record cannot show that both platforms passed.
    [[ "$CMD" != lint || ( ! -s "${NATEDEV_FOLLOWUP_FILE:-}" && "${LINT_USED_DUAL_JUDGMENT:-0}" == 0 ) ]] || return 1
    # The lint key identifies the local cargo-mend binary.
    if [[ "$CMD" == lint && ( "$MAC_ONLY" == 1 || "${PINNED_TARGET:-natedev}" != natedev ) ]]; then
        return 1
    fi
    local record records kind record_text first_line host status_line saved_s line outcome="" word recheck_mend=0
    [[ -n "${CACHE_DIR}" ]] || return 1
    LOOKUP_KEY="$(tree_key)"
    [[ -n "${LOOKUP_KEY}" && "${NO_CACHE}" -eq 0 ]] || return 1
    record="${CACHE_DIR}/${LOOKUP_KEY}${LINT_RECORD_SCOPE:-}"
    records=("${record}.pass" "${record}.fail")
    if [[ -n "${LINT_RECORD_SCOPE:-}" ]]; then
        # Only rustfmt has a scope. A failure of mend, Taplo or Clippy answers each plain lint.
        records+=("${CACHE_DIR}/${LOOKUP_KEY}.--all.pass" "${CACHE_DIR}/${LOOKUP_KEY}.fail")
    fi
    if [[ "$CMD" == lint && "${1:-}" == --after-wait ]]; then recheck_mend=1; fi
    for record in "${records[@]}"; do
        [[ -f "$record" ]] || continue
        kind="${record##*.}"
        if (( recheck_mend )); then
            verify_helper "$TREE_WATCH_SCRIPT" --recheck-mend </dev/null 2>/dev/null || return 1
            recheck_mend=0
        fi
        record_text="$(cat -- "$record" 2>/dev/null)" || return 1
        [[ -n "$record_text" ]] || return 1
        host="" status_line="" saved_s=""
        while IFS= read -r line; do
            case "$line" in
                host=*) host="${line#host=}" ;;
                status=*) status_line="$line" ;;
                saved_s=*) saved_s="${line#saved_s=}" ;;
            esac
        done <<< "$record_text"
        if [[ "$kind" == pass ]]; then
            # Pass records must match the requested host. A natedev record has no host line.
            if [[ ( ( "$LOCAL_ONLY" == 1 || -n "${LOCAL_FACT:-}" ) && -n "$host" ) || ( "$MAC_ONLY" == 1 && "$host" != mac ) ]]; then
                continue
            fi
            outcome=reused word=PASS
        else
            outcome=replayed word=FAIL
        fi
        break
    done
    [[ -n "${outcome}" ]] || return 1
    # Old pass records have no status line.
    if [[ -z "$status_line" && "$kind" == pass ]]; then status_line=status=0; fi
    [[ -n "${status_line#status=}" ]] || return 1
    # The plain lint key and a workspace pass do not show that the package exists.
    if [[ "$CMD" == lint && -n "$VERIFY_PACKAGE" ]]; then
        require_member "$VERIFY_PACKAGE"
    fi
    LOOKUP_STATUS="${status_line#status=}"
    first_line="${record_text%%$'\n'*}"
    note_event "${outcome}" "${SECONDS}" 0 0 "$saved_s" "${LOOKUP_STATUS}" || true
    if [[ "${FILTER_RUN}" -eq 1 ]]; then
        echo "verify.sh: ${word} (recorded), skipped — ${first_line}; the tree and every input are unchanged since, so nothing was built or run (--no-cache runs it anyway)."
        return 0
    fi
    echo "verify.sh: ${word} (recorded) — ${first_line}"
    if [[ "$first_line" != *"\`verify.sh $CMD${VERIFY_PACKAGE:+ $VERIFY_PACKAGE}${COMMAND_ARGS[*]:+ ${COMMAND_ARGS[*]}}\`"* ]]; then
        echo "verify.sh: lint covers the workspace and every changed member, so that result answers this package too."
    fi
    if [[ "${outcome}" == reused ]]; then
        echo "verify.sh: the tree and every input are unchanged since, so nothing was rebuilt or re-run."
        echo "verify.sh: that run's output is ${record%.*}.log; its last lines:"
        tail -n 5 "${record%.*}.log" 2>/dev/null || true
        echo "verify.sh: add --no-cache to run it anyway (a flake hunt)."
        return 0
    fi
    echo "verify.sh: the tree and every input are unchanged since, so lint would fail the same way; nothing was re-run. Its output:"
    cat "${record%.*}.log" 2>/dev/null || true
    echo "verify.sh: FAIL (recorded), status ${LOOKUP_STATUS}: fix the error above, wherever it is in the workspace, then lint again. --no-cache runs it anyway."
}

# Cargo prints "in 0.23s" or "in 1m 23s"; the rest of a run is what a repeat on
# the same tree would pay again.
build_seconds() {
    { grep -aoE 'Finished .* in ([0-9]+m )?[0-9.]+s' "${RUN_LOG}" || true; } \
        | awk '{ t = $NF; sub(/s$/, "", t); m = 0
                 if ($(NF - 1) ~ /^[0-9]+m$/) { m = $(NF - 1); sub(/m$/, "", m) }
                 total += m * 60 + t }
               END { printf "%d", total }'
}

# Records a pass, or a lint failure, under the tree its verdict was judged on
# (VERDICT_KEY; lint's rewrites are part of it), before the token is released
# so a peer queued on the same call finds it. A record replaces each record of
# the other kind on the same tree, also for another lint package. The third word
# names the remote target of a test pass, or of the clippy judgment of a lint
# pass (`host=<target>`). A natedev-pinned call reuses no remote pass. A Mac
# test call reuses only a Mac pass; a Mac lint call reuses no record. Fails when
# there is nothing to record, or when the tree has changed since that verdict.
# The time in the user's zone setting, with its label; UTC (labeled) when the setting cannot be read.
user_clock() {
    TZ="$("$PY" -S "$(dirname "${VERIFY_ENTRY_SCRIPT:-${BASH_SOURCE[0]}}")/../lib/user_zone.py" 2>/dev/null)" date '+%Y-%m-%d %H:%M:%S %Z'
}

cache_record() {
    local kind=$1 repeat=$2 host=${3:-} key record stale verb=passed other=fail key_options=()
    (( ${CLAIM_GIVE_BACK_FAILED:-0} == 0 )) || return 1
    [[ "$CMD" != lint || ( ! -s "${NATEDEV_FOLLOWUP_FILE:-}" && "${LINT_USED_DUAL_JUDGMENT:-0}" == 0 ) ]] || return 1
    # A lost token gives no verdict about the tree.
    (( EXIT_STATUS != 125 )) || return 1
    if [[ -n "${VERIFY_COPY_EXECUTED_TREE:-}" ]]; then
        local snapshot
        snapshot=$(verify_helper "$STEP_COPIES_SCRIPT" snapshot-tree --repo "$COPIES_STEP_SOURCE") || return 1
        [[ "${snapshot%% *}" == "$VERIFY_COPY_EXECUTED_TREE" ]] || return 1
    fi
    if [[ "$CMD" == lint ]]; then
        # A remote mend result has no binary identity in the local key.
        [[ "${LINT_USED_REMOTE_MEND:-0}" == 0 ]] || return 1
        [[ -n "$LINT_LOADED_CODE_KEY" && "$(lint_code_key)" == "$LINT_LOADED_CODE_KEY" ]] || return 1
        key_options+=(--recheck-mend)
    fi
    key="$(tree_key ${key_options[@]+"${key_options[@]}"})"
    [[ -n "${key}" && -n "${VERDICT_KEY}" ]] || return 1
    if [[ "${key}" != "${VERDICT_KEY}" ]]; then
        if [[ -z "$VERDICT_TREE_KEY" || "$(tree_key --tree-content)" != "$VERDICT_TREE_KEY" ]]; then
            echo "verify.sh: the tree changed while ${CMD} ran, so this result was not recorded; the next ${CMD} runs again."
        fi
        return 1
    fi
    if [[ "${kind}" == fail ]]; then
        verb="failed with status ${EXIT_STATUS}" other=pass
    elif [[ "${host}" == mac ]]; then
        verb="passed on the Mac"
    elif [[ -n "${host}" ]]; then
        verb="passed on ${host}"
    fi
    record="${CACHE_DIR}/${key}${LINT_RECORD_SCOPE:-}"
    if [[ "$kind" == fail && "${LINT_WORKSPACE_FAILED:-0}" == 1 ]]; then record="${CACHE_DIR}/${key}"; fi
    for stale in "${CACHE_DIR}/${key}"*".${other}"; do rm -f "$stale" "${stale%.*}.log"; done
    mv -f "${RUN_LOG}" "${record}.log"
    {
        printf '`verify.sh %s` %s %s, run by %s\nsaved_s=%d\nstatus=%d\n' \
            "$CMD${VERIFY_PACKAGE:+ $VERIFY_PACKAGE}${COMMAND_ARGS[*]:+ ${COMMAND_ARGS[*]}}" "${verb}" "$(user_clock)" \
            "${UNIT_TEAM_ROLE:-the unit director}" "${repeat}" "${EXIT_STATUS}"
        if [[ -n "${host}" ]]; then
            printf 'host=%s\n' "${host}"
        fi
    } > "${record}.${kind}.tmp"
    mv -f "${record}.${kind}.tmp" "${record}.${kind}"
}

# Records a pass on the remote target $3, whose output is in the file $1, as this
# call's pass record. The tree is read before the remote run (VERDICT_KEY) and
# again now, so an edit made during that run leaves nothing recorded. $2 is the
# run's seconds, what a reuse saves.
record_remote_pass() {
    local log=$1 remote_seconds=${2%%.*} target=$3
    if [[ -n "${MAC_LOG_FD:-}" ]]; then eval "exec $MAC_LOG_FD>&-"; MAC_LOG_FD=""; fi
    if [[ -z "${CACHE_DIR}" ]] || ! mkdir -p "${CACHE_DIR}"; then
        rm -f "$log" "${RUN_LOG}"
        RUN_LOG=""
        return 0
    fi
    # A natedev log from before the remote target took the call has nothing to keep.
    if [[ -n "${RUN_LOG}" && "${RUN_LOG}" != "$log" ]]; then
        rm -f "${RUN_LOG}"
    fi
    RUN_LOG="$log"
    EXIT_STATUS=0
    if ! cache_record pass "${remote_seconds:-0}" "$target"; then
        rm -f "$log"
    fi
    RUN_LOG=""
}

# A failed lint is the tree's own answer unless the run never reached a
# verdict: a usage or tooling error (2), the sandbox (3), a kill, or an
# admission or placement failure. A fix pass that still changes
# the tree at the limit can leave more fixes for the next call.
# An incomplete fix pass can also leave fixes for the next call.
# A changed commit fails, but its repaired files can pass in the next call.
lint_failure_is_the_tree() {
    [[ "$CMD" == lint ]] || return 1
    (( CLIPPY_FIX_LIMIT_REACHED == 0 && PLACEMENT_FAILED == 0 )) || return 1
    (( LINT_FIX_INCOMPLETE == 0 )) || return 1
    [[ -z "${LINT_CHANGED_FILES:-}" ]] || return 1
    (( EXIT_STATUS != 2 && EXIT_STATUS != 3 && EXIT_STATUS < 128 )) || return 1
    (( ${RUN_LAST_ATTEMPT_KILLED:-0} == 0 ))
}

# Logs the finished run and records a pass or a lint failure. Runs once:
# INT/TERM and then EXIT both reach it.
finish_run() {
    local status=$1 outcome=failed wall build repeat kind="" host="" code="${EXIT_STATUS}"
    [[ -n "${RUN_LOG}" ]] || return 0
    # Admission only prepares a request. It supplies no test result.
    if [[ -n "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
        rm -f "$RUN_LOG"
        RUN_LOG=""
        return 0
    fi
    wall=$(( SECONDS - RUN_STARTED ))
    build="$(build_seconds)"
    repeat=$(( wall - ${build:-0} ))
    if (( repeat < 0 )); then
        repeat=0
    fi
    case "${status}" in
        completed) outcome=ran kind=pass host=${LINT_CLIPPY_HOST:-} ;;
        interrupted) outcome=interrupted ;;
        cancelled) outcome=cancelled ;;
        error) lint_failure_is_the_tree && kind=fail ;;
    esac
    note_event "${outcome}" "${RUN_STARTED}" "${wall}" "${build:-0}" 0 "${code}"
    if [[ -z "${kind}" || -z "${CACHE_DIR}" ]] || ! cache_record "${kind}" "${repeat}" "${host}"; then
        rm -f "${RUN_LOG}"
    fi
    RUN_LOG=""
}

if [[ -d "${XDG_STATE_HOME:-$HOME/.local/state}/verify/waits" ]]; then
    verify_helper "$VERIFY_START_DIR/verify_wait_state.py" sweep || true
fi
HOLD_WAIT_DIR="$(verify_helper "$BUILD_FOLDERS_SCRIPT" tool --tool verify --owner-pid "$$" --parent "$LINT_TEMP_PARENT")"
# invoke.sh keeps its logs in this folder and claims no second one.
LINT_RUN_DIR="$HOLD_WAIT_DIR"
# A compiling step in a numbered copy names the copy's Cargo target folder here.
STEP_COPY_TARGET_FILE="$HOLD_WAIT_DIR/step-copy-target"
if [[ "$CMD" == lint ]]; then
    # The call owns these files. Cleanup removes them with the wait directory.
    export VERIFY_LINT_VERSIONS_FILE="$HOLD_WAIT_DIR/lint-versions"
    export VERIFY_LINT_RUSTFMT_VERSION_FILE="$HOLD_WAIT_DIR/rustfmt-version"
fi
export BUILDLOG_HOLD_WAIT_FILE="$HOLD_WAIT_DIR/seconds"
export BUILDLOG_HOLD_WAITER_FILE="$HOLD_WAIT_DIR/waiter"
export BUILDLOG_CHECK_FAILED_FILE="$HOLD_WAIT_DIR/check-failed"
trap 'hold_status=$?
    interrupt_hold_wait
    release_status=0
    release_wait_claim || release_status=$?
    if (( hold_status == 0 )); then hold_status=$release_status; fi
    finish_hold_wait "$release_status"
    remove_step_record
    finish_verify_run "$hold_status"
    finish_verify_script_pin
    exit "$hold_status"
' EXIT
# The private run folder owns the metadata. Bash keeps only the path during waits.
GATE_METADATA_FILE="$HOLD_WAIT_DIR/cargo-metadata"
export BUILDLOG_OUTPUT_ROOTS=""
# Check examples before the cache lookup and before any build.
CHECK_UNTESTED_EXAMPLES=0
if [[ "$CMD" == final || ( "$CMD" == test && ( ${#ARGS[@]} -eq 1 \
    || ( ${#ARGS[@]} -eq 3 && "${ARGS[1]}" == --features ) ) ) ]]; then
    CHECK_UNTESTED_EXAMPLES=1
    if [[ "$CMD" == final ]]; then
        EXAMPLE_SCOPE=--workspace
    else
        EXAMPLE_SCOPE="${ARGS[0]:---workspace}"
    fi
    load_metadata
fi
if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then load_metadata; fi
# The test key needs the package dependencies from Cargo metadata.
if [[ "$CMD" == test && ! -s "$GATE_METADATA_FILE" ]]; then
    set_gate_metadata 2>/dev/null || true
fi
hold_interrupted() {
    local signal_name=$1 code=$2
    # Ignore repeated signals while cleanup closes the hold record.
    trap '' INT TERM HUP
    if [[ -n "$HOLD_WAITER_PID" ]]; then
        # A background Bash sleep inherits ignored INT. End that waiter with
        # TERM for every caller signal; keep the caller's status in the record.
        if [[ "$MAC_ONLY" == 1 ]]; then signal_name=TERM; fi
        collect_child "$HOLD_WAITER_PID" "$signal_name"
    fi
    # interrupt_hold_wait stops a placement request before it starts a new helper.
    [[ "${PLACEMENT_CLIENT_ACTIVE:-0}" == 1 ]] || restart_verify_helper
    interrupt_hold_wait
    note_event interrupted "$SECONDS" 0 "" 0 "$code"
    exit "$code"
}
trap 'hold_interrupted INT 130' INT
trap 'hold_interrupted TERM 143' TERM
trap 'hold_interrupted HUP 129' HUP
initialize_step_record
if [[ "$MAC_ONLY" == 0 ]] && cache_lookup; then
    exit "${LOOKUP_STATUS}"
fi
if [[ "$CMD" == test ]]; then compose_nextest_args; fi

trap - INT TERM HUP

# Open a progress window for the duration of this run when a worker session is
# in scope. This is what the unit director's progress header reports against
# while it runs verification itself: an activity, not a pass, so findings.py
# never counts it toward convergence. The launcher-owns-its-own-pass
# rule applies here too — the thing that runs the work opens the window.
PROGRESS_HISTORY="${BUILD_HELPER_ROOT}/direct/progress_history.py"
ACTIVITY_SESSION_DIR="${UNIT_SESSION_DIR:-}"
ACTIVITY_PHASE_ID="${UNIT_PHASE_ID:-}"

# A phase runs two workers against one target/ directory and one Cargo lock,
# so every cargo run below has to be serialized against its peers. Taking the
# token here rather than asking each worker's prompt to take it is deliberate:
# a rule that lives only in a prompt is a rule an agent can drop, and dropping
# this one blocks the whole team behind a lock nobody announced.
#
# UNIT_RUN_DIR is deliberately not UNIT_SESSION_DIR: that
# variable also opens a progress activity window, and concurrent windows
# would collide in a recorder that keeps one.
BOARD_HELPER="${BUILD_HELPER_ROOT}/direct/board.sh"
BOARD_DIR="${UNIT_RUN_DIR:-}"
BOARD_SLOT="${UNIT_TEAM_ROLE:-}"
# The unit director's own run (a session dir, no board, no team role) takes the
# token too, as slot `director` on the session's board, so it queues with the
# workers' detached runs instead of building beside them.
if [[ -z "${BOARD_DIR}" && -z "${BOARD_SLOT}" && -n "${UNIT_SESSION_DIR:-}" ]]; then
    BOARD_DIR="${UNIT_SESSION_DIR}"
    BOARD_SLOT=director
fi
# TOKEN_USED: this run takes the token. TOKEN_HELD: it holds the token now. The
# token is released during holds and remote work.
TOKEN_OWNER_PID=$$
TOKEN_USED=0
TOKEN_HELD=0
# A step routed to the Mac skips its first token acquisition.
TOKEN_WAITED=0
TOKEN_WAITER_PID=""
# A local grant sets this to its hold check: a hold that starts during the token wait ends it.
TOKEN_WAIT_HOLD_CHECK=""
# shellcheck source=/dev/null
source "${BASH_SOURCE[0]%/*}/../lib/conf.sh"
VERIFY_FAST_READ_S="$(conf_value waits size.fast.seconds)" || exit 2
TOKEN_HOLD_S="$(conf_value direct verify_token_hold_seconds)" || exit 2
TOKEN_RENEW_S="$(conf_value direct verify_token_renew_seconds)" || exit 2
TOKEN_RENEW_S=$(awk -v interval="$TOKEN_RENEW_S" -v hold="$TOKEN_HOLD_S" \
    'BEGIN { if (interval > hold / 3) interval = hold / 3; print interval }')
token_wait_clock() {
    # Tests can advance a disposable clock while acquisition still blocks on
    # the real board. Normal calls retain Bash's elapsed-seconds clock.
    if [[ -n "${UNIT_TOKEN_CLOCK_FILE:-}" ]]; then
        read -r TOKEN_CLOCK_NOW < "$UNIT_TOKEN_CLOCK_FILE"
    else
        TOKEN_CLOCK_NOW=$SECONDS
    fi
}
# A run ended during its token wait stops the waiting acquire, gives back a
# token that acquire took in the last instant, then ends by its caller's trap,
# or by the signal itself when the caller has none.
token_wait_left() {
    phase_wait_finish token
    if [[ "${1:-}" == taken ]]; then
        token_acquired
        TOKEN_FIRST_WAIT_DONE=1
    fi
    [[ -z "$TOKEN_WAIT_ENTRY" ]] || rm -f -- "$TOKEN_WAIT_ENTRY" "$TOKEN_WAIT_ENTRY.superseded"
    TOKEN_WAIT_ENTRY=""
    trap - INT TERM HUP
    eval "$TOKEN_CALLER_TRAPS"
}

token_wait_return_token() {
    bash "$BOARD_HELPER" release "$BOARD_DIR" "$BOARD_SLOT" cargo --pid "${TOKEN_OWNER_PID:-$$}" >/dev/null 2>&1 || true
}

token_wait_interrupted() {
    local signal_name=$1
    trap - INT TERM HUP
    if [[ -n "$TOKEN_WAITER_PID" ]]; then
        if [[ "${TOKEN_WAITER_GROUP:-0}" == 1 ]]; then
            "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" \
                "$TOKEN_WAITER_PID" TERM 2>/dev/null || true
            wait "$TOKEN_WAITER_PID" 2>/dev/null || true
        else
            collect_child "$TOKEN_WAITER_PID" TERM
        fi
    fi
    token_wait_return_token
    [[ -z "$TOKEN_WAIT_ENTRY" ]] || rm -f -- "$TOKEN_WAIT_ENTRY" "$TOKEN_WAIT_ENTRY.superseded"
    TOKEN_WAIT_INTERRUPTED=1
    eval "$TOKEN_CALLER_TRAPS"
    kill -s "$signal_name" "${BASHPID:-$$}"
}
# A newer call from the same worker, with the same verb and arguments in the
# same worktree, ends this one while it still waits for its first token: the
# newer call checks a newer tree, so this verdict is no longer wanted (one
# worker queued 27 such calls on 2026-10-21, and peers waited 20 h behind
# them). A lint key leaves out its package. A waiting call keeps a file named
# <slot>.<key>.<start>.<pid> in the board's token_waiters folder. The file of a
# plain lint holds its package. A newer lint of one package does not format each
# other package, so it ends only an older lint of the same package. A newer call
# creates a .superseded file next to each older wait record that it ends. The
# older call reads it during the wait.
# A call that holds the token runs to the end.
#
# The same files make one queue: a call tries for the token only while no
# older call that still runs verify.sh waits. Before, any poller took a freed
# token, and with about 25 calls on one board two calls waited 3 and 3.5 h
# behind newer ones (2026-10-22). A call that releases the token during a
# hold waits again under its first start, in a file with an `.again`
# suffix: it keeps its place, and a newer call does not supersede it, since it
# already took the token once.
VERIFY_SUPERSEDED_STATUS=76
TOKEN_WAITERS_DIR=""
TOKEN_WAITER_PREFIX=""
TOKEN_WAITER_FILE=""
TOKEN_WAITER_OWN_STAMP=0
TOKEN_WAIT_ENTRY=""
TOKEN_FIRST_WAIT_DONE=0
TOKEN_WAITERS_AHEAD=0
# Minutes between the "still waiting for the cargo token" lines.
TOKEN_WAIT_NOTE_MIN=5
token_waiters_key() {
    local key_args=(${ARGS[@]+"${ARGS[@]}"})
    if [[ "${VERIFY_MULTI_TEST:-0}" == 1 ]]; then key_args+=("$VERIFY_PACKAGE"); fi
    if [[ "$CMD" == lint && ${#key_args[@]} -gt 0 && "${key_args[0]}" != --* ]]; then
        key_args=("${key_args[@]:1}")
    fi
    local hash
    hash="$( { printf '%s' "$(pwd -P)"; printf '\0%s' "$CMD" ${key_args[@]+"${key_args[@]}"}; } | hash_stream)"
    printf '%s\n' "${hash:0:16}"
}
supersede_older_waiters() {
    local file name pid stamp own=${TOKEN_WAITER_FILE%.*}
    own=${own##*.}
    local scope=${LINT_RECORD_SCOPE:-}
    if [[ "$scope" == .--all ]]; then scope=""; fi
    for file in "$TOKEN_WAITERS_DIR/$TOKEN_WAITER_PREFIX".*.*; do
        [[ -f "$file" ]] || continue
        name=${file##*/}
        pid=${name##*.}
        stamp=${name%.*}
        stamp=${stamp##*.}
        [[ "$pid" =~ ^[0-9]+$ && "$stamp" =~ ^[0-9]+$ && "$pid" != "${TOKEN_OWNER_PID:-$$}" ]] || continue
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f -- "$file" "$file.superseded"
        elif (( 10#$stamp < 10#$own )) && token_waiter_runs_verify "$pid" &&
                [[ -z "$scope" || "$(cat -- "$file" 2>/dev/null)" == "$scope" ]]; then
            (set -C; : > "$file.superseded") 2>/dev/null || true
            # The older call can remove its wait record during this write.
            [[ -f "$file" ]] || rm -f -- "$file.superseded"
        fi
    done
}
token_waiter_runs_verify() {
    local pid=$1 args=()
    kill -0 "$pid" 2>/dev/null || return 1
    if [[ -r "/proc/$pid/cmdline" ]]; then
        mapfile -d '' args < "/proc/$pid/cmdline" 2>/dev/null || return 1
        [[ "${args[*]}" == *verify.sh* ]]
    else
        ps -p "$pid" -o args= 2>/dev/null | grep -q 'verify\.sh'
    fi
}
# Sets TOKEN_WAITERS_AHEAD to the waiting calls that started before this one,
# and removes the files of calls that no longer run.
count_token_waiters_ahead() {
    local file name pid stamp
    TOKEN_WAITERS_AHEAD=0
    [[ -n "$TOKEN_WAITERS_DIR" ]] || return 0
    for file in "$TOKEN_WAITERS_DIR"/*; do
        [[ -f "$file" ]] || continue
        if [[ "$file" == *.superseded ]]; then
            [[ -f "${file%.superseded}" ]] || rm -f -- "$file"
            continue
        fi
        name=${file##*/}
        name=${name%.again}
        pid=${name##*.}
        stamp=${name%.*}
        stamp=${stamp##*.}
        [[ "$pid" =~ ^[0-9]+$ && "$stamp" =~ ^[0-9]+$ && "$pid" != "${TOKEN_OWNER_PID:-$$}" ]] || continue
        if ! token_waiter_runs_verify "$pid"; then
            rm -f -- "$file" "$file.superseded"
        elif (( 10#$stamp < 10#$TOKEN_WAITER_OWN_STAMP )); then
            TOKEN_WAITERS_AHEAD=$(( TOKEN_WAITERS_AHEAD + 1 ))
        fi
    done
}
# Prints the token wait to the log: a line when it starts, one every
# TOKEN_WAIT_NOTE_MIN minutes, and one when the token is taken.
token_wait_note() {
    local kind=$1 waited_min=$2 holder="" holder_pid="" who
    if [[ -r "${BOARD_DIR}/locks/cargo.d/holder" ]]; then
        holder=$(< "${BOARD_DIR}/locks/cargo.d/holder")
    fi
    if [[ -r "${BOARD_DIR}/locks/cargo.d/holder_pid" ]]; then
        holder_pid=$(< "${BOARD_DIR}/locks/cargo.d/holder_pid")
    fi
    if [[ "$holder_pid" == "${TOKEN_OWNER_PID:-$$}" ]]; then
        who="this call holds it (pid $holder_pid)"
    elif [[ -n "$holder" ]]; then
        who="$holder (pid ${holder_pid:-unknown}) holds it"
    elif (( TOKEN_WAITERS_AHEAD > 0 )); then
        who="it is free and goes to an earlier call"
    else
        who="it came free just now"
    fi
    case "$kind" in
        first) printf 'waiting for the cargo token since %s: %s; calls ahead of this one: %d\n' \
            "$(TZ="$("$PY" -S "$(dirname "${VERIFY_ENTRY_SCRIPT:-${BASH_SOURCE[0]}}")/../lib/user_zone.py" 2>/dev/null)" date '+%H:%M %Z')" \
            "$who" "$TOKEN_WAITERS_AHEAD" >&2 ;;
        still) printf 'still waiting for the cargo token (%d min): %s; calls ahead of this one: %d\n' \
            "$waited_min" "$who" "$TOKEN_WAITERS_AHEAD" >&2 ;;
        taken) printf 'took the cargo token after %d min\n' "$waited_min" >&2 ;;
    esac
}
# Ends a call that a newer one replaced. Its caller reads this as no verdict,
# never as a failure to repair: the newer call's result answers instead.
# A step whose call is gone has no one to give a result to, and the token
# never comes: board.sh answers a dead --pid with "gone" (exit 4). On
# 2026-10-20 a step a test left behind tried again here for 45 h.
token_wait_orphaned() {
    [[ -z "$TOKEN_WAIT_ENTRY" ]] || rm -f -- "$TOKEN_WAIT_ENTRY" "$TOKEN_WAIT_ENTRY.superseded"
    trap - INT TERM HUP
    echo "verify.sh: the call that started this step is gone, so the step stops waiting for the cargo token." >&2
    exit 1
}
check_token_supersession() {
    local started=$1
    [[ "${2:-}" == superseded ]] || token_wait_superseded || return 0
    token_wait_clock
    TOKEN_WAIT_S=$(( TOKEN_CLOCK_NOW - started ))
    token_wait_return_token
    rm -f -- "$TOKEN_WAIT_ENTRY" "$TOKEN_WAIT_ENTRY.superseded"
    trap - INT TERM HUP
    printf 'verify.sh: superseded by a newer %s call; this call ran nothing. Read the newer call'"'"'s result: nothing failed and nothing needs a repair.\n' "$CMD"
    note_event superseded "$SECONDS" 0 "" 0 "$VERIFY_SUPERSEDED_STATUS"
    exit "$VERIFY_SUPERSEDED_STATUS"
}
# A release stays visible to every shell until an acquisition succeeds.
sync_token_state() {
    if [[ -n "${TOKEN_WAIT_FILE:-}" && -e "${TOKEN_WAIT_FILE}.given_back" ]]; then
        TOKEN_HELD=0
    fi
}

token_acquired() {
    TOKEN_HELD=1
    [[ -z "${TOKEN_WAIT_FILE:-}" ]] || rm -f "${TOKEN_WAIT_FILE}.given_back"
}

# Dead holders release the token. The queue removes waiters whose verify.sh ended.
# TOKEN_WAITED records the elapsed wait in seconds.
# The local argument disables remote routing for a local formatter.
record_token_wait() {
    if (( TOKEN_WAITED > 0 )) && [[ -n "${TOKEN_WAIT_FILE:-}" ]]; then
        local output=$TOKEN_WAIT_FILE
        if [[ -n "${VERIFY_WAIT_DIR:-}" && "$VERIFY_WAIT_DIR" != "$HOLD_WAIT_DIR" ]]; then
            output="$VERIFY_WAIT_DIR/token-seconds"
        fi
        printf '%s\n' "$TOKEN_WAITED" >> "$output"
    fi
}

token_wait_owner_alive() {
    local owner=${TOKEN_OWNER_PID:-$$}
    if [[ -n "${VERIFY_WAIT_OWNER_START:-}" ]]; then
        verify_wait_owner_start "$owner" "$VERIFY_WAIT_OWNER_START" 2>/dev/null
    else
        kill -0 "$owner" 2>/dev/null
    fi
}

token_wait_superseded() {
    [[ -n "$TOKEN_WAIT_ENTRY" && -f "$TOKEN_WAIT_ENTRY.superseded" ]]
}

token_wait_check() {
    status=0
    if [[ "${BASHPID:-$$}" == "${TOKEN_OWNER_PID:-$$}" || -n "${TOKEN_WAIT_PHASE_PID:-}" ]] &&
            [[ -n "${TREE_WATCH_DIR:-}" ]] && after_tree_change; then
        token_end=tree
    elif token_wait_superseded; then
        token_end=superseded
    elif ! token_wait_owner_alive; then
        token_end=orphan
    elif [[ -n "$TOKEN_WAIT_HOLD_CHECK" ]]; then
        "$TOKEN_WAIT_HOLD_CHECK" || { status=$?; token_end=hold; }
    fi
    [[ -z "$token_end" ]] || return 1
    count_token_waiters_ahead
}

token_wait_board() {
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec bash "$BOARD_HELPER" acquire "$BOARD_DIR" "$BOARD_SLOT" cargo \
            --pid "${TOKEN_OWNER_PID:-$$}" --hold "$TOKEN_HOLD_S" "$@"
    ) >/dev/null 2>&1 &
    TOKEN_WAITER_PID=$!
    local result=0
    wait "$TOKEN_WAITER_PID" || result=$?
    TOKEN_WAITER_PID=""
    return "$result"
}

token_wait_announce() {
    phase_wait_start token "cargo token"
    if (( noted < 0 )); then
        token_wait_note first 0
        noted=0
    fi
}

# The worker and the caller use the same checks and retry delays.
token_wait_loop() {
    local pause waited
    while token_wait_check; do
        if (( noted >= 0 || TOKEN_WAITERS_AHEAD > 0 )) || [[ -d "$BOARD_DIR/locks/cargo.d" ]]; then
            token_wait_announce
        fi
        pause=3
        if (( TOKEN_WAITERS_AHEAD == 0 )); then
            pause=1
            status=0
            token_wait_board --wait 3 || status=$?
            if ! token_wait_owner_alive || (( status == 4 )); then
                token_end=orphan
            elif token_wait_superseded; then
                token_end=superseded
            elif (( status == 0 )); then
                token_end=taken
            fi
            [[ -z "$token_end" ]] || return 0
        fi
        token_wait_clock
        waited=$(( (TOKEN_CLOCK_NOW - started) / 60 ))
        if (( noted < 0 )); then
            token_wait_announce
        elif (( waited >= noted + TOKEN_WAIT_NOTE_MIN )); then
            token_wait_note still "$waited"
            noted=$waited
        fi
        sleep "$pause" || { status=$?; token_end=left; return 0; }
    done
}

start_token_wait() {
    local state=$1 result=$2 variable monitor=0
    local VERIFY_WAIT_GATE_READ="" VERIFY_WAIT_GATE_WRITE=""
    local -a variables=()
    if [[ -z "${VERIFY_WAIT_OWNER_START:-}" ]]; then
        VERIFY_WAIT_OWNER_START=$(verify_wait_owner_start "$$") || return $?
    fi
    local TOKEN_WAIT_PHASE_PID=$$ TOKEN_WAIT_SECONDS=$SECONDS TOKEN_WAIT_MONO=${BASH_MONOSECONDS:-$EPOCHSECONDS}
    for variable in BOARD_DIR BOARD_HELPER BOARD_SLOT TOKEN_OWNER_PID TOKEN_WAITERS_DIR TOKEN_WAITER_OWN_STAMP \
                    TOKEN_WAIT_ENTRY TOKEN_WAIT_NOTE_MIN TOKEN_HOLD_S UNIT_TOKEN_CLOCK_FILE TOKEN_WAIT_HOLD_CHECK \
                    TOKEN_WAIT_PHASE_PID TOKEN_WAIT_SECONDS TOKEN_WAIT_MONO VERIFY_WAIT_OWNER_START VERIFY_PROC_ROOT \
                    TREE_WATCH_DIR VERIFY_ENTRY_SCRIPT PY PHASE_WAIT_SESSION PHASE_WAIT_RECORDER \
                    PHASE_TOKEN_OBSERVATION PHASE_TOKEN_HOLDER HOLD_WAIT_DIR STEP_RECORD_SCRIPT DOC_REPO_TOP \
                    BUILD_HOLD_DIR BUILDLOG_MEM_PY BUILD_TARGETS_SCRIPT BUILDLOG_CALL_ID BUILDLOG_CALLER \
                    BUILDLOG_HOLD_CALL_ID BUILDLOG_HOLD_CALLER BUILDLOG_CHECK_FAILED_FILE \
                    BUILDLOG_PLACEMENT_EPISODE PLACEMENT_SESSION; do
        if [[ -v "$variable" ]]; then variables+=("$variable"); fi
    done
    {
        declare -p "${variables[@]}"
        declare -f token_wait_loop token_wait_check token_wait_board token_wait_owner_alive verify_wait_owner_start \
            token_wait_superseded token_wait_note token_wait_clock token_wait_announce token_wait_orphaned \
            count_token_waiters_ahead token_waiter_runs_verify after_tree_change phase_wait_start phase_wait_finish \
            phase_wait_holder_flags build_hold_check_local build_hold_applies build_hold_nothing_held build_hold_call \
            buildlog_memory_python build_hold_check_result build_check_stop build_check_record_failure
    } > "$state" || return $?
    open_verify_wait_gate "$state.start" || return $?
    [[ $- != *m* ]] || monitor=1
    set -m
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        eval "exec $VERIFY_WAIT_GATE_WRITE>&-"
        exec env -u SHELLOPTS "$BASH" "$VERIFY_START_DIR/verify_token_worker.sh" \
            "$state" "$result" "$started" "$noted" "$VERIFY_WAIT_GATE_READ"
    ) &
    TOKEN_WAITER_PID=$!
    TOKEN_WAITER_GROUP=1
    if [[ "$monitor" == 0 ]]; then set +m; fi
    eval "exec $VERIFY_WAIT_GATE_READ<&-"
    local VERIFY_WAIT_TOKEN_STARTED=$started
    exec_verify_wait token-wait "$TOKEN_WAITER_PID" "$result" || release_verify_wait_gate
    wait "$TOKEN_WAITER_PID" || true
}

acquire_token() {
    local started noted=-1 status=0 token_end="" result=""
    if [[ "${verify_resume_token:-0}" == 1 && "${VERIFY_WAIT_RESTORING:-0}" == 1 ]]; then
        started=$VERIFY_WAIT_TOKEN_STARTED
        result=$VERIFY_WAIT_STATUS_PATH
        VERIFY_WAIT_RESTORING=0
    else
        buildlog_check_nested_step || return $?
        sync_token_state
        TOKEN_WAITED=0
        [[ "$TOKEN_USED" == 1 && "$TOKEN_HELD" == 0 ]] || return 0
        # Only the call can restore its traps. A step subshell has none to restore.
        TOKEN_CALLER_TRAPS=""
        if [[ "${BASHPID:-$$}" == "${TOKEN_OWNER_PID:-$$}" ]]; then
            TOKEN_CALLER_TRAPS="$(trap -p INT TERM HUP)"
        fi
        trap 'token_wait_interrupted INT' INT
        trap 'token_wait_interrupted TERM' TERM
        trap 'token_wait_interrupted HUP' HUP
        token_wait_clock
        started=$TOKEN_CLOCK_NOW
        TOKEN_WAIT_ENTRY=""
        if [[ -n "$TOKEN_WAITER_FILE" ]]; then
            TOKEN_WAIT_ENTRY=$TOKEN_WAITER_FILE
            (( TOKEN_FIRST_WAIT_DONE == 0 )) || TOKEN_WAIT_ENTRY="$TOKEN_WAITER_FILE.again"
            printf '%s' "${LINT_RECORD_SCOPE:-}" > "$TOKEN_WAIT_ENTRY"
        fi
        if [[ "${verify_resume_token:-0}" == 1 ]]; then
            if token_wait_check; then
                # The board's default tries once. Any retry belongs to the worker.
                if (( TOKEN_WAITERS_AHEAD == 0 )) && [[ ! -d "$BOARD_DIR/locks/cargo.d" ]] && token_wait_board; then
                    token_end=taken
                else
                    token_wait_announce
                    result="$HOLD_WAIT_DIR/token-wait.$$.status"
                    if ! start_token_wait "$HOLD_WAIT_DIR/token-wait.$$.sh" "$result"; then
                        result=""
                    fi
                fi
            fi
        fi
        if [[ -z "$result" && -z "$token_end" ]]; then token_wait_loop; fi
    fi

    TOKEN_WAITER_PID="" TOKEN_WAITER_GROUP=0
    if [[ -n "$result" ]]; then
        if [[ ! -r "$result" ]] || ! read -r token_end status noted < "$result" ||
                [[ ! "$token_end" =~ ^(taken|hold|left|tree|orphan|superseded)$ ]] ||
                [[ ! "$status" =~ ^[0-9]{1,3}$ || ! "$noted" =~ ^-?[0-9]+$ ]]; then
            token_wait_return_token
            printf 'verify.sh: the cargo token waiter did not report a result.\n' >&2
            token_end=left status=2
        fi
        rm -f -- "$result"
    fi
    check_token_supersession "$started" "$token_end"
    case "$token_end" in
        tree)
            token_wait_return_token
            cancel_tree_run
            return "$TREE_CHANGED_STATUS" ;;
        orphan) token_wait_orphaned ;;
        taken) ;;
        hold)
            token_wait_clock
            TOKEN_WAITED=$(( TOKEN_CLOCK_NOW - started ))
            token_wait_left
            return "$status" ;;
        *) token_wait_left; return "$status" ;;
    esac
    token_wait_left taken
    token_wait_clock
    TOKEN_WAITED=$(( TOKEN_CLOCK_NOW - started ))
    (( noted < 0 )) || token_wait_note taken $(( TOKEN_WAITED / 60 ))
}
if [[ -n "${BOARD_DIR}" && -n "${BOARD_SLOT}" && -f "${BOARD_HELPER}" ]]; then
    TOKEN_USED=1
    TOKEN_WAITERS_DIR="${BOARD_DIR}/token_waiters"
    TOKEN_WAITER_PREFIX="${BOARD_SLOT}.$(token_waiters_key)"
    mkdir -p "$TOKEN_WAITERS_DIR"
    TOKEN_WAITER_STAMP=${EPOCHREALTIME:-$(date +%s).000000}
    TOKEN_WAITER_OWN_STAMP=${TOKEN_WAITER_STAMP/[.,]/}
    TOKEN_WAITER_FILE="${TOKEN_WAITERS_DIR}/${TOKEN_WAITER_PREFIX}.${TOKEN_WAITER_OWN_STAMP}.$TOKEN_OWNER_PID"
    supersede_older_waiters
fi

# The guardian ends the step when the owner pipe closes. The owner forwards a stop signal to the step.
# The workload records its group leader under the token guard before it starts the command.
STEP_OWNER_PY='
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

wait_group = os.environ.pop("VERIFY_WAIT_STEP_GROUP", "") == "1"

def shell_status(status: int) -> int:
    return status if status >= 0 else 128 - status

with open(Path(os.environ["VERIFY_PROCESS_GROUP_LIB"]) / "package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib import process_supervisor
from scripts.lib.process_start import Started, process_start, process_start_format

def identity(pid):
    result = process_start(pid)
    if not isinstance(result, Started):
        raise RuntimeError("cannot read the step owner start")
    return result.start

if sys.argv[1] == "--workload":
    lock = Path(sys.argv[2])
    holder = sys.argv[3]
    command = sys.argv[4:]
    with (lock.parent / "cargo.guard").open("a+") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            recorded = (lock / "holder_pid").read_text()
        except OSError:
            recorded = ""
        if recorded != holder:
            lost_file = os.environ.get("VERIFY_TOKEN_LOST_FILE")
            if lost_file:
                Path(lost_file).write_text("lost")
            print("verify.sh: lost the cargo token before its step started", file=sys.stderr)
            sys.exit(125)
        record = lock / f"owned.{os.getpid()}.tmp"
        record.write_text(json.dumps({"group": os.getpid(), "start": identity(os.getpid()), "start_format": process_start_format()}))
        os.replace(record, lock / "owned")
        # The admission service uses the sidecar to tell that the guard allowed the step.
        if sidecar := os.environ.pop("BUILDLOG_SCOPE_SIDECAR", ""):
            Path(sidecar).write_text(os.environ["BUILDLOG_STEP_SCOPE"] + "\n")
        fcntl.flock(guard, fcntl.LOCK_UN)
    os.environ.pop("BUILDLOG_DEFER_SCOPE_SIDECAR", None)
    sys.exit(shell_status(subprocess.call(command)))

with process_supervisor.launch([sys.executable, "-I", "-S", "-c", os.environ["VERIFY_STEP_OWNER_SOURCE"],
                                "--workload", *sys.argv[1:]]) as workload:
    # A stop of the step group reaches the workload group, so the command can handle it.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda signum, _frame: workload.send_group_signal(signum))
    status = workload.wait()
    if wait_group:
        # Wait inside the guardian scope: its cleanup would end the members that still run.
        from scripts.direct.verify_temp import wait_step_group
        wait_step_group(workload.pid)
    sys.exit(shell_status(status))
'

# Preserve the shared invocation policy (including systemd scopes and its
# fallback), changing only the command it launches while this token is held.
eval "$(declare -f buildlog_exec | sed '1s/buildlog_exec/buildlog_exec_unowned/')"
eval "$(declare -f buildlog_write_step | sed '1s/buildlog_write_step/buildlog_write_worktree_step/')"

buildlog_write_step() {
    if [[ -z "${VERIFY_COPY_SOURCE:-}" || ( "$CMD" != doc && "$VERIFY_COPY_TREE" == "$VERIFY_COPY_HEAD" ) ]] \
            || ! buildlog_step_compiles "${@:7}"; then
        buildlog_write_worktree_step "$@"
        return
    fi
    # Another step can take the copy before the recorder reads the tree.
    BUILDLOG_TARGET_FOLDER="${BUILDLOG_TARGET_FOLDER:-}" BUILDLOG_TEST_PHASE_FILE="${BUILDLOG_TEST_PHASE_FILE:-}" \
        BUILDLOG_TREE_START="$PLACEMENT_SOURCE_KEY" BUILDLOG_MEM_WAIT_S="${BUILDLOG_MEM_WAIT_S:-0}" \
        "$PY" "$STEP_COPIES_SCRIPT" hold --repo "$VERIFY_COPY_SOURCE" --tree "$VERIFY_COPY_TREE" --scratch -- \
        "$BUILD_HELPER_ROOT/lib/py" "$BUILDLOG_RECORD" step "$@" </dev/null >/dev/null 2>&1
}

renew_token() {
    local status=0
    bash "${BOARD_HELPER}" renew "${BOARD_DIR}" "${BOARD_SLOT}" cargo \
        --pid "${1:-${TOKEN_OWNER_PID:-$$}}" --hold "$TOKEN_HOLD_S" >/dev/null 2>&1 || status=$?
    # Status 2 means the guard cannot confirm ownership. Continue renewal.
    (( status == 0 || status == 2 ))
}

wait_for_token_renewal() {
    local owner=$1 renew_parent=$2 BOARD_HELPER=$3 BOARD_DIR=$4 BOARD_SLOT=$5 TOKEN_HOLD_S=$6 TOKEN_RENEW_S=$7
    local renew_sleep_pid="" renew_previous_pid="" renew_sleep_starting=0
    # Stop and collect only the sleep that this renewer started.
    trap '
        trap "" INT TERM HUP
        # Bash sets $! before it can run this trap after the sleep starts.
        if (( renew_sleep_starting )) && [[ "${!:-}" != "$renew_previous_pid" ]]; then
            renew_sleep_pid=$!
        fi
        if [[ -n "$renew_sleep_pid" ]]; then
            collect_child "$renew_sleep_pid" TERM
        fi
        exit 0
    ' INT TERM HUP
    while kill -0 "$owner" 2>/dev/null && kill -0 "$renew_parent" 2>/dev/null; do
        renew_previous_pid=${!:-}
        renew_sleep_starting=1
        sleep "$TOKEN_RENEW_S" &
        renew_sleep_pid=$!
        renew_sleep_starting=0
        wait "$renew_sleep_pid" || break
        renew_sleep_pid=""
        renew_token "$owner" || break
    done
}

# Each step command owns one renewer. Release stops the renewer before ownership changes.
start_token_renewer() {
    [[ "${TOKEN_HELD:-0}" -eq 1 ]] || return 0
    renew_token || return 1
    local renew_parent=${BASHPID:-$$}
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        # Replace the fork so the renewer does not keep Verify's functions and variables.
        exec "$BASH" -euo pipefail -c "$(declare -f collect_child renew_token wait_for_token_renewal)
wait_for_token_renewal \"\$@\"" verify-token-renewer \
            "${TOKEN_OWNER_PID:-$$}" "$renew_parent" "$BOARD_HELPER" "$BOARD_DIR" "$BOARD_SLOT" "$TOKEN_HOLD_S" "$TOKEN_RENEW_S"
    ) &
    TOKEN_RENEWER_PID=$!
}

stop_token_renewer() {
    [[ -n "${TOKEN_RENEWER_PID:-}" ]] || return 0
    collect_child "$TOKEN_RENEWER_PID" TERM
    TOKEN_RENEWER_PID=""
}

buildlog_exec() {
    if [[ -n "${VERIFY_COPY_SOURCE:-}" ]] && buildlog_step_compiles "$@"; then
        local copy_words=()
        # A build reads its binary from the copy's target folder (print_built_binaries).
        if [[ "$CMD" == build ]]; then
            rm -f -- "$STEP_COPY_TARGET_FILE"
            copy_words=(--target-file "$STEP_COPY_TARGET_FILE")
        fi
        set -- "$PY" "$STEP_COPIES_SCRIPT" hold --repo "$VERIFY_COPY_SOURCE" --tree "$VERIFY_COPY_TREE" \
            --step "$CMD" ${copy_words[@]+"${copy_words[@]}"} -- "$@"
    fi
    if [[ "${TOKEN_HELD}" -eq 1 ]]; then
        local TOKEN_RENEWER_PID="" step_status=0
        if ! start_token_renewer; then
            printf lost > "${HOLD_WAIT_DIR:?}/token-lost"
            printf 'verify.sh: lost the cargo token before its step started\n' >&2
            return 125
        fi
        VERIFY_TOKEN_LOST_FILE="${HOLD_WAIT_DIR:+$HOLD_WAIT_DIR/token-lost}" \
            BUILDLOG_DEFER_SCOPE_SIDECAR=1 \
            VERIFY_WAIT_STEP_GROUP="${VERIFY_SESSION_TEMP_FD:+1}" \
            VERIFY_PY_HELPER=STEP_OWNER_PY buildlog_exec_unowned env VERIFY_PROCESS_GROUP_LIB="$(dirname -- "${STEP_RECORD_SCRIPT:-$BOARD_HELPER}")/../lib" \
                VERIFY_STEP_OWNER_SOURCE="$STEP_OWNER_PY" "$PY" -c "$STEP_OWNER_PY" \
                "${BOARD_DIR}/locks/cargo.d" "${TOKEN_OWNER_PID:-$$}" "$@" || step_status=$?
        stop_token_renewer
        return "$step_status"
    else
        buildlog_exec_unowned "$@"
    fi
}

# Retry only when the ownership guard started no command.
# run_once releases the reservation and sampler before this call.
buildlog_retry_unstarted_step() {
    BUILDLOG_RETRY_STEP=0
    [[ -s "$HOLD_WAIT_DIR/token-lost" ]] || return 0
    rm -f "$HOLD_WAIT_DIR/token-lost"
    # shellcheck disable=SC2034 # invoke.sh reads this callback result.
    BUILDLOG_RETRY_STEP=1
    TOKEN_HELD=0
    if [[ -n "${BUILDLOG_PLACEMENT_EPISODE:-}" ]]; then
        if [[ -n "${TOKEN_WAIT_FILE:-}" ]]; then
            : > "${TOKEN_WAIT_FILE}.given_back"
        fi
        BUILDLOG_RETRY_STEP=0
        return "$LINT_LEFT_QUEUE_STATUS"
    fi
    if ! buildlog_step_compiles "$@"; then
        acquire_token local || return $?
        record_token_wait
    fi
}

release_token() {
    stop_token_renewer
    # A subshell records its release for the parent shell.
    # A killed acquisition can still hold the token, so release that token too.
    if [[ -n "${TOKEN_WAIT_FILE:-}" && -e "${TOKEN_WAIT_FILE}.given_back" ]]; then
        if [[ "${TOKEN_HELD}" -eq 1 ]]; then
            (
                [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                exec bash "${BOARD_HELPER}" release "${BOARD_DIR}" "${BOARD_SLOT}" cargo --pid "${TOKEN_OWNER_PID:-$$}"
            ) >/dev/null 2>&1 || true
        fi
        TOKEN_HELD=0
    fi
    [[ "${TOKEN_HELD}" -eq 1 ]] || return 0
    local release_status=0
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec bash "${BOARD_HELPER}" release "${BOARD_DIR}" "${BOARD_SLOT}" cargo --pid "${TOKEN_OWNER_PID:-$$}"
    ) >/dev/null || release_status=$?
    # An ownership identity change permits reclaim. Preserve the original step result.
    (( release_status == 0 || release_status == 3 )) || return "$release_status"
    TOKEN_HELD=0
    if [[ -n "${TOKEN_WAIT_FILE:-}" ]]; then
        : > "${TOKEN_WAIT_FILE}.given_back"
    fi
}

# A local attempt waits for memory without its cargo token, so the unit's other
# calls keep building. After the grant it takes the token; the grant keeps its
# reservation during that wait. A grant from placement already holds the token.
eval "$(declare -f buildlog_wait_for_memory | sed '1s/buildlog_wait_for_memory/buildlog_wait_for_memory_only/')"
buildlog_wait_for_memory() {
    if [[ -n "${BUILDLOG_SELECTED_LOCAL_GRANT:-}" ]]; then
        buildlog_wait_for_memory_only "$@"
        return $?
    fi
    local status=0
    BUILDLOG_MEM_WAIT_S=0
    step_state waiting_hold
    sync_token_state
    release_token || return $?
    buildlog_wait_for_memory_only "$@" || status=$?
    if (( BUILDLOG_MEM_WAIT_S > 0 )); then
        buildlog_memory_event "memory-seconds $BUILDLOG_MEM_WAIT_S"
    fi
    if (( status != 0 )) || [[ "$BUILDLOG_MEM_OUTCOME" != Granted ]]; then
        return "$status"
    fi
    acquire_token local || status=$?
    if (( status != 0 )); then
        buildlog_release_memory "$status"
        return "$status"
    fi
    record_token_wait
    step_state on_natedev
}

# A build hold stops every natedev build, so a step gives the token back while
# it waits out a hold too, and takes it again after the release; a step that
# leaves the hold wait for the Mac (status LINT_LEFT_QUEUE_STATUS) does not. The
# hold time stays in the hold wait record; only the time to take the token
# again counts as token wait. With no hold present, nothing is given back.
refresh_test_build_inputs() {
    # Admission and the recorder must see the inputs after a hold, just as
    # buildlog_begin takes its source key after that wait.
    rm -f "$HOLD_WAIT_DIR/test-build-inputs"
    VERIFY_COMPUTE_TEST_BUILD=1 set_verdict_keys
    export BUILDLOG_TEST_BUILD_KEY="" BUILDLOG_TEST_TARGET_DIR="" BUILDLOG_TEST_BUILD_DIR=""
    if [[ -f "$HOLD_WAIT_DIR/test-build-inputs" ]]; then
        { IFS= read -r BUILDLOG_TEST_BUILD_KEY; IFS= read -r BUILDLOG_TEST_TARGET_DIR;
          IFS= read -r BUILDLOG_TEST_BUILD_DIR; } \
            < "$HOLD_WAIT_DIR/test-build-inputs"
    fi
    # A hold can also arrive during memory admission, after buildlog_begin.
    if [[ -n "${BUILDLOG_START:-}" ]]; then
        buildlog_read_context ${BUILDLOG_STEP_ARGV[@]+"${BUILDLOG_STEP_ARGV[@]}"}
    fi
    TEST_BUILD_INPUTS_READY=1
}
TEST_BUILD_INPUTS_READY=0

eval "$(declare -f build_hold_wait_local | sed '1s/build_hold_wait_local/build_hold_wait_local_only/')"

build_hold_wait_local() {
    local status=0 held_before=${TOKEN_HELD:-0}
    if ! build_hold_applies || build_hold_nothing_held; then
        return 0
    fi
    step_state waiting_hold
    phase_wait_start hold "build hold"
    if [[ "$held_before" == 1 ]]; then release_token || return $?; fi
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        build_hold_wait_local_only "$@"
    ) || status=$?
    phase_wait_finish hold
    if [[ "$held_before" != 1 ]]; then
        if [[ "${status:-0}" -ne 0 ]]; then return "$status"; fi
        if [[ "$TEST_BUILD_INPUTS_READY" == 1 ]]; then refresh_test_build_inputs; fi
        return 0
    fi
    [[ "$status" == 0 ]] || return "$status"
    acquire_token || return $?
    record_token_wait
    if [[ "$TEST_BUILD_INPUTS_READY" == 1 ]]; then refresh_test_build_inputs; fi
    return "$status"
}

# Again before the first step: a peer running this same call on this tree may
# have recorded its result since the first lookup.
if [[ "$MAC_ONLY" == 0 ]] && cache_lookup --after-wait; then
    if ! release_token && (( LOOKUP_STATUS == 0 )); then
        LOOKUP_STATUS=1
    fi
    exit "${LOOKUP_STATUS}"
fi
RUN_STARTED=${SECONDS}
MEM_KILL_FILE="$(mktemp "$HOLD_WAIT_DIR/memory-kills.XXXXXX")"
TOKEN_WAIT_FILE="$(mktemp "$HOLD_WAIT_DIR/token-waits.XXXXXX")"
if [[ "$CMD" == test ]]; then
    # The common path calculates once; a later hold refreshes after its wait.
    refresh_test_build_inputs
fi
save_verify_exit_stderr() {
    VERIFY_EXIT_STDERR_FD=""
    {
        local fd
        fd=$(first_free_fd 74)
        if eval "exec $fd>&1"; then
            VERIFY_EXIT_STDERR_FD=$fd
        fi
    } 1>&2 2>/dev/null || true
}

run_log_tee() {
    [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
    # Keep readers alive while verify_interrupted stops the step and records its result.
    # An early reader exit can cause SIGPIPE during cleanup.
    trap '' INT TERM HUP
    exec tee -i -a "$RUN_LOG"
}

start_run_log() {
    exec > >(run_log_tee)
    RUN_LOG_PIDS+=("$!")
    # Keep the caller's error stream for the interruption message.
    exec 76>&2
    RUN_LOG_STDERR=76
    exec 2> >(run_log_tee >&2)
    RUN_LOG_PIDS+=("$!")
}

stop_interrupted_run_log() {
    # Stop blocked readers after cleanup. They can ignore EOF while their output pipe is full.
    [[ ${#RUN_LOG_PIDS[@]} -gt 0 ]] || return 0
    set +x
    exec >/dev/null 2>&1
    local pid
    for pid in "${RUN_LOG_PIDS[@]}"; do kill -KILL "$pid" 2>/dev/null || true; done
    for pid in "${RUN_LOG_PIDS[@]}"; do wait "$pid" 2>/dev/null || true; done
    RUN_LOG_PIDS=()
}

# Save the original stderr before the run log redirects it.
save_verify_exit_stderr

if [[ -n "${CACHE_DIR}" ]] && mkdir -p "${CACHE_DIR}"; then
    # Taken now, after the token and hold waits: an edit made while this call
    # waited is part of the tree it runs on.
    if [[ "$CMD" != test ]]; then set_verdict_keys; fi
    RUN_LOG="${CACHE_DIR}/run.$$.log"
    : > "${RUN_LOG}"
    start_run_log
fi

ACTIVITY_ACTIVE=0
if [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" && -n "${ACTIVITY_SESSION_DIR}" \
      && -f "${ACTIVITY_SESSION_DIR}/progress_history_state.json" ]]; then
    # The gate notes under the stage table print this text verbatim, so it is
    # the invocation itself: "verify.sh test hana" names both the command that
    # ran and the script to open when a gate misbehaves, where a bare
    # "test hana" answered neither.
    if verify_helper "${PROGRESS_HISTORY}" start-activity \
        --session-dir "${ACTIVITY_SESSION_DIR}" \
        --phase-id "${ACTIVITY_PHASE_ID}" \
        --label "Verification" \
        --activity "verify.sh ${CMD}${*:+ $*}" >/dev/null 2>&1; then
        ACTIVITY_ACTIVE=1
        finish_activity() {
            local status=$1
            # An activity row shows an outcome, and "completed" only says the
            # window closed. Name what the gate actually did.
            local result=""
            case "${status}" in
                completed) result="pass" ;;
                error) result="fail" ;;
                cancelled) status=canceled ;;
            esac
            verify_helper "${PROGRESS_HISTORY}" finish-activity \
                --session-dir "${ACTIVITY_SESSION_DIR}" \
                --phase-id "${ACTIVITY_PHASE_ID}" \
                --status "${status}" \
                --result "${result}" >/dev/null 2>&1 || true
        }
    fi
fi

# One exit path for both the progress window and the token, so a run that fails
# or is interrupted still hands the token back instead of leaving its peers to
# wait out the hold.
verify_cleanup() {
    local status=$1 outcome=ran release_status=0
    if [[ "$EXIT_STATUS" == "$TREE_CHANGED_STATUS" ]]; then status=cancelled; fi
    if [[ -n "${DOC_COPY_OWNER_PID:-}" ]]; then step_close_checkout stop; fi
    if [[ -n "${COPY_RUN_WATCH_PID:-}" ]]; then collect_child "$COPY_RUN_WATCH_PID" TERM; fi
    stop_tree_watch
    remove_tree_watch
    lint_copy_drop
    if [[ "$STEP_RECORD_ACTIVE" == 1 ]]; then
        publish_step_state waiting_hold || true
    fi
    stop_copy_watch || true
    if [[ "$status" != interrupted ]]; then interrupt_hold_wait; fi
    release_wait_claim || release_status=$?
    if (( release_status != 0 && EXIT_STATUS == 0 )); then
        EXIT_STATUS=$release_status
        status=error
    fi
    if [[ -n "${VERIFY_PLAN_NUMBER:-}" && -n "${BUILDLOG_RUN:-}" &&
            -z "${VERIFY_PLAN_PROGRESS:-}" && -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" end-step-plan --run "$BUILDLOG_RUN" >/dev/null 2>&1 || true
    fi
    finish_run "${status}" || true
    # finish_run notes only a run with a record log; every other call is noted
    # here (note_event notes a call once). Its build time is unknown.
    case "${status}" in
        error) outcome=failed ;;
        cancelled) outcome=cancelled ;;
        interrupted) outcome=interrupted ;;
    esac
    note_event "${outcome}" "${RUN_STARTED}" $(( SECONDS - RUN_STARTED )) "" 0 "${EXIT_STATUS}" || true
    finish_hana_gpu_cost
    apply_placement_outcome
    # The hold folder keeps the token's release mark, so release the token first.
    local token_released=1
    if ! release_token; then
        token_released=0
        if (( EXIT_STATUS == 0 )); then EXIT_STATUS=1; fi
    fi
    finish_hold_wait "$release_status"
    if [[ "${ACTIVITY_ACTIVE}" -eq 1 ]]; then
        finish_activity "${status}"
    fi
    if [[ -n "${PLACEMENT_EPISODE:-}" && "$PLACEMENT_OUTCOME" != unresolved ]]; then
        verify_helper "$BUILDLOG_MEM_ADMIT_SCRIPT" cancel-placement --episode "$PLACEMENT_EPISODE" --pid "${PLACEMENT_OWNER_PID:-$$}" \
            --reason "verify ended" >/dev/null 2>&1 || true
    fi
    remove_step_record
    if [[ "${VERIFY_WAIT_FOLDER_CLOSED:-0}" == 1 && "$token_released" == 1 && -n "${VERIFY_WAIT_RECOVERY_FILE:-}" ]]; then
        rm -f -- "$VERIFY_WAIT_RECOVERY_FILE"
    fi
}

finish_exit_diagnostics() {
    [[ -n "$exit_diagnostics" ]] || return 0
    if [[ -s "$exit_diagnostics" && -n "${VERIFY_EXIT_STDERR_FD:-}" ]]; then
        # Forward diagnostics only after cleanup releases the token and lease.
        VERIFY_PY_HELPER=VERIFY_EXIT_DIAGNOSTIC "$PY" "$VERIFY_START_DIR/../lib/time_limit.py" 1 0 \
            cat -- "$exit_diagnostics" 2>/dev/null >&"$VERIFY_EXIT_STDERR_FD" || true
    fi
    rm -f -- "$exit_diagnostics" || true
}

# A failed step returns from run() with the status it recorded, and errexit
# stops verify.sh at that return. Any other failed command that is not an
# exit is an unexpected stop, such as a failed helper. It gives no verdict:
# report it with its function and command, and keep its run log as
# stopped.log in the cache folder. Each stop replaces the older log, and
# finish_run sees no run log to record. Known limit: a caller can handle a
# step failure, and then a different return can stop with the same status.
# That return reads as a step failure.
report_stop() {
    local command=$1 caller=$2 kept=""
    case "$command" in
        exit|"exit "*) return 0 ;;
        return|"return "*) [[ "$EXIT_STATUS" != "$LAST_STEP_STATUS" ]] || return 0 ;;
    esac
    if [[ -n "$RUN_LOG" ]]; then
        if [[ -n "$CACHE_DIR" ]] && mv -f -- "$RUN_LOG" "$CACHE_DIR/stopped.log"; then
            kept="; run log kept: $CACHE_DIR/stopped.log"
        else
            rm -f -- "$RUN_LOG"
        fi
        RUN_LOG=""
    fi
    printf 'verify.sh: stopped by a failed command (status %s) in %s: %s%s\n' "$EXIT_STATUS" "$caller" "$command" "$kept" >&2
}

# EXIT alone would report success for a failed cargo run, so branch on the
# status the trap receives; a lint failure record keeps it. $2 is the command
# that ended the shell. An untrapped fatal signal, such as SIGPIPE after a
# hold stop ends the run-log readers, runs this trap with the status of the
# last command, often 0. Only an exit command completes a run, so any other
# command records the run as interrupted (status 128: the signal is
# unknown here) and writes no pass. A failed step reaches this trap as an
# exit or as the return of run(); report_stop handles every other failed
# command. Cleanup is best effort: errexit is off, so one failed cleanup
# command does not end the trap with its status.
verify_exit() {
    exec 2>/dev/null
    exec 2>>"${exit_diagnostics:-/dev/null}" || true
    EXIT_STATUS=$1
    set +e
    if [[ -n "${VERIFY_SESSION_TEMP_FD:-}" ]]; then
        trap '' INT TERM HUP
        stop_verify_step TERM
    fi
    local outcome=error
    if (( EXIT_STATUS == 0 )) && [[ "$2" != exit && "$2" != "exit "* ]]; then
        EXIT_STATUS=128
        outcome=interrupted
    fi
    if [[ -n "${LINT_START_COMMIT:-}" ]]; then judge_lint_commit; fi
    if [[ "$outcome" == interrupted ]]; then
        interrupt_hold_wait >&2
        verify_cleanup interrupted >&2
        finish_verify_run "$EXIT_STATUS" >&2
        printf 'verify.sh: interrupted before %s completed (status %s).\n' "$CMD" "$EXIT_STATUS" >&2
    else
        if (( EXIT_STATUS == 0 )); then outcome=completed; else report_stop "$2" "${FUNCNAME[1]:-main}"; fi
        local exit_output=""
        # Keep result messages on stdout and release resources before writing to the pipe.
        exit_output="$(mktemp "$LINT_TEMP_PARENT/verify-result.$$.XXXXXX" 2>/dev/null)" || exit_output=""
        [[ -n "$exit_output" ]] && {
            verify_cleanup "$outcome"
            finish_verify_run "$EXIT_STATUS"
            :
        } >>"$exit_output" || {
            verify_cleanup "$outcome"
            finish_verify_run "$EXIT_STATUS"
        }
        # Cleanup is complete. Keep its status if a signal arrives during replay.
        trap ':' INT TERM HUP
        if [[ -n "$exit_output" ]]; then
            if [[ -s "$exit_output" ]]; then
                VERIFY_PY_HELPER=VERIFY_EXIT_DIAGNOSTIC "$PY" "$VERIFY_START_DIR/../lib/time_limit.py" 1 0 \
                    cat -- "$exit_output" 2>/dev/null || true
            fi
            rm -f -- "$exit_output" || true
        fi
    fi
    finish_exit_diagnostics
    trap '' INT TERM HUP
    close_verify_session_temp
    # The replay, the diagnostics and the temp removal run the pinned Python, so the copy goes last.
    finish_verify_script_pin 2>&"${VERIFY_EXIT_STDERR_FD:-2}"
    exit "$EXIT_STATUS"
}
# The hold folder is removed during cleanup. Keep diagnostics in the run's temp folder.
exit_diagnostics="$(mktemp "$LINT_TEMP_PARENT/verify-exit.$$.XXXXXX" 2>/dev/null)" || exit_diagnostics=""
trap 'verify_exit "$?" "$BASH_COMMAND"' EXIT
stop_verify_step() {
    local latest_job=${!:-} step_pid=$RUN_STEP_PID
    if [[ -z "$step_pid" && -n "${step_ready_fd:-}" ]]; then
        IFS= read -r -u "$step_ready_fd" step_pid || true
    fi
    if [[ -z "$step_pid" && "${RUN_STEP_LAUNCHING:-0}" == 1 && "$latest_job" != "$RUN_STEP_PREVIOUS_JOB" ]]; then
        step_pid=$latest_job
    fi
    if [[ -n "$step_pid" ]]; then
        "${STEP_RECORD_SCRIPT%/*}/../lib/py" "${STEP_RECORD_SCRIPT%/*}/../lib/process_group.py" "$step_pid" "$1" 2>/dev/null || { [[ $? == 3 ]] || printf 'verify.sh: process group helper failed for pid %s\n' "$step_pid" >&2; }
        release_token || true
        wait_for_verify_child "${RUN_STEP_SUPERVISOR_PID:-$step_pid}" 2>/dev/null || true
        # Cleanup goes on after a failed group wait. The exit status reports the failure.
        wait_for_verify_step_group "$step_pid" || EXIT_STATUS=$?
        RUN_STEP_PID=""
    fi
}

verify_interrupted() {
    exec 2>/dev/null
    exec 2>>"${exit_diagnostics:-/dev/null}" || true
    trap - EXIT
    # Ignore repeated signals until cleanup removes this call's records.
    trap '' INT TERM HUP
    EXIT_STATUS=$((128 + $1))
    finish_verify_temp_allocation
    # interrupt_hold_wait stops a placement request before it starts a new helper.
    [[ "${PLACEMENT_CLIENT_ACTIVE:-0}" == 1 ]] || restart_verify_helper
    interrupt_hold_wait >&2
    stop_verify_step "$1"
    verify_cleanup interrupted >&2
    if [[ -n "${LINT_START_COMMIT:-}" ]]; then judge_lint_commit; fi
    finish_verify_run "$EXIT_STATUS" >&2
    finish_exit_diagnostics
    stop_interrupted_run_log
    close_verify_session_temp
    finish_verify_script_pin 2>&"${VERIFY_EXIT_STDERR_FD:-2}"
    if [[ "${TOKEN_WAIT_INTERRUPTED:-0}" == 1 ]]; then
        trap - INT TERM HUP
        kill -s "$1" "${BASHPID:-$$}"
    fi
    exit "$EXIT_STATUS"
}
trap 'verify_interrupted 2' INT
trap 'verify_interrupted 15' TERM
trap 'verify_interrupted 1' HUP
if [[ -n "${COPIES_RUN_PID:-}" ]]; then
    (
        [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
        exec "$PY" "$STEP_COPIES_SCRIPT" watch-owner --pid "$COPIES_RUN_PID" --verify-pid "$$"
    ) &
    COPY_RUN_WATCH_PID=$!
fi

# In a repository that cargo-berth configures, mend, clippy --fix, fmt and taplo
# write a private copy of the worktree, never the worktree. A rewrite in place
# can write a path that another reservation holds; berth records that as an
# incursion. return-copy writes back only the paths that this worktree holds.
# Each other fixed path keeps its findings in the worktree, so return-copy
# names it with its fix diff and fails the pass (fix_return.py). Other
# repositories fix in place.
if [[ "$CMD" == lint ]]; then
lint_copy_begin() {
    lint_copy_drop
    [[ "${LINT_COPY_MODE:-}" != in-place ]] || return 0
    local answer manifest
    load_metadata
    LINT_COPY_REPO="$(git rev-parse --show-toplevel)" || exit 2
    answer="$(verify_helper --stdin "$FIX_RETURN_SCRIPT" copy \
        --repo-root "$LINT_COPY_REPO" --owner "$$" < "$GATE_METADATA_FILE")" || exit 2
    if [[ "$answer" == in-place ]]; then
        LINT_COPY_MODE=in-place
        return 0
    fi
    LINT_COPY_MODE=copy
    {
        read -r _
        read -r LINT_COPY_DIR
        read -r LINT_COPY_TREE
        read -r manifest
        read -r LINT_COPY_TARGET
        read -r LINT_COPY_ALLOCATION
        read -r LINT_COPY_IDENTITY || true
    } <<< "$answer"
    LINT_COPY_ARGS=(--manifest-path "$manifest")
}

# Run one rewrite command: on the copy when a copy pass is open, otherwise in place.
# The copy uses the worktree's cargo target folder, so the dependencies stay built.
lint_rewrite() {
    if [[ -z "${LINT_COPY_DIR:-}" ]]; then
        "$@"
        return
    fi
    local VERIFY_STEP_RESTORE=${VERIFY_STEP_RESTORE:-}
    if [[ -n "${VERIFY_STEP_CONTINUATION:-}" ]]; then
        if [[ -v CARGO_TARGET_DIR ]]; then
            VERIFY_STEP_RESTORE+=$'\n'$(declare -p CARGO_TARGET_DIR)
        else
            VERIFY_STEP_RESTORE+=$'\n''unset CARGO_TARGET_DIR'
        fi
    fi
    local CARGO_TARGET_DIR="$LINT_COPY_TARGET"
    export CARGO_TARGET_DIR
    "$@" "${LINT_COPY_ARGS[@]}"
}

# Write the held changes into the worktree and close the lint copy.
# A fixed path that is not written fails the pass.
lint_copy_return() {
    [[ -n "${LINT_COPY_DIR:-}" ]] || return 0
    local folder="$LINT_COPY_DIR" allocation_id="$LINT_COPY_ALLOCATION" status
    local -a identity=()
    if [[ -n "$LINT_COPY_IDENTITY" ]]; then identity=(--copy-identity "$LINT_COPY_IDENTITY"); fi
    LINT_COPY_DIR="" LINT_COPY_TREE="" LINT_COPY_ALLOCATION="" LINT_COPY_IDENTITY=""
    LINT_COPY_ARGS=()
    verify_helper "$FIX_RETURN_SCRIPT" return-copy \
        --repo-root "$LINT_COPY_REPO" --folder "$folder" --allocation-id "$allocation_id" "${identity[@]}" || {
        status=$?
        LINT_FIX_INCOMPLETE=1
        return "$status"
    }
}
fi

lint_copy_drop() {
    [[ -n "${LINT_COPY_DIR:-}" ]] || return 0
    local folder="$LINT_COPY_DIR"
    local -a identity=()
    if [[ -n "$LINT_COPY_IDENTITY" ]]; then
        identity=(--allocation-id "$LINT_COPY_ALLOCATION" --copy-identity "$LINT_COPY_IDENTITY")
    fi
    LINT_COPY_DIR="" LINT_COPY_TREE="" LINT_COPY_ALLOCATION="" LINT_COPY_IDENTITY=""
    LINT_COPY_ARGS=()
    verify_helper "$FIX_RETURN_SCRIPT" drop-copy --repo-root "$LINT_COPY_REPO" --folder "$folder" "${identity[@]}" || true
}

# The clippy fix loop stops when its tree stops changing: the copy or the worktree.
if [[ "$CMD" == lint ]]; then
lint_fix_tree_key() {
    if [[ -z "${LINT_COPY_DIR:-}" ]]; then
        tree_key --tree-content
        return
    fi
    (cd "$LINT_COPY_TREE" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum) 2>/dev/null || true
}

# Each machine compiles only its own cfg code, so a clippy failure is cleared
# only by a pass on the machine that found it.
invoke_judging_clippy() {
    finish_resumed_lint_judging_clippy() {
        local status=0
        lint_judging_clippy_status "$1" || status=$?
        "$VERIFY_LINT_JUDGMENT_CONTINUATION" "$status"
    }

    lint_judging_clippy_status() {
        local status=$1
        if (( status == 0 )) && [[ -n "$LINT_HELD_CLIPPY_TARGET" && "${BUILDLOG_TARGET:-}" != "$LINT_HELD_CLIPPY_TARGET" \
                && "${STEP_PASSED_MAC_TARGET:-}" != "$LINT_HELD_CLIPPY_TARGET" ]]; then
            printf 'verify.sh: clippy failed on %s, but the next clippy ran on %s; the lint fails.\n' \
                "$LINT_HELD_CLIPPY_TARGET" "${BUILDLOG_TARGET:-an unknown machine}" >&2
            return 1
        fi
        return "$status"
    }
    local VERIFY_LINT_JUDGMENT_CONTINUATION=${VERIFY_STEP_CONTINUATION:-}
    local VERIFY_STEP_CONTINUATION=""
    local VERIFY_STEP_RESTORE=${VERIFY_STEP_RESTORE:-}
    if [[ -n "$VERIFY_LINT_JUDGMENT_CONTINUATION" ]]; then
        VERIFY_STEP_CONTINUATION=finish_resumed_lint_judging_clippy
        VERIFY_STEP_RESTORE+=$'\n'$(declare -p LOCAL_ONLY LOCAL_REASON LOCAL_FACT STEP_FORCE_MAC 2>/dev/null || true)
    fi
    local LOCAL_ONLY=${LOCAL_ONLY:-0} LOCAL_REASON=${LOCAL_REASON:-} LOCAL_FACT=${LOCAL_FACT:-}
    local STEP_FORCE_MAC=${STEP_FORCE_MAC:-0} status=0
    case "$LINT_HELD_CLIPPY_TARGET" in
        # A Linux machine compiles the Linux cfg code that clippy failed on.
        natedev) LOCAL_FACT=linux-only STEP_FORCE_MAC=0 ;;
        mac) STEP_FORCE_MAC=1 ;;
    esac
    invoke_clippy "$@" || status=$?
    lint_judging_clippy_status "$status"
}


run_lint_judgment() {
    finish_first_lint_judgment() {
        local status=$1 repair=0
        if [[ -f "${HOLD_WAIT_DIR:-/nonexistent}/lint-held" ]]; then HOLD_LINT=1; fi
        if [[ "${LINT_NATEDEV_FOLLOWUP_STATUS:-0}" == 0 ]] && first_judgment_permits_repair "$status" "$CLIPPY_LOG"; then
            repair=1
        fi
        rm -f "$CLIPPY_LOG"
        unset CLIPPY_LOG
        finish_tree_watch
        if (( repair == 0 )); then
            finish_lint_judgment "$status"
            return
        fi
        # Read the policy again for each repair cycle.
        local LINT_CLIPPY_FIX_LIMIT LINT_CLIPPY_FIX_PASS=1 LINT_CLIPPY_TREE_BEFORE
        LINT_CLIPPY_FIX_LIMIT="$(_lint_config_raw clippy_fix_pass_limit)"
        if [[ ! "$LINT_CLIPPY_FIX_LIMIT" =~ ^[1-9][0-9]{0,3}$ ]]; then
            [[ -z "$LINT_CLIPPY_FIX_LIMIT" ]] || echo "verify.sh: invalid clippy_fix_pass_limit=$LINT_CLIPPY_FIX_LIMIT; using 3." >&2
            LINT_CLIPPY_FIX_LIMIT=3
        fi
        lint_copy_begin
        LINT_CLIPPY_TREE_BEFORE="$(lint_fix_tree_key)"
        local LINT_SAVED_PLAN_FOLLOWUP=${VERIFY_PLAN_FOLLOWUP:-0}
        VERIFY_PLAN_FOLLOWUP=1
        run_clippy_repair_pass
    }

    run_clippy_repair_pass() {
        if (( HOLD_LINT == 0 )); then
            VERIFY_STEP_CONTINUATION=format_clippy_repair \
                lint_rewrite invoke_clippy_fix --workspace --all-targets --all-features --keep-going || true
            format_clippy_repair 0
        else
            judge_clippy_repair
        fi
    }

    format_clippy_repair() {
        local status=0
        VERIFY_STEP_CONTINUATION=finish_clippy_repair_pass lint_rewrite fmt_cargo "${FMT_SCOPE[@]}" || status=$?
        finish_clippy_repair_pass "$status"
    }

    finish_clippy_repair_pass() {
        (( $1 == 0 )) || exit "$1"
        local after
        after="$(lint_fix_tree_key)"
        if [[ -n "$LINT_CLIPPY_TREE_BEFORE" && "$LINT_CLIPPY_TREE_BEFORE" == "$after" ]]; then
            judge_clippy_repair
        elif (( LINT_CLIPPY_FIX_PASS == LINT_CLIPPY_FIX_LIMIT )); then
            CLIPPY_FIX_LIMIT_REACHED=1
            judge_clippy_repair
        else
            LINT_CLIPPY_TREE_BEFORE=$after
            LINT_CLIPPY_FIX_PASS=$((LINT_CLIPPY_FIX_PASS + 1))
            run_clippy_repair_pass
        fi
    }

    judge_clippy_repair() {
        VERIFY_PLAN_FOLLOWUP=$LINT_SAVED_PLAN_FOLLOWUP
        lint_copy_return || exit 1
        start_tree_watch
        local status=0
        VERIFY_STEP_CONTINUATION=finish_clippy_repair_judgment \
            invoke_judging_clippy --workspace --all-targets --all-features --keep-going || status=$?
        finish_clippy_repair_judgment "$status"
    }

    finish_clippy_repair_judgment() {
        finish_tree_watch
        finish_lint_judgment "$1"
    }

    finish_lint_judgment() {
        (( $1 == 0 )) || { LINT_WORKSPACE_FAILED=1; exit "$1"; }
        [[ -n "$PKG" ]] || echo 'style-lint: clippy passed'
    }
    if ! lint_config_enabled clippy; then
        invoke_clippy --workspace --all-targets --all-features
        return
    fi
    [[ -n "$PKG" ]] || echo 'style-lint: clippy start'
    start_tree_watch
    CLIPPY_LOG="$(mktemp "${TREE_WATCH_DIR:-$HOLD_WAIT_DIR}/clippy.XXXXXX")"
    local CLIPPY_DIAGNOSTICS_INCOMPLETE=0 status=0 judgment_followup=0
    local VERIFY_STEP_RESTORE=${VERIFY_STEP_RESTORE:-}
    VERIFY_STEP_RESTORE+=$'\n'$(declare -p VERIFY_PLAN_FOLLOWUP 2>/dev/null || printf 'unset VERIFY_PLAN_FOLLOWUP')
    if (( ${VERIFY_PLAN_REMAINING:-0} == 0 )); then judgment_followup=1; fi
    VERIFY_STEP_CONTINUATION=finish_first_lint_judgment VERIFY_PLAN_FOLLOWUP=$judgment_followup \
        invoke_judging_clippy --workspace --all-targets --all-features --keep-going || status=$?
    finish_first_lint_judgment "$status"
}


judge_formatted_mac_fix() {
    local VERIFY_COVERAGE_SOURCE_KEY VERIFY_COVERAGE_OWNS_WATCH
    # The earlier Mac failure supplies the reason for Mac placement.
    local STEP_FORCE_MAC=1 LINT_MAC_FIX=0
    start_coverage_watch "$1"
    lint_compile_judgment
}

lint_compile_judgment() {
    local status=0
    VERIFY_STEP_CONTINUATION=finish_formatted_coverage_mend \
        invoke_mend --workspace --fail-on-warn "${FEATURE_FLAGS[@]}" || status=$?
    finish_formatted_coverage_mend "$status"
}

finish_formatted_coverage_mend() {
    local LINT_FORMATTED_MEND_STATUS=$1 status=0
    VERIFY_STEP_CONTINUATION=finish_formatted_coverage_clippy \
        invoke_clippy --workspace --all-targets --all-features || status=$?
    finish_formatted_coverage_clippy "$status"
}

finish_formatted_coverage_clippy() {
    local status=$1
    if (( LINT_FORMATTED_MEND_STATUS != 0 )); then status=$LINT_FORMATTED_MEND_STATUS; fi
    finish_coverage_watch
    (( status == 0 )) || exit "$status"
    VERIFY_COVERAGE_SOURCE_KEY="" VERIFY_COVERAGE_OWNS_WATCH=0
    record_formatted_mac_fix
}

# The Mac runs mend --fix and then clippy on its copy in one run. offload.py
# returns fixes only if the worktree still matches the copied tree.
run_mac_lint_fix() {
    finish_mac_lint_fix() {
        STEP_FORCE_MAC=$LINT_HELD_FORCE_MAC
        LINT_MAC_FIX=0
        if [[ "$MAC_FIX_RESULT" == withheld ]]; then
            LINT_FIX_INCOMPLETE=1
            echo 'verify.sh: the Mac fix pass could not write every fix into the worktree; see above.' >&2
            exit 1
        fi
        if (( $1 != 0 )) || [[ "$STEP_RAN_ON_MAC" != 1 ||
                ( "$MAC_FIX_RESULT" != applied && "$MAC_FIX_RESULT" != none ) ]]; then
            LINT_FIX_INCOMPLETE=1
            finish_mac_fix || exit 2
            echo 'verify.sh: the Mac fix pass did not finish; natedev repairs the tree.'
            LINT_HELD_STATUS=1
            run_held_lint_clippy
            return
        fi
        local LINT_MAC_FIX_FOLLOWUP=0 status=0
        if needs_natedev_followup; then LINT_MAC_FIX_FOLLOWUP=1; fi
        lint_copy_begin
        VERIFY_STEP_CONTINUATION=finish_mac_lint_format lint_rewrite fmt_cargo --all || status=$?
        finish_mac_lint_format "$status"
    }

    finish_mac_lint_format() {
        (( $1 == 0 )) || exit "$1"
        lint_copy_return || exit 1
        if (( LINT_MAC_FIX_FOLLOWUP )); then
            local source
            source=$(current_coverage_source) || coverage_source_unavailable
            judge_formatted_mac_fix "$source"
            return
        fi
        record_formatted_mac_fix
    }

    record_formatted_mac_fix() {
        if [[ -n "${RUN_LOG}" ]]; then set_verdict_keys; fi
        echo 'verify.sh: the Mac fix pass passed; the worktree has its files.'
        finish_held_lint
    }

    local STEP_FORCE_MAC=1 LINT_MAC_FIX=1 status=0
    MAC_FIX_RESULT=""
    echo 'verify.sh: mend found findings on the Mac; running the fix pass there.'
    VERIFY_STEP_CONTINUATION=finish_mac_lint_fix invoke_mend --workspace --fix --fail-on-warn "${FEATURE_FLAGS[@]}" || status=$?
    finish_mac_lint_fix "$status"
}

# A held natedev sends the judgment to the Mac; the queue proves the macOS need from the hold (List 2602).
run_lint_held_sequence() {
    finish_held_lint() {
        STEP_FORCE_MAC=$LINT_HELD_PREVIOUS_FORCE_MAC
        lint_status=$LINT_HELD_STATUS
        if [[ -n "$LINT_HELD_CONTINUATION" ]]; then "$LINT_HELD_CONTINUATION" "$LINT_HELD_STATUS"; fi
    }

    finish_held_lint_format() {
        (( $1 == 0 )) || exit "$1"
        local status=0
        VERIFY_STEP_CONTINUATION=finish_held_lint_taplo workspace_taplo || status=$?
        finish_held_lint_taplo "$status"
    }

    finish_held_lint_taplo() {
        (( $1 == 0 )) || { LINT_WORKSPACE_FAILED=1; exit "$1"; }
        lint_copy_return || exit 1
        local status=0
        VERIFY_STEP_CONTINUATION=finish_held_lint_toml_check workspace_taplo --check || status=$?
        finish_held_lint_toml_check "$status"
    }

    finish_held_lint_toml_check() {
        (( $1 == 0 )) || { LINT_WORKSPACE_FAILED=1; exit "$1"; }
        if lint_config_enabled mend; then
            local status=0
            LAST_TARGET_OUTCOME=""
            VERIFY_STEP_CONTINUATION=finish_held_lint_mend \
                invoke_mend --workspace --fail-on-warn "${FEATURE_FLAGS[@]}" || status=$?
            finish_held_lint_mend "$status"
        else
            run_held_lint_clippy
        fi
    }

    finish_held_lint_mend() {
        if [[ "${LINT_NATEDEV_FOLLOWUP_STATUS:-0}" != 0 ]]; then exit "$LINT_NATEDEV_FOLLOWUP_STATUS"; fi
        if [[ "${LINT_MEMORY_JUDGMENT:-0}" == 1 && "$1" == "$LINT_LEFT_QUEUE_STATUS" ]]; then
            LINT_MEMORY_JUDGMENT=0
            LINT_HELD_STATUS=1
            finish_held_lint
            return
        fi
        LINT_MEMORY_JUDGMENT=0
        if (( $1 != 0 )); then
            if [[ "$LAST_TARGET_OUTCOME" == failed ]]; then
                run_mac_lint_fix
                return
            fi
            LINT_HELD_STATUS=1
        fi
        run_held_lint_clippy
    }

    run_held_lint_clippy() {
        if lint_config_enabled clippy; then
            local status=0
            LAST_TARGET_OUTCOME=""
            start_tree_watch
            VERIFY_STEP_CONTINUATION=finish_held_lint_clippy \
                invoke_judging_clippy --workspace --all-targets --all-features || status=$?
            finish_held_lint_clippy "$status"
        else
            finish_held_lint
        fi
    }

    finish_held_lint_clippy() {
        if (( $1 != 0 )); then
            # A refused clippy did not run, so the usual lint judges the tree.
            if [[ "${LAST_TARGET_OUTCOME:-}" != refused ]]; then
                if (( LINT_HELD_STATUS == 0 )); then LINT_HELD_CLIPPY_FAILED=1; fi
                [[ -n "$LINT_HELD_CLIPPY_TARGET" ]] || LINT_HELD_CLIPPY_TARGET=${BUILDLOG_TARGET:-unknown}
            fi
            LINT_HELD_STATUS=1
        fi
        finish_tree_watch
        if [[ "${LINT_NATEDEV_FOLLOWUP_STATUS:-0}" != 0 ]]; then exit "$LINT_NATEDEV_FOLLOWUP_STATUS"; fi
        finish_held_lint
    }

    local LINT_HELD_PREVIOUS_FORCE_MAC=${STEP_FORCE_MAC:-0}
    local LINT_HELD_FORCE_MAC=${1:-0} LINT_HELD_CONTINUATION=${2:-} LINT_HELD_STATUS=0
    local STEP_FORCE_MAC=$LINT_HELD_FORCE_MAC status=0
    LINT_HELD_CLIPPY_FAILED=0
    lint_copy_begin
    VERIFY_STEP_CONTINUATION=finish_held_lint_format lint_rewrite fmt_cargo --all || status=$?
    finish_held_lint_format "$status"
}

run_lint_sequence() {
    run_lint_check() {
        local status=0 LINT_CHECK_STATUS=0
        if lint_config_enabled mend; then
            echo 'style-lint: mend start'
            VERIFY_STEP_CONTINUATION=finish_lint_check_mend \
                invoke_mend --workspace --fail-on-warn "${FEATURE_FLAGS[@]}" || status=$?
        else
            lint_config_skip_notice mend 'cargo mend --all-targets --workspace --fail-on-warn'
            lint_check_fmt
        fi
        finish_lint_check_mend "$status"
    }

    finish_lint_check_mend() {
        if (( $1 == 0 )); then
            echo 'style-lint: mend passed'
        else
            LINT_CHECK_STATUS=1
        fi
        lint_check_fmt
    }

    lint_check_fmt() {
        local status=0
        if lint_config_enabled fmt; then
            echo 'style-lint: rustfmt start'
            VERIFY_STEP_CONTINUATION=finish_lint_check_fmt fmt_cargo --all --check || status=$?
        else
            lint_config_skip_notice fmt 'cargo +nightly fmt --all --check'
            lint_check_taplo
        fi
        finish_lint_check_fmt "$status"
    }

    finish_lint_check_fmt() {
        if (( $1 == 0 )); then
            echo 'style-lint: rustfmt passed'
        else
            LINT_CHECK_STATUS=1
        fi
        lint_check_taplo
    }

    lint_check_taplo() {
        local status=0
        load_metadata
        VERIFY_STEP_CONTINUATION=finish_lint_check_taplo workspace_taplo --check || status=$?
        finish_lint_check_taplo "$status"
    }

    finish_lint_check_taplo() {
        if (( $1 != 0 )); then LINT_CHECK_STATUS=1; fi
        local status=0
        if lint_config_enabled clippy; then
            echo 'style-lint: clippy start'
            start_tree_watch
            VERIFY_STEP_CONTINUATION=finish_lint_check_clippy \
                invoke_clippy --workspace --all-targets --all-features || status=$?
            finish_lint_check_clippy "$status"
        else
            lint_config_skip_notice clippy 'cargo clippy --workspace --all-targets --all-features'
        fi
        exit "$LINT_CHECK_STATUS"
    }

    finish_lint_check_clippy() {
        if (( $1 == 0 )); then
            echo 'style-lint: clippy passed'
        else
            LINT_CHECK_STATUS=1
        fi
        finish_tree_watch
        exit "$LINT_CHECK_STATUS"
    }

    run_lint_mend() {
        local status=0
        VERIFY_STEP_CONTINUATION=finish_lint_mend lint_rewrite invoke_mend --workspace --fix --fail-on-warn "${FEATURE_FLAGS[@]}" || status=$?
        finish_lint_mend "$status"
    }

    finish_lint_mend() {
        local status=$1
        LINT_MEND_WAIT=0
        if (( status != 0 && status == LINT_LEFT_QUEUE_STATUS )); then
            lint_copy_drop
            local force_mac=1
            if [[ "$LINT_MEMORY_JUDGMENT" == 1 ]]; then force_mac=0; fi
            run_lint_held_sequence "$force_mac" finish_held_lint_after_mend
            return
        fi
        if (( status == 137 || status == 125 )); then
            rm -f "$MEND_LOG"
            exit "$status"
        fi
        if (( status != 0 )); then
            # Mend uses status 2 for warnings and some errors. Check the summary before returning edits.
            if grep -qiE 'rolled back|revert' "$MEND_LOG"; then
                echo "verify.sh: cargo mend --fix rolled its rewrites back; stop and keep the tree for inspection" >&2
            elif (( status == 2 )) && grep -qE '[[:blank:]][1-9][0-9]* mend warnings?([[:blank:]]|$)' "$MEND_LOG"; then
                echo 'verify.sh: cargo mend left warnings with no automatic fix. See the output above.' >&2
                lint_copy_return || true
            else
                echo "verify.sh: cargo mend --fix failed; see the output above" >&2
            fi
            rm -f "$MEND_LOG"
            LINT_WORKSPACE_FAILED=1
            exit 1
        fi
        rm -f "$MEND_LOG"
        MEND_LOG=""
        lint_copy_return || exit 1
        [[ -n "$PKG" ]] || echo 'style-lint: mend passed'
        format_lint_tree
    }

    finish_held_lint_after_mend() {
        if (( $1 == 0 )); then
            rm -f "$MEND_LOG"
            exit 0
        fi
        if [[ "$LINT_HELD_CLIPPY_FAILED" == 1 ]]; then
            rm -f "$MEND_LOG" "$HOLD_WAIT_DIR/lint-held"
            LINT_WORKSPACE_FAILED=1
            exit "$1"
        fi
        HOLD_LINT=0
        rm -f "$HOLD_WAIT_DIR/lint-held"
        lint_copy_begin
        run_lint_mend
    }

    format_lint_tree() {
        # fmt compiles nothing, so it stays on the phase's own work: this
        # package and every member that differs from HEAD once mend has run.
        # So a package lint record cannot answer the workspace (cache_lookup).
        if [[ -z "$PKG" ]]; then
            FMT_SCOPE=(--all)
        else
            FMT_SCOPE=(-p "$PKG")
            FMT_MEMBERS="$(read_metadata \
            | VERIFY_PY_HELPER=CHANGED_MEMBERS_PY "$PY" -c "$CHANGED_MEMBERS_PY")"
            while IFS= read -r member; do
                if [[ -n "$member" && "$member" != "$PKG" ]]; then
                    FMT_SCOPE+=(-p "$member")
                fi
            done <<< "$FMT_MEMBERS"
        fi
        if [[ -z "$PKG" ]] && lint_config_enabled fmt; then
            echo 'style-lint: rustfmt start'
        fi
        lint_copy_begin
        local status=0
        VERIFY_STEP_CONTINUATION=finish_lint_format lint_rewrite fmt_cargo "${FMT_SCOPE[@]}" || status=$?
        finish_lint_format "$status"
    }

    finish_lint_format() {
        (( $1 == 0 )) || exit "$1"
        lint_copy_return || exit 1
        if [[ -z "$PKG" ]] && lint_config_enabled fmt; then
            echo 'style-lint: rustfmt passed'
        fi
        # Record the tree Taplo reads; clippy fix and fmt update the key below.
        if [[ -n "${RUN_LOG}" ]]; then
            set_verdict_keys
        fi
        # Taplo checks the repository with its top-level config, as CI does.
        load_metadata
        local status=0
        VERIFY_STEP_CONTINUATION=finish_lint_taplo_check workspace_taplo --check || status=$?
        finish_lint_taplo_check "$status"
    }

    finish_lint_taplo_check() {
        if (( $1 == 101 )); then
            if [[ "$(uname)" == Darwin ]]; then
                echo "verify.sh: taplo panicked; the macOS sandbox does this. Re-run the same command with the sandbox disabled." >&2
                exit 3
            fi
            echo "verify.sh: taplo panicked; this is a tooling failure." >&2
            exit 2
        fi
        (( $1 == 0 )) || { LINT_WORKSPACE_FAILED=1; exit "$1"; }
        run_lint_judgment
    }

    finish_initial_held_lint() {
        exit "$1"
    }

    if [[ "$HOLD_LINT" == 1 ]]; then
        run_lint_held_sequence 0 finish_initial_held_lint
        exit "$lint_status"
    fi
    if (( CHECK_LINT )); then
        run_lint_check
    fi
    if lint_config_enabled mend; then
        [[ -n "$PKG" ]] || echo 'style-lint: mend start'
        MEND_LOG="$(mktemp "$HOLD_WAIT_DIR/mend.XXXXXX")"
        local LINT_MEND_WAIT=1 LINT_MEMORY_JUDGMENT=0 LINT_MEMORY_WAIT_FILE="" LINT_REPAIR_PENDING_GRANT=0
        lint_copy_begin
        run_lint_mend
    else
        lint_config_skip_notice mend "cargo mend --all-targets --workspace --fix --fail-on-warn"
        format_lint_tree
    fi
}


fi

finish_verify_status() {
    return "$1"
}

finish_verify_build() {
    (( $1 == 0 )) || return "$1"
    print_built_binaries
}

finish_verify_test() {
    local status=0
    finish_local_test "$1" || status=$?
    finish_tree_watch
    return "$status"
}

finish_verify_doc() {
    (( $1 == 0 )) || return "$1"
    if [[ "${BUILDLOG_PREPARED_COPY:-}" == "$DOC_REPO_TOP" ]] &&
            ! prepared_copy_matches_index "$DOC_REPO_TOP" "$DOC_TREE" 2>/dev/null; then
        printf '%s\n' 'verify.sh: the prepared copy changed during the build. No doc pass was recorded.' >&2
        exit "$TREE_CHANGED_STATUS"
    fi
    doc_record
}

finish_verify_final_check() {
    (( $1 == 0 )) || return "$1"
    FINAL_TEST_SELECTION=(--workspace --tests)
    TEST_FILTER="${VERIFY_PACKAGE:+package($VERIFY_PACKAGE)}"
    if [[ -n "$GPU_TEST_MODE" ]]; then
        TEST_FILTER="${TEST_FILTER:+$TEST_FILTER & }$GPU_TEST_SELECTION"
    fi
    if [[ -n "$TEST_FILTER" ]]; then FINAL_TEST_SELECTION+=(-E "$TEST_FILTER"); fi
    VERIFY_TEST_ENV_NAMES=""
    for VERIFY_ENV_ENTRY in ${VERIFY_TEST_ENVIRONMENT[@]+"${VERIFY_TEST_ENVIRONMENT[@]}"}; do
        export "$VERIFY_ENV_ENTRY"
        VERIFY_TEST_ENV_NAMES+="${VERIFY_TEST_ENV_NAMES:+ }${VERIFY_ENV_ENTRY%%=*}"
    done
    export VERIFY_TEST_ENV_NAMES
    NEXTEST_ARGS=("${FINAL_TEST_SELECTION[@]}" "${FEATURE_FLAGS[@]}")
    if [[ -n "$GPU_TEST_MODE" ]]; then NEXTEST_ARGS+=(--no-tests=warn); fi
    if [[ "$PINNED_TARGET" == hana-gpu ]]; then
        VERIFY_STEP_CONTINUATION=finish_local_test run_local_test
    else
        VERIFY_STEP_CONTINUATION=finish_verify_status run_nextest "${NEXTEST_ARGS[@]}"
    fi
}

case "$CMD" in
    check)
        PKG="$VERIFY_PACKAGE"
        parse_check_arguments prepare "$@"
        require_member "$PKG"
        VERIFY_STEP_CONTINUATION=finish_verify_status run cargo check --workspace --all-targets "${KEEP_GOING[@]}" "${FEATURE_FLAGS[@]}"
        ;;
    build)
        PKG="$VERIFY_PACKAGE"
        require_member "$PKG"
        take_build_args "$@"
        VERIFY_STEP_CONTINUATION=finish_verify_build run cargo build --workspace "${BUILD_ARGS[@]}"
        finish_verify_build 0
        ;;
    test)
        start_tree_watch
        test_status=0
        VERIFY_STEP_CONTINUATION=finish_verify_test run_local_test || test_status=$?
        finish_tree_watch
        exit "$test_status"
        ;;
    lint)
        PKG="$VERIFY_PACKAGE"
        parse_lint_arguments "$@"
        if [[ -n "$PKG" ]]; then require_member "$PKG"; fi
        require_taplo
        # A writer can change files during the waits before this point.
        start_lint_commit
        finish_mac_fix || exit 2
        run_lint_sequence
        ;;
    doc)
        DOC_FEATURE_FLAGS=()
        DOC_FEATURES=""
        take_features validate "$@"
        if [[ -n "$REQUESTED_FEATURES" ]]; then
            DOC_FEATURES="$(qualify_features "$VERIFY_PACKAGE" "$REQUESTED_FEATURES")"
        fi
        DOC_FEATURES="$(qualify_features "$VERIFY_PACKAGE" "$(merge_dev_features "$DOC_FEATURES")")"
        if [[ -n "$VERIFY_PACKAGE" ]]; then require_member "$VERIFY_PACKAGE"; fi
        if [[ -n "$DOC_FEATURES" ]]; then
            DOC_FEATURE_FLAGS=(--features "$DOC_FEATURES")
        fi
        DOC_REPO_TOP="$(git rev-parse --show-toplevel)"
        # Cargo resolves its configured target at the original repo, never at
        # the isolated source checkout. Relative env overrides use that top.
        if [[ -z "${CARGO_TARGET_DIR:-}" ]]; then
            load_metadata
            CARGO_TARGET_DIR="$TARGET_DIRECTORY"
        fi
        CARGO_TARGET_DIR="$(verify_helper "$VERIFY_START_DIR/doc_step.py" target-path "$DOC_REPO_TOP" "$CARGO_TARGET_DIR")"
        export CARGO_TARGET_DIR
        DOC_COPY_LEASE_FD=""
        DOC_SOURCE_KEY=""
        if [[ -z "${BUILDLOG_FIRST_STEP_REQUEST:-}" ]]; then
            DOC_SOURCE=$(doc_tree source)
            read -r DOC_TREE DOC_SOURCE_KEY <<< "$DOC_SOURCE"
        fi
        if ! lint_config_enabled doc; then
            echo 'verify.sh: the phase rustdoc check cannot be switched off; ignoring doc=off.'
        fi
        VERIFY_STEP_CONTINUATION=finish_verify_doc LINT_CONFIG_FORCE=1 invoke_doc --workspace "${DOC_FEATURE_FLAGS[@]}"
        finish_verify_doc 0
        ;;
    example)
        PKG="$VERIFY_PACKAGE"
        NAME="$EXAMPLE_NAME"
        require_member "$PKG"
        EXAMPLE_SELECTION=(--examples)
        if [[ -n "$PKG" ]]; then EXAMPLE_SELECTION+=(-p "$PKG"); else EXAMPLE_SELECTION+=(--workspace); fi
        FEATURES=""
        if [[ -n "$NAME" ]]; then
            EXAMPLE_SELECTION=(--workspace --example "$NAME")
            FEATURES="$(example_features "$PKG" "$NAME")"
        fi
        if [[ -n "$FEATURES" ]]; then
            VERIFY_STEP_CONTINUATION=finish_verify_status invoke_clippy "${EXAMPLE_SELECTION[@]}" --features "$(qualify_features "$PKG" "$FEATURES")"
        else
            VERIFY_STEP_CONTINUATION=finish_verify_status invoke_clippy "${EXAMPLE_SELECTION[@]}"
        fi
        ;;
    final)
        if [[ -n "$PINNED_TARGET" || "$MAC_ONLY" == 1 || "$LOCAL_ONLY" == 1 ]]; then
            (
                [[ -z "${VERIFY_EXIT_STDERR_FD:-}" ]] || close_verify_exit_stderr
                VERIFY_PY_HELPER=FINAL_CLEAN_TREE_PY exec "$PY" -c '
from pathlib import Path
import sys
with open(Path(sys.argv[1]).resolve().parent / "lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.direct.final_pass import clean_tree
clean_tree()
' "${FINAL_PASS_SCRIPT%/*}"
            ) || exit 2
        fi
        [[ $# -eq 0 ]] || { command_help final >&2; exit 2; }
        FINAL_FEATURES="$(merge_dev_features "")"
        if [[ -n "$VERIFY_PACKAGE" ]]; then require_member "$VERIFY_PACKAGE"; fi
        if [[ -n "$FINAL_FEATURES" ]]; then
            FEATURE_FLAGS=(--features "$FINAL_FEATURES")
        fi
        VERIFY_STEP_CONTINUATION=finish_verify_final_check run cargo check --workspace --all-targets "${FEATURE_FLAGS[@]}"
        finish_verify_final_check 0
        ;;
    *)
        usage
        exit 2
        ;;
esac
# The EXIT trap counts only an exit command as a finished run.
exit

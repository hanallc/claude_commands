"""Shell stand-ins keep argument records without starting Python per command."""

from dataclasses import dataclass
import shlex
from pathlib import Path

from scripts.lib.checkout_test_support import SOURCE, fixture_shim_source, python_tool_source
from scripts.lib.python_startup.sitecustomize import startup_pythonpath


JSON_SHELL = r'''
json_string() {
    local value=$1
    value=${value//\\/\\\\}
    value=${value//\"/\\\"}
    value=${value//$'\n'/\\n}
    value=${value//$'\r'/\\r}
    value=${value//$'\t'/\\t}
    value=${value//$'\b'/\\b}
    value=${value//$'\f'/\\f}
    printf -v "$2" '"%s"' "$value"
}
format_json_args() {
    local separator='' argument quoted
    arguments_json='['
    for argument in "$@"; do
        json_string "$argument" quoted
        arguments_json+=$separator$quoted
        separator=,
    done
    arguments_json+=']'
}
json_args() {
    local arguments_json
    format_json_args "$@"
    printf '%s' "$arguments_json"
}
format_command() {
    local command_json arguments_json
    json_string "${0##*/}" command_json
    format_json_args "$@"
    printf -v event '{"command":%s,"args":%s' "$command_json" "$arguments_json"
}
record_command() {
    local event
    format_command "$@"
    printf '%s' "$event"
}
'''


def write_shell(path: Path, source: str) -> None:
    """Bash builtins handle JSON escaping and timed FIFO reads on Linux and macOS."""
    _ = path.write_text("#!/bin/bash\n" + JSON_SHELL + source)
    path.chmod(0o755)


WORKSPACE_SWEEP_SETTINGS = """\
# range: 0..
recent_minutes=60
# range: 0..
sweep_budget_gib=24
sweep_budget_gib.hana=96
# range: 0..
sweep_doc_index_mib=250
# whole: 1..
sweep_max_tree_depth=3
# whole: 1..
sweep_floor_search_depth=8
sweep_floor_skip=.git node_modules
# whole: 1..
sweep_discovery_workers=4
# whole: 1..
sweep_dep_info_head_bytes=4096
# whole: 1..
sweep_proc_locks_reads=3
# range: 0..
sweep_holder_lookback_seconds=180
# range: 0..
sweep_delete_stamp_grace_seconds=2
# range: 0..
sweep_phone_floor_gib=0
# range: 0..
sweep_phone_rearm_gib=5
# range: 0..
sweep_phone_rearm_minutes=60
# range: 0..
sweep_alert_interval_seconds=3600
# whole: 1..
sweep_message_limit=1024
# range: 3..5
sweep_alert_folder_count=3
# range: 0..
sweep_crossing_repeat_minutes=525600
# whole: 1..
sweep_push_text_limit=500
# range: 0..
sweep_sender_timeout_seconds=30
"""


@dataclass(frozen=True)
class WorkspaceSweepFixture:
    proc: Path

    def python_prefix(self) -> str:
        """Use the fixture process table in the child sweep."""
        return ('from functools import partial; from scripts.lint import sweep; '
                + f'sweep.sweep_workspace = partial(sweep.sweep_workspace, proc={str(self.proc)!r}); ')


def configure_nextest_trim(shim: Path, trim: int | WorkspaceSweepFixture) -> None:
    """Keep the log writer active while the fixture controls the trim."""
    original = Path(__file__).resolve().with_name("nextest_log.py")
    interpreter, _, body = fixture_shim_source().partition("\n")
    trim_command = (f"exit {trim}" if isinstance(trim, int) else
                    '[ "$#" -eq 4 ] && [ "$1" = -B ] && [ "$2" = -c ] || exit 99\n'
                    + f'set -- "$1" "$2" {shlex.quote(trim.python_prefix())}"$3" "$4"')
    source = (interpreter + '\nif [ "${2##*/}" = nextest_log.py ]; then\n'
              + f'    shift 2\n    set -- -B {shlex.quote(str(original))} "$@"\n'
              + f'else\n    {trim_command}\nfi\n' + body)
    _ = shim.write_text(source)
    shim.chmod(0o755)


def install_nextest_log_writer(home: Path) -> Path:
    """Make the checkout's log writer available in a private home."""
    script = home / ".claude/scripts/mac_test/nextest_log.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.symlink_to(Path(__file__).resolve().with_name("nextest_log.py"))
    shim = home / ".claude/scripts/lib/py"
    shim.parent.mkdir(parents=True, exist_ok=True)
    configure_nextest_trim(shim, 0)
    return shim


def install_saved_folder_recovery(home: Path) -> None:
    """Give the SSH fixture access to the saved folder recovery code."""
    shim = home / ".claude/scripts/lib/py"
    shim.parent.mkdir(parents=True, exist_ok=True)
    runtime = shlex.quote(str(SOURCE / "scripts/lib/py"))
    # The fixture has no Mac process table, so the run token kill finds no process.
    # A test can put a response in run-token.sh.
    token_kill = ('if [ "$1" = -c ]; then case "$2" in *scripts.mac_test.run_token*)\n'
                  '    if [ -f "${MAC_TEST_STUB_DIR:-}/run-token.sh" ]; then . "$MAC_TEST_STUB_DIR/run-token.sh"; fi\n'
                  '    exit 0 ;;\nesac; fi\n')
    _ = shim.write_text(f'#!/bin/sh\n{token_kill}exec {runtime} "$@"\n')
    shim.chmod(0o755)


COMMAND_STUB = r'''
root=$MAC_TEST_STUB_DIR
source "$root/fixture.sh"
command=${0##*/}
if [[ $command == systemd-run ]]; then
    json_args "$@" >> "$root/systemd-run.jsonl"
    printf '\n' >> "$root/systemd-run.jsonl"
    exit 0
fi
claim_file=
for saved in "$MAC_TEST_STATE_DIR/run.json" "$MAC_TEST_STATE_DIR"/claims/*.json; do
    [[ -f $saved ]] || continue
    if [[ -n $claim_file ]]; then
        printf 'The command fixture has more than one saved claim.\n' >&2
        exit 1
    fi
    claim_file=$saved
done
if [[ -n $claim_file ]]; then
    IFS= read -r -d '' claim_json < "$claim_file" || :
fi
{
    flock -x 1 || exit $?
    format_command "$@"
    if [[ -n $claim_file ]]; then
        event+=',"claimed":true,"claim":'${claim_json//$'\n'/}
    else
        event+=',"claimed":false'
    fi
    if [[ $command == rsync ]]; then
        for argument in "$@"; do
            if [[ $argument == --exclude-from=* ]]; then
                IFS= read -r -d '' exclude_contents < "${argument#*=}" || :
                json_string "$exclude_contents" exclude_json
                event+=',"exclude":'$exclude_json
                break
            fi
        done
    fi
    printf '%s}\n' "$event"
} >> "$root/events.jsonl" || exit $?

await_release() {
    # Open both ends so timeout covers the read, including a missing writer.
    IFS= read -r -t "$TEST_HANG_GUARD_SECS" reply <> "$root/$1" || exit 98
}
if [[ $command == rsync ]]; then
    if [[ ${*: -2:1} == *:*/ ]]; then
        printf 'started\n' > "$root/pull-started"
        if (( ${hold_pull:-0} )); then await_release continue-copy; fi
        destination=${!#}
        mkdir -p -- "$destination"
        printf '%s' "${fetch_contents:-image bytes}" > "$destination/shot.png"
        exit "${pull_status:-0}"
    fi
    printf 'started\n' > "$root/copy-started"
    if (( hold_copy )); then await_release continue-copy; fi
    exit "$rsync_status"
fi
if [[ $command != ssh ]]; then
    printf 'called\n' > "$root/$command-called"
    exit 99
fi
remote=${!#}
report_verdict() {
    local verdict=$1 key=${2:-}
    if [[ -n $key ]]; then printf 'dispatch_mac_verdict=%s %s\n' "$key" "$verdict"; fi
    printf '%s\n' "$verdict"
}
if [[ $remote == *dispatch_start_settled=* && $remote == *"printf 'leftovers=0"* &&
      $remote != *'select_leftovers()'* ]]; then
    /bin/bash -c "$remote"
    exit $?
fi
if [[ $remote == *sweep.sweep_workspace* && $remote != *'~/.claude/scripts/lint/lint '* ]]; then
    if [[ $remote =~ dispatch_mac_verdict=([a-f0-9]{64})[[:space:]]mac_exit=([0-9]+) ]]; then
        report_verdict "mac_exit=${BASH_REMATCH[2]}" "${BASH_REMATCH[1]}"
    else
        report_verdict mac_exit=0
    fi
    printf '%s\n' "$run_cleanup_line"
    exit 0
fi
if [[ $remote == *'sweep.py --floor-only --host mac'* ]]; then
    printf 'called\n' >> "$root/sweeps"
    if [[ -p $root/continue-sweep ]]; then await_release continue-sweep; fi
    if [[ -f $root/sweep-failure ]]; then
        cat "$root/sweep-failure" >&2
        printf 'rc=7\n'
        exit 0
    fi
    printf 'done\n' > "$root/sweep-finished"
    printf 'rc=0\n'
    exit 0
fi
if [[ $remote == *fetch_kib=* ]]; then
    if (( ${hold_fetch_probe:-0} )); then
        printf 'started\n' > "$root/fetch-probe-started"
        await_release continue-copy
    fi
    printf '%s\n' "${fetch_answer:-fetch_kib=4
rc=0}"
    exit "${fetch_probe_status:-0}"
fi
if [[ $remote == *'select_leftovers()'* && $remote == *lsof* ]]; then
    printf 'called\n' > "$root/cleanup-called"
    if (( hold_cleanup )); then
        printf 'started\n' > "$root/cleanup-started"
        await_release continue-cleanup
    fi
    if [[ -n $selector_shell ]]; then
        printf -v checks 'export PATH=%q:"$PATH"\n' "$root/selectors"
        for name in pgrep lsof sleep; do
            printf -v check '[ "$(command -v %s)" = %q ] || exit 99\n' "$name" "$root/selectors/$name"
            checks+=$check
        done
        if [[ $selector_shell == sh ]]; then shell=(/bin/sh); else shell=(zsh -f); fi
        "${shell[@]}" -c "$checks$remote" > "$root/selector-answer"
        status=$?
        while IFS= read -r line; do printf '%s\n' "$line"; done < "$root/selector-answer"
        exit "$status"
    fi
    if [[ -n $cleanup_error ]]; then printf '%s\n' "$cleanup_error" >&2; fi
    for line in "${cleanup_lines[@]}"; do printf '%s\n' "$line"; done
    exit "$cleanup_status"
fi
if [[ $remote == *'lint nextest'* || $remote == *'lint check'* || $remote == *'lint clippy'* || $remote == *'lint build'* ||
      $remote == *'lint mend-check'* || $remote == *'lint mend-fix'* || $remote == *'lint doc'* ]]; then
    exec 3>&2
    if [[ $remote == $'(\n'* && $remote == *$'\n) 2>&1' ]]; then
        exec 2>&1
    fi
    key=
    if [[ $remote =~ /dispatch-fences/[^[:space:]]+[[:space:]]([a-f0-9]{64})[[:space:]] ]]; then
        key=${BASH_REMATCH[1]}
    fi
    if (( hold_run )); then
        report_verdict mac_exit=0 "$key"
        printf 'fixture acknowledgement\n'
        printf 'started\n' > "$root/run-started"
        await_release finish-run
    else
        printf 'started\n' > "$root/run-started"
    fi
    for index in "${!run_lines[@]}"; do
        case ${run_streams[index]} in
            stdout) printf '%s\n' "${run_lines[index]}";;
            stderr) printf '%s\n' "${run_lines[index]}" >&2;;
            ssh_stderr) printf '%s\n' "${run_lines[index]}" >&3;;
        esac
        if (( index == 0 && hold_after_first_line )); then
            printf 'sent\n' > "$root/first-line-sent"
            await_release continue-run
        fi
    done
    if (( run_status_reported )); then
        verdict=${run_status_line##*$'\n'}
        if [[ $run_status_line == *$'\n'* ]]; then printf '%s\n' "${run_status_line%$'\n'*}"; fi
        report_verdict "$verdict" "$key"
        if [[ -n $run_cleanup_line ]]; then printf '%s\n' "$run_cleanup_line"; fi
        # The fixed folder holder retires its fence.
        if [[ $remote == *$'\ntest -f "$HOME"/'*'.folder || exit 75'* ]]; then exit "$run_ssh_status"; fi
        # The startup hook gives the settle start the dataclass code cache, as scripts/lib/py does.
        PYTHONPATH=''' + shlex.quote(startup_pythonpath("")) + r''' python3 - "$claim_file" <<'SETTLE_FENCE'
''' + python_tool_source(r'''
from pathlib import Path
import subprocess
import sys
from scripts.mac_test import claim_state, offload
path = Path(sys.argv[1])
claim = claim_state.read_run(path)
if isinstance(claim, claim_state.NoRun):
    raise AssertionError(f"Cannot settle a missing claim: {path}")
command = offload.start_fence_command(
    claim_state.claim_identity(claim), "mac", settle=True,
    scope_key=claim_state.claim_fence_scope_key(path, claim),
)
raise SystemExit(subprocess.run(["/bin/bash", "-c", command], check=False).returncode)
''') + r'''
SETTLE_FENCE
    fi
    exit "$run_ssh_status"
fi
printf 'started\n' > "$root/probe-started"
if [[ $remote == printf*'.build-target-script-commit'* ]]; then
    /bin/bash -c "$remote"
    exit 0
fi
if (( hold_probe )); then await_release continue-probe; fi
if [[ -n $probe_error ]]; then printf '%s\n' "$probe_error" >&2; fi
if [[ -f $root/sweep-finished && -f $root/free-after-sweep ]]; then
    read -r free_after < "$root/free-after-sweep"
    probe_lines=("free_gib=$free_after" 'host=Mac' 'rc=0')
fi
for line in "${probe_lines[@]}"; do printf '%s\n' "$line"; done
exit "$probe_status"
'''


SELECTOR_STUB = r'''
root=$MAC_TEST_STUB_DIR
source "$root/fixture.sh"
{ record_command "$@"; printf '}\n'; } >> "$root/selector-events.jsonl"
case ${0##*/} in
    pgrep) exit "$selector_pgrep_status" ;;
    lsof) exit "$selector_lsof_status" ;;
    sleep) exit 0 ;;
    *) exit 99 ;;
esac
'''


ACTIVITY_SELECTOR_STUB = r'''
root=$ACTIVITY_TEST_DIR
{ record_command "$@"; printf '}\n'; } >> "$root/commands.jsonl"
source "$root/${0##*/}-response.sh"
printf '%s' "$answer"
exit "$status"
'''

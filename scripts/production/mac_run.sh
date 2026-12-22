#!/usr/bin/env zsh
# Build and run a commit in the Mac build folder.
# Usage: mac_run.sh [--one-machine <reason>] <repo dir> <sha> [seconds]
# --one-machine asks the producer of the unit to allow the Mac; the run waits for the answer.
# Exit: 0 passed, 3 Mac unreachable, 4 setup or cleanup failed, 5 wrong tree,
# 6 build failed, 7 Hana exited early, 8 an example failed, 9 Mac unavailable.
set -o pipefail
lib=${0:A:h}/../lib
one_machine=()
if [[ $1 == --one-machine ]]; then
  [[ -n ${2//[[:space:]]/} ]] || { print -u2 'mac_run: --one-machine needs the reason in words'; exit 2 }
  one_machine=(--one-machine "$2")
  shift 2
fi
if [[ $1 == cleanup-copy ]]; then
  checkout=$2
  launch=$3
  if confirmation=$(rm -f -- "${MAC_SMOKE_LAUNCH_TOKEN:?}" "$launch" 2>&1 &&
      "$lib/py" "$lib/../hana_instances/hana_instances.py" stop-checkout "$checkout" 2>&1) &&
     [[ ${confirmation##*$'\n'} == 'hana-instances: checkout clear' ]]; then
    rm -f -- "${COPIES_KEEP_FILE:?}" || exit 4
    exit 0
  fi
  reason="mac_run: checkout clearance unconfirmed for $checkout${confirmation:+: $confirmation}"
  print -r -- "$reason" >> "${COPIES_KEEP_FILE:?}"
  print -u2 -r -- "$reason"
  exit 4
fi
callback_mode=''
argv_file=''
if [[ $1 == prepare || $1 == cleanup || $1 == upload ]]; then
  callback_mode=$1
  argv_file=$2
  shift 2
fi
# Every ssh and scp call takes the shared options: a lost connection ends after the unreachable wait.
load_ssh_options() {
  local lines
  lines=$("$lib/py" -c 'from scripts.mac_test import eligibility; print(*eligibility.mac_ssh_options(), sep="\n")' \
    "$lib/../mac_test/eligibility.py") || return 2
  ssh_options=("${(@f)lines}")
}
cleanup_legacy_scratch() {
  local state=$1 host=${MAC_QUEUE_HOST:?}
  local clone clone_arg clone_task bundle confirmation remote
  [[ -f $state && ! -h $state ]] && source "$state" || {
    print -u2 -r -- "mac_run: cannot read scratch state $state"
    return 4
  }
  if [[ ! -v clone || ! -v clone_task || ! -v bundle || ( -n $clone && ( $clone != /* || -z $clone_task ) ) ]]; then
    print -u2 -r -- "mac_run: invalid scratch state $state"
    return 4
  fi
  if [[ -z $clone && -n $clone_task ]]; then
    print -u2 -r -- "kept for a manual removal list: $state (scratch, task $clone_task has no checkout path)"
    return 4
  fi
  if [[ -n $clone ]]; then
    clone_arg=${(q)clone}
    remote="
      out=\$(~/.claude/scripts/lib/py ~/.claude/scripts/hana_instances/hana_instances.py stop-checkout $clone_arg 2>&1) &&
      [[ \${out##*\$'\n'} == 'hana-instances: checkout clear' ]] &&
      ~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py end --task ${(q)clone_task} >&2 &&
      ~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py unregister-remote --host localhost --path $clone_arg >&2 &&
      print -r -- 'mac_run: scratch cleanup complete' || { print -u2 -r -- "\$out"; exit 4; }"
    load_ssh_options || return 4
    if ! confirmation=$(ssh "${ssh_options[@]}" "$host" "/bin/zsh -c ${(q)remote}") ||
       [[ $confirmation != 'mac_run: scratch cleanup complete' ]]; then
      print -u2 -r -- "mac_run: scratch cleanup unconfirmed for $clone"
      return 4
    fi
    "$lib/py" "$lib/../copies/copies.py" unregister-remote --host "$host" --path "$clone" || return 4
  fi
  [[ -z $bundle ]] || rm -f -- "$bundle" || return 4
}
if [[ $callback_mode == upload ]]; then
  bundle=$(< "$argv_file.bundle")
  remote_bundle=$(< "$argv_file.upload")
  load_ssh_options || exit 4
  exec scp -q "${ssh_options[@]}" "$bundle" "${MAC_QUEUE_HOST:?}:$remote_bundle"
fi
if [[ $callback_mode == cleanup ]]; then
  if [[ ${MAC_QUEUE_RECOVER_SMOKE:-} == 1 && -f $argv_file.fixed-smoke ]]; then
    episode=${argv_file:h:t}
    [[ ${#episode} == 32 && $episode != *[^0-9a-f]* ]] || exit 4
    "$lib/py" -c 'import sys; from scripts.mac_test.mac_transport import recover_smoke_over_ssh; sys.exit(recover_smoke_over_ssh(*sys.argv[2:]))' \
      "$lib/../mac_test/mac_transport.py" "${MAC_QUEUE_HOST:?}" "$episode" || exit 4
  fi
  if [[ -e $argv_file.state || -h $argv_file.state ]]; then
    cleanup_legacy_scratch "$argv_file.state"
    exit $?
  fi
  if [[ -r $argv_file.bundle ]]; then
    bundle=$(< "$argv_file.bundle")
    rm -f -- "$bundle"
    exit $?
  fi
  exit 0
fi
purpose=${HANA_TEST_PURPOSE:-}
owner=${HANA_TEST_OWNER:-${CODEX_THREAD_ID:-${CLAUDE_CODE_SESSION_ID:-}}}
[[ -n ${purpose//[[:space:]]/} ]] || { print -u2 'mac_run: set HANA_TEST_PURPOSE to the feature under test'; exit 2 }
# zsh's q flag quotes labels for the generated command without evaluating them.
purpose_arg=${(q)purpose}
owner_arg=${(q)owner}
source "$lib/conf.sh"
repo=$1 sha=$2
hold=${3:-$(conf_value production mac_run_hold_seconds)} || exit 2
host=$(conf_value production mac_run_host) || exit 2
port=$(conf_value production mac_run_port) || exit 2
log=$(conf_value production mac_run_log) || exit 2
launch=$(conf_value production mac_run_launch) || exit 2
status_file=$(conf_value production mac_run_status) || exit 2
example_hold=$(conf_value production mac_run_example_seconds) || exit 2
# Each entry names a crate, an example, and its optional feature.
example_settings=$(conf_value production mac_run_examples) || exit 2
deployment_target=$(conf_value production mac_run_deployment_target) || exit 2
status_grace=$(conf_value production mac_run_status_grace_seconds) || exit 2
poll_seconds=$(conf_value production mac_run_poll_seconds) || exit 2
log_lines=$(conf_value production mac_run_log_lines) || exit 2
example_log_lines=$(conf_value production mac_run_example_log_lines) || exit 2
remote_bundle=$(conf_value production mac_run_bundle) || exit 2
example_log_prefix=$(conf_value production mac_run_example_log_prefix) || exit 2
# Quote each configured path before it enters a remote shell command.
log_arg=${(q)log}
status_arg=${(q)status_file}
source_repo=$(conf_value production mac_run_source) || exit 2
source_arg=${(q)source_repo}
[[ $source_repo != \~/* ]] || source_arg="\$HOME/${(q)${source_repo#\~/}}"

probe_timeout=$(conf_value mac_test probe_timeout_s) || exit 2
terminate_grace=$(conf_value mac_gate terminate_grace_seconds) || exit 2
load_ssh_options || exit 2
# A short call ends at its own limit, also when the Mac still answers keepalives.
short_ssh() {
  local deadline=$1
  shift
  timeout --kill-after="$terminate_grace" "$deadline" ssh "${ssh_options[@]}" "$host" "$@"
}

if [[ -z $callback_mode ]]; then
  short_ssh "$probe_timeout" true 2>/dev/null || { print "mac unreachable"; exit 3 }
  exec "$lib/py" "$lib/../mac_test/mac_queue_run.py" --what "mac run $sha" --kind run --package hana \
    --worktree "$repo" "${one_machine[@]}" --cwd '' --lifecycle-script "${0:A}" -- "$repo" "$sha" "$hold"
fi
host=$MAC_QUEUE_HOST
episode=${argv_file:h:t}
[[ ${#episode} == 32 && $episode != *[^0-9a-f]* ]] || exit 4
launch_extension=${launch:e}
launch="${launch:r}.$episode${launch_extension:+.$launch_extension}"
launch_arg=${(q)launch}
sha=$(git -C "$repo" rev-parse --verify "$sha^{commit}") || exit 2
copy_owner=$("$lib/py" -c 'import sys; from pathlib import Path; from scripts.copies import copies; print(copies.source_owner(Path(sys.argv[2])))' "$lib/../copies/copies.py" "$repo") || exit 4

# Prefer the exact commit when the Mac source already has it.
base=$(short_ssh "$probe_timeout" "git -C $source_arg rev-parse --verify $sha^{commit} 2>/dev/null || git -C $source_arg rev-parse --verify HEAD") || exit 4
[[ $base =~ '^[0-9a-f]{40}$' ]] || {
  print -u2 "mac_run: the Mac source returned no commit"
  exit 4
}
ref=''
if [[ $base != $sha ]]; then
  ref=refs/mac-run/$episode
  remote_bundle="$remote_bundle.$episode/${remote_bundle:t}"
  bundle=$(mktemp --suffix=.bundle) || exit 4
  print -r -- "$bundle" > "$argv_file.bundle"
  git -C "$repo" update-ref $ref $sha || exit 4
  if git -C "$repo" cat-file -e "$base^{commit}" 2>/dev/null; then
    git -C "$repo" bundle create -q "$bundle" $ref "^$base"
  else
    git -C "$repo" bundle create -q "$bundle" $ref
  fi
  bundle_exit=$?
  git -C "$repo" update-ref -d $ref
  (( bundle_exit == 0 )) || exit 4
  print -r -- "$remote_bundle" > "$argv_file.upload" || exit 4
fi
remote_work=$(cat <<EOF
checkout=\$PWD
head=\$(git rev-parse HEAD)
print "HEAD=\$head"
[[ \$head == $sha ]] || { print "wrong tree: wanted $sha"; exit 5 }
MACOSX_DEPLOYMENT_TARGET=$deployment_target cargo build -q -p hana || { print 'build failed'; exit 6; }
# Terminal holds the camera grant. The launch file records the child status.
# Enter the copy before checking the token so cleanup sees a launcher that passed the check.
rm -f $status_arg
printf '#!/bin/zsh\nexport MAC_PLACEMENT=%q\n' "\$MAC_PLACEMENT" > $launch_arg
printf 'export checkout=%q\\ncd -- "\$checkout" || exit 4\\n[[ -f %q ]] || exit 4\\n' \
  "\$checkout" "\${MAC_SMOKE_LAUNCH_TOKEN:?}" >> $launch_arg
cat >> $launch_arg <<'HANA_LAUNCH'
HANA_TEST_PURPOSE=$purpose_arg HANA_TEST_OWNER=$owner_arg BEVY_ASSET_ROOT="\$checkout/crates/hana" BRP_EXTRAS_PORT=$port perl -e 'alarm shift; exec @ARGV' $hold "\$checkout/target/debug/hana" > $log_arg 2>&1
echo \$? > $status_arg
exit 0
HANA_LAUNCH
chmod +x $launch_arg
open -a Terminal $launch_arg
for i in {1..$(( hold + status_grace ))}; do
  [[ ! -f $status_arg ]] || break
  sleep $poll_seconds
done
run_exit=\$(cat $status_arg 2>/dev/null)
rm -f $launch_arg $status_arg
if [[ \$run_exit != <-> ]]; then
  exit 7
fi
if (( run_exit == 142 )); then
  print "hana stayed up ${hold}s"
  result=0
else
  print "hana exited early: \$run_exit"
  grep -v 'CommandQueue has un-applied' $log_arg | tail -$log_lines
  result=7
fi

failed=0
example_settings=${(q)example_settings}
examples=("\${(@s:;:)example_settings}")
for entry in \$examples; do
  parts=(\${=entry})
  args=(-p \$parts[1] --example \$parts[2])
  (( \$#parts == 3 )) && args+=(--features \$parts[3])
  example_log=${(q)example_log_prefix}\$parts[2].log
  if ! MACOSX_DEPLOYMENT_TARGET=$deployment_target cargo build -q "\${args[@]}" > /dev/null 2>&1; then
    print "example \$parts[2]: build failed"
    failed=1
    continue
  fi
  BEVY_ASSET_ROOT="\$checkout/crates/\$parts[1]" BRP_EXTRAS_PORT=$port perl -e 'alarm shift; exec @ARGV' $example_hold "\$checkout/target/debug/examples/\$parts[2]" > \$example_log 2>&1
  example_exit=\$?
  pkill -f "\$checkout"/'[t]arget/debug/examples/'\$parts[2]
  if (( example_exit == 142 )); then
    print "example \$parts[2]: stayed up ${example_hold}s  (cargo run \$args)"
  else
    print "example \$parts[2]: exited early: \$example_exit"
    tail -$example_log_lines \$example_log
    failed=1
  fi
done

(( result == 0 && failed )) && result=8
exit \$result
EOF
)
# Use the installed helpers on the Mac. Only the smoke commands come from this callback.
export MAC_RUN_REMOTE_WORK=$remote_work MAC_RUN_SOURCE=$source_repo MAC_RUN_SHA=$sha MAC_RUN_COPY_OWNER=$copy_owner
export MAC_RUN_LAUNCH=$launch MAC_RUN_BUNDLE=$remote_bundle MAC_RUN_BUNDLE_REF=$ref
"$lib/py" -c '
import json, os, sys
from pathlib import Path
from shlex import quote

env = os.environ
source = env["MAC_RUN_SOURCE"]
source = "$HOME/" + quote(source[2:]) if source.startswith("~/") else quote(source)
py = """ "$HOME/.claude/scripts/lib/py" """
runner = """ "$HOME/.claude/scripts/mac_test/mac_queue_run.py" """
cleanup = """exec "$HOME/.claude/scripts/production/mac_run.sh" cleanup-copy "$1" """ + quote(env["MAC_RUN_LAUNCH"])
work = env["MAC_RUN_REMOTE_WORK"]
owner, commit, bundle, ref = (quote(env[key]) for key in
    ("MAC_RUN_COPY_OWNER", "MAC_RUN_SHA", "MAC_RUN_BUNDLE", "MAC_RUN_BUNDLE_REF"))
command = [
    "/bin/zsh", "-c",
    f"exec{py}{runner}smoke-copy{py}{runner}smoke-folder {source} {owner} {commit} {bundle} {ref} "
    + quote(env["MAC_RUN_LAUNCH"]) + " "
    + f"--{py}{runner}smoke-work "
    + quote(work) + " " + quote(cleanup)
]
path = Path(sys.argv[1])
path.write_text(json.dumps(command))
path.with_suffix(".json.fixed-smoke").touch()
' "$argv_file"

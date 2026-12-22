# shellcheck shell=sh
# Source this file from the statusLine command with statusline set to this folder.
# Read the account, colors, zone, quota labels and branch with shell builtins.
# One file holds the rows of all sessions (List 5965). The shell only reads it, and jq tells how old it is.
# assignment.py makes the file again, at most once in each period, and only while a session draws its line.

: "${statusline:?}"

if [ -n "${CONF_READ_LOG:-}" ]; then
  # shellcheck source=/dev/null
  . "$statusline/../lib/conf_record.sh"
fi

config="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
account=
{ read -r account < "$config/account-label"; } 2>/dev/null
# The cache in the config home is valid only while its legacy login remains.
home_config=/dev/null
if [ "$config" = "$HOME/.claude" ] && [ -f "$HOME/.claude.json" ] && [ -r "$HOME/.claude.json" ]; then
  home_config="$HOME/.claude.json"
fi
legacy_home=
[ "$config" != "$HOME/.claude" ] || legacy_home=1

staff="${STAFF_FILE:-$HOME/.local/state/staff/staff.json}"
[ -f "$staff" ] && [ -r "$staff" ] || staff=/dev/null

labels="$HOME/.local/state/agent-notes/by-label.json"
[ -r "$labels" ] || labels=/dev/null

config_dir="${CONF_DIR:-$statusline/../../config}"
colors="$config_dir/statusline.conf"
[ -r "$colors" ] || colors=/dev/null
[ -z "${CONF_READ_LOG:-}" ] || [ "$colors" = /dev/null ] || conf_record statusline

zone=${USER_ZONE:-}
if [ -z "$zone" ]; then
  zone_conf="$config_dir/user_zone.conf"
  zone_stem=${zone_conf##*/}
  [ -z "${CONF_READ_LOG:-}" ] || conf_record "${zone_stem%.conf}"
  {
    while IFS= read -r line; do
      case $line in zone=*) zone=${line#zone=}; break ;; esac
    done < "$zone_conf"
  } 2>/dev/null
fi
export TZ="${zone:-America/New_York}"
# NixOS's glibc finds zone files only through TZDIR; a bare environment would get UTC.
[ -n "${TZDIR:-}" ] || [ ! -d /etc/zoneinfo ] || export TZDIR=/etc/zoneinfo

shared_folder="${SHOWRUNNER_STATE_DIR:-$HOME/.local/state/showrunner}/counts/statusline"
shared="$shared_folder/rows.json"
# A reader with other sources never uses the shared rows of this one.
shared_key="$HOME|$staff|${CONF_DIR:-}|${SHOWRUNNER_STATE_DIR:-}|${FOR_YOU_ACTIONS_DIR:-}|${REBUILD_NEEDS_DIR:-}|${NOTIFIER_STATE_DIR:-}"

set -- -r --arg pwd "$PWD" --arg account "$account" --arg legacy_home "$legacy_home" --rawfile home_config "$home_config" \
  --slurpfile labels "$labels" --arg key "$shared_key" \
  --rawfile colors "$colors" -f "$statusline/statusline.jq"

newline='
'

# Give the state of the shared rows on the first line. For "wait", the payload follows.
# Else the folder of the branch follows, then the rows. The argument "last" gives rows in each state.
draw() {
  rows=$shared
  [ -r "$rows" ] || rows=/dev/null
  jq --rawfile shared "$rows" "$@"
}

make_shared_rows() {
  CONF_DIR="$config_dir" STAFF_FILE="$staff" STATUSLINE_SHARED_ROWS="$shared" STATUSLINE_SHARED_KEY="$shared_key" \
    "$statusline/../lib/py" --isolated "$statusline/assignment.py" </dev/null >/dev/null
}

# Print the branch of the checkout that holds the folder, with the rules of git_files.locate and git_files.head.
branch_of() {
  cd -P -- "$1" 2>/dev/null || return 0
  checkout=$PWD
  until [ -e "$checkout/.git" ] || [ -L "$checkout/.git" ]; do
    [ -n "$checkout" ] || return 0
    checkout=${checkout%/*}
  done
  git_folder=$checkout/.git
  if [ -f "$git_folder" ]; then
    line=
    { IFS= read -r line < "$git_folder"; } 2>/dev/null
    case $line in gitdir:*) line=${line#gitdir:} ;; *) return 0 ;; esac
    line=${line#"${line%%[! ]*}"}
    case $line in '') return 0 ;; /*) git_folder=$line ;; *) git_folder=$checkout/$line ;; esac
  fi
  [ -f "$git_folder/HEAD" ] || return 0
  head=
  { IFS= read -r head < "$git_folder/HEAD"; } 2>/dev/null
  case $head in
    '') ;;
    'ref: refs/heads/'*) printf '%s' "${head#ref: refs/heads/}" ;;
    *) printf 'detached %.7s' "$head" ;;
  esac
}

drawn=$(draw --arg last "" "$@") || exit 1
state=${drawn%%"$newline"*}
drawn=${drawn#*"$newline"}
case $state in
  wait)
    make_shared_rows
    drawn=$(printf '%s' "$drawn" | draw --arg last 1 "$@") || exit 1
    drawn=${drawn#*"$newline"}
    ;;
  "start "*)
    # The first session that creates the claim starts one refresh. The refresh removes the claims.
    if (set -C && : > "$shared_folder/claim-${state#start }") 2>/dev/null; then
      # The refresh closes the output of this draw. A reader waits until each process that holds it ends.
      { exec >/dev/null 2>&1; make_shared_rows; } &
    fi
    ;;
esac
folder=${drawn%%"$newline"*}
drawn=${drawn#*"$newline"}
branch=
[ -z "$folder" ] || branch=$(branch_of "$folder")
if [ -n "$branch" ]; then
  first=${drawn%%"$newline"*}
  printf '%s | %s%s\n' "$first" "$branch" "${drawn#"$first"}"
else
  printf '%s\n' "$drawn"
fi

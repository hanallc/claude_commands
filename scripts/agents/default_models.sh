#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/models_config.sh"

# List the functions configured by assignments or role profiles.
list_skills() {
    local assignment key task seen=""
    while IFS= read -r assignment; do
        key="${assignment%%=*}"
        key="${key%%.*}"
        case " $seen " in
            *" $key "*) continue ;;
        esac
        seen="$seen $key"
        echo "$key"
    done < <(
        _agents_operator_assignment_rows --include-roles
        for task in $(_agents_shadowed_tasks); do
            printf '%s\n' "$task"
        done
    ) | sort
}

# usage [function] — with a function, the examples use that function's real
# subtasks and current agent so they are copy-pasteable.
usage() {
    local fn="${1:-}" switched="${2:-}"
    local ex_fn="direct" ex_other="claude" ex_row="direct.review"
    local ex_pair="sol:max" family row_line role_tasks family_help pair_help
    family_help='                           — the only thing that changes which rows are live.'
    pair_help="                           edit one row; the agent names its own family, so
                           naming a dormant family's agent edits that row and
                           says so rather than erroring. Omit :<effort> to use
                           the agent CLI default"
    role_tasks="$(_agents_shadowed_tasks) "
    if [[ "$role_tasks" != " " && ( -z "$fn" || "$role_tasks" == *" $fn."* ) ]]; then
        family_help='                           using the configured profiles for that family.'
        pair_help='                           edit the agent and effort. Omit :<effort> to use
                           the agent CLI default. A [roles] pair edit sets the
                           active family, even for a pinned function. A legacy
                           pair edit keeps the active family. A pinned legacy
                           function refuses a pair from another family.'
    fi
    if [[ -n "$switched" ]]; then
        [[ "$switched" == "codex" ]] && ex_other="claude" || ex_other="codex"
    fi
    if [[ -n "$fn" ]]; then
        family="$(_agents_active_family "$fn" "")"
        if [[ -n "$family" ]]; then
            ex_fn="$fn"
            [[ "$family" == "codex" ]] && ex_other="claude" || ex_other="codex"
            # Take the first row without abandoning the producer mid-write --
            # a single `read` from a process substitution closes the pipe and
            # every later printf in it reports a broken pipe. See the note on
            # _models_registry_get in models_config.sh.
            row_line="$(_models_config_section_values "$fn.$family")"
            row_line="${row_line%%$'\n'*}"
            if [[ -n "$row_line" ]]; then
                ex_row="$fn.${row_line%%=*}"
                ex_pair="$(models_config_trim "${row_line#*=}")"
            fi
        fi
    fi
    cat <<EOF
Usage: default_models.sh [skills | <function> | <family> | <agent> | <tier>] | <function> <codex|claude|agent|tier> | <function>.<subtask> <agent>[:<effort>|tier]

  (no args)                print every function, its family, and its resolved rows
                           (word=<family word>, agent=<current slug>)
  skills                   print the list of configured skills for use with agents
  <function>               print just that function's rows
  <family>                 switch every function to the codex or claude family
  <agent>                  put every function on one agent, keeping each row's
                           effort; the agent names its family, so this also
                           switches every function to that family
  <function> <family>      switch a whole function to the codex or claude family
$family_help
  <function> <agent>       put one function on one agent, keeping each row's
                           effort and switching it to the agent's family
  <function>.<subtask> <agent>[:<effort>]
$pair_help
  [<function>[.<subtask>]] <tier>
                           set the codex speed tier for every function, one
                           function, or one row: fast, flex, default, pace
                           (codex_pacer.py picks fast or default so the
                           quota lasts to the next weekly reset), or
                           inherit (drop the key; a row then follows its
                           function, a function ~/.codex/config.toml). A wider
                           level clears the row keys beneath it. Claude rows
                           never take a tier: Claude fast mode bills extra usage

Examples:
  default_models.sh $ex_fn
  default_models.sh $ex_other   # switch every function at once
  default_models.sh ${ex_pair%%:*}   # every function on one agent, efforts kept
  default_models.sh $ex_fn $ex_other
  default_models.sh $ex_row $ex_pair
  default_models.sh $ex_row ${ex_pair%%:*}   # keep the agent CLI default effort
  default_models.sh $ex_fn fast   # codex speed tier for one function
  default_models.sh $ex_row inherit   # the row follows its function's tier

Functions come from [assignments] in config/models.conf.
CLI subtasks come from config/cli.conf. Other subtasks come from [<function>.<family>].
[<family>.families] lists model words. [<family>.agents] lists slugs and efforts.
Codex words select the newest visible cached version with an effort row.
Function status gives the reason when a word cannot resolve.
Claude resolves its model words at launch.
EOF
}

is_tier() {
    case "$1" in
        fast|flex|default|pace|inherit) return 0 ;;
    esac
    return 1
}

# What a codex row with no registry tier follows.
codex_config_note() {
    local tier
    tier="$(_agents_codex_config_tier)"
    if [[ -n "$tier" ]]; then
        printf '~/.codex/config.toml: %s' "$tier"
    else
        printf '~/.codex/config.toml, which sets no service_tier'
    fi
}

# Whether a tier written for <function> (or <function>.<subtask>) runs today.
tier_liveness() {
    local fn="$1" subtask="${2:-}" raw
    raw="$(_agents_active_family "$fn" "$subtask")"
    if [[ "$raw" == "codex" ]]; then
        echo "live"
    else
        echo "dormant: ${fn}${subtask:+.$subtask} runs on $raw. Make it live with: default_models.sh $fn codex"
    fi
}

# Set a tier and print the `#` line that reports it.
set_tier() {
    local tier="$1" scope="${2:-}" fn subtask="" dormant="" role_key family saved_tier receipt
    local edit planned_tier tier_differs=0 role_section role_suffix="" display_key
    agents_set_service_tier "$tier" "$scope"
    if [[ -n "$AGENT_TIER_ROLE_EDITS" ]]; then
        role_section="$AGENT_TIER_ROLE_SECTION"
        [[ "$role_section" != role_service_tiers ]] || role_suffix=".service_tier"
        [[ "${_models_approved_role_form:-0}" == 0 ]] || role_section=service_tiers
        if [[ "$scope" != *.* ]]; then
            while IFS= read -r edit; do
                role_key="${edit%%=*}"
                planned_tier=""
                [[ "$edit" != *=* ]] || planned_tier="${edit#*=}"
                saved_tier="$(_models_registry_get roles "$role_key$role_suffix")"
                display_key="$role_key"
                [[ "$role_section" != service_tiers ]] || display_key="$(_approved_role_display_key "${role_key%.service_tier}")"
                [[ "$saved_tier" != "$planned_tier" ]] || continue
                tier_differs=1
                if [[ -n "$saved_tier" ]]; then
                    printf '# kept [%s] %s=%s\n' "$role_section" "$display_key" "$saved_tier"
                else
                    printf '# no saved tier for [%s] %s\n' "$role_section" "$display_key"
                fi
            done <<< "$AGENT_TIER_ROLE_EDITS"
            [[ "$tier_differs" == 0 ]] || return 0
            if [[ "$tier" == inherit ]]; then
                echo "# cleared Codex tiers for ${scope:-all functions}"
            else
                echo "# set codex_service_tier=$tier for ${scope:-all functions}"
            fi
        else
            role_key="${AGENT_TIER_ROLE_EDITS%%=*}"
            saved_tier="$(_models_registry_get roles "$role_key$role_suffix")"
            [[ "$role_section" != service_tiers ]] || role_key="$(_approved_role_display_key "${role_key%.service_tier}")"
            if [[ -z "$saved_tier" ]]; then
                if [[ "$tier" == inherit ]]; then
                    echo "# cleared [$role_section] $role_key"
                else
                    echo "# no saved tier for [$role_section] $role_key"
                fi
            else
                family="$(_agents_active_family "${scope%%.*}" "${scope#*.}")"
                [[ "$family" == codex ]] || dormant=" — dormant: $scope runs on $family"
                receipt=kept
                [[ "$saved_tier" != "$tier" ]] || receipt="set"
                printf '# %s [%s] %s=%s%s\n' "$receipt" "$role_section" "$role_key" "$saved_tier" "$dormant"
            fi
        fi
        return 0
    fi
    if [[ -z "$scope" ]]; then
        for fn in $AGENT_TIER_FUNCTIONS; do
            [[ "$(_models_registry_get assignments "$fn")" == "claude" ]] && dormant="$dormant, $fn"
        done
        if [[ "$tier" == "inherit" ]]; then
            echo "# cleared every function's codex tier — codex rows follow $(codex_config_note)"
        elif [[ -n "$dormant" ]]; then
            echo "# set codex_service_tier=$tier for every function — dormant for${dormant#,}: they run on claude"
        else
            echo "# set codex_service_tier=$tier for every function — live"
        fi
        return 0
    fi
    fn="${scope%%.*}"
    [[ "$scope" == *.* ]] && subtask="${scope#*.}"
    if [[ "$fn" == cli && "$tier" != inherit ]]; then
        echo "# set cli service tier=$tier for ${subtask:-all CLI tasks} — $(tier_liveness "$fn" "$subtask")"
    elif [[ "$fn" == cli && -n "$subtask" ]]; then
        echo "# cleared $scope's tier — it follows $(codex_config_note)"
    elif [[ "$tier" != "inherit" ]]; then
        echo "# set [$fn.options] codex_service_tier${subtask:+.$subtask}=$tier — $(tier_liveness "$fn" "$subtask")"
    elif [[ -z "$subtask" ]]; then
        echo "# cleared $fn's codex tier — its codex rows follow $(codex_config_note)"
    elif [[ -n "$(_models_registry_get "$fn.options" codex_service_tier)" ]]; then
        echo "# cleared $scope's own tier — it follows [$fn.options] codex_service_tier: $(_models_registry_get "$fn.options" codex_service_tier)"
    else
        echo "# cleared $scope's own tier — it follows $(codex_config_note)"
    fi
}

print_kept_functions() {
    local fn label role_tasks
    role_tasks="$(_agents_shadowed_tasks) "
    for fn in $AGENT_KEPT_FUNCTIONS; do
        label="$fn"
        if [[ "$role_tasks" == *" $fn."* ]]; then
            label="legacy $fn assignments"
        fi
        echo "# kept $label on $(_agents_pinned_family "$fn"): its only set"
    done
}

default_models_main() {
local fn row role_key pair family
if [[ "$#" -eq 0 ]]; then
    agents_list_assignments
    echo ""
    usage
elif [[ "$#" -eq 1 ]]; then
    if [[ "$1" == *.* ]]; then
        usage >&2
        exit 1
    fi
    if [[ "$1" == "skills" ]]; then
        list_skills
        exit 0
    fi
    if is_tier "$1"; then
        set_tier "$1"
        agents_list_assignments
        echo ""
        usage
        exit 0
    fi
    # A bare family name switches everything; no function is ever named for one.
    if _models_config_has_section "$1.agents"; then
        agents_set_all_assignments "$1" --include-roles
        echo "# switched every function to $1"
        print_kept_functions
        printf '%s' "$AGENT_KEPT_ROLE_NOTICES"
        agents_list_assignments
        echo ""
        usage "" "$1"
        exit 0
    fi
    # A bare agent name puts every function on it; the agent names its family.
    if [[ -n "$(_agents_agent_families_inline "$1")" ]]; then
        agents_set_model "$1"
        echo "# switched every function to $1 ($AGENT_SWEEP_FAMILY), efforts kept"
        print_kept_functions
        agents_list_assignments
        echo ""
        usage "" "$AGENT_SWEEP_FAMILY"
        exit 0
    fi
    agents_list_function "$1"
    echo ""
    usage "$1"
elif [[ "$#" -eq 2 ]]; then
    if is_tier "$2"; then
        set_tier "$2" "$1"
        fn="${1%%.*}"
    elif [[ "$1" == *.* ]]; then
        fn="${1%%.*}"
        role_key="$(agents_role_key "$fn" "${1#*.}")" || role_key=""
        if [[ -n "$role_key" ]] && _models_config_roles_configured; then
            pair="$2"
            family="$(_agents_agent_families_inline "${pair%%:*}")"
            [[ "$pair" == *:* ]] || pair="$pair:"
            if [[ "$family" != claude && "$family" != codex ]]; then
                printf 'ERROR: unknown or ambiguous model %s.\n' "${pair%%:*}" >&2
                return 1
            fi
            if [[ "$family" == codex ]] && _agents_migrated_production "$fn" "${1#*.}" "${pair%%:*}"; then
                _agents_pinned_error "$fn" claude
                return 1
            fi
            if agents_set_role_profile "$role_key" "$family:$pair"; then
                printf '# updated roles.%s\n' "$(_approved_role_display_key "$role_key")"
                agents_list_function "$fn"
                echo ""
                usage "$fn"
                return
            fi
            printf 'ERROR: [roles] %s decides this profile. Use default_models.sh %s AGENT[:EFFORT].\n' "$role_key" "$1" >&2
            return 1
        fi
        agents_set_row "$1" "$2"
        row="[$fn.$AGENT_ROW_FAMILY] $1"
        [[ "$fn" != cli ]] || row="cli.${1#*.}.$AGENT_ROW_FAMILY.model"
        if [[ "$AGENT_ROW_ACTIVE" == "yes" ]]; then
            echo "# updated $row — live"
        else
            echo "# updated $row — dormant:" \
                "$1 runs on $AGENT_ROW_ACTIVE_FAMILY. Make it live with:" \
                "default_models.sh $fn $AGENT_ROW_FAMILY"
        fi
    elif ! _models_config_has_section "$2.agents" \
        && [[ -n "$(_agents_agent_families_inline "$2")" ]]; then
        agents_set_model "$2" "$1"
        fn="$1"
        echo "# switched $fn to $2 ($AGENT_SWEEP_FAMILY), efforts kept"
    else
        agents_set_assignment "$1" "$2" --include-roles
        printf '%s' "$AGENT_KEPT_ROLE_NOTICES"
        fn="$1"
    fi
    agents_list_function "$fn"
    echo ""
    usage "$fn"
else
    usage >&2
    exit 1
fi

}

models_registry_edit default_models_main "$@"

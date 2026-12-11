#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/models_config.sh"

list_skills() {
    local task
    {
        printf '%s\n' cli
        for task in $(_agents_shadowed_tasks); do
            printf '%s\n' "${task%%.*}"
        done
    } | sort -u
}

usage() {
    cat <<'EOF'
Usage: default_models.sh [skills | FUNCTION | FAMILY | AGENT | TIER]
       default_models.sh FUNCTION FAMILY|AGENT|TIER
       default_models.sh FUNCTION.TASK AGENT[:EFFORT]|TIER

Print active roles and CLI tools with no arguments.
Use skills to list the functions.
Use FUNCTION to print its model entries.
Use FAMILY to select that family for roles with an entry.
Use AGENT to change role models and keep each entry's effort.
Use FUNCTION.TASK to change one role or CLI model entry.

Use fast, flex, default, pace, or inherit to set a Codex tier.
Use inherit to remove the tier at the selected level.
Use cli FAMILY to switch CLI tools with an entry for that family.
EOF
}

is_tier() {
    case "$1" in
        fast|flex|default|pace|inherit) return 0 ;;
    esac
    return 1
}

set_tier() {
    local tier="$1" scope="${2:-}"
    agents_set_service_tier "$tier" "$scope"
    if [[ "$tier" == inherit ]]; then
        printf '# cleared Codex tiers for %s\n' "${scope:-all functions}"
    else
        printf '# set Codex service tier=%s for %s\n' "$tier" "${scope:-all functions}"
    fi
}

default_models_main() {
local fn row role_key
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
    # A bare family name selects the family for each eligible role.
    if _models_config_has_section "$1.agents"; then
        agents_set_all_assignments "$1" --include-roles
        echo "# selected $1 for roles with a configured entry"
        printf '%s' "$AGENT_KEPT_ROLE_NOTICES"
        agents_list_assignments
        echo ""
        usage
        exit 0
    fi
    # A bare model name changes each eligible role model.
    if [[ -n "$(_agents_agent_families_inline "$1")" ]]; then
        agents_set_model "$1"
        echo "# selected $1 ($AGENT_SWEEP_FAMILY) for role models and kept their efforts"
        agents_list_assignments
        echo ""
        usage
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
        agents_set_row "$1" "$2"
        if [[ "$fn" == cli ]]; then
            row="cli.${1#*.}.$AGENT_ROW_FAMILY.model"
        else
            role_key="$(agents_role_key "$fn" "${1#*.}")"
            row="roles.$(_approved_role_display_key "$role_key")"
        fi
        if [[ "$AGENT_ROW_ACTIVE" == "yes" ]]; then
            echo "# updated $row — live"
        else
            echo "# updated $row. $1 uses $AGENT_ROW_ACTIVE_FAMILY."
        fi
    elif ! _models_config_has_section "$2.agents" \
        && [[ -n "$(_agents_agent_families_inline "$2")" ]]; then
        agents_set_model "$2" "$1"
        fn="$1"
        echo "# switched $fn to $2 ($AGENT_SWEEP_FAMILY), efforts kept"
    else
        agents_set_assignment "$1" "$2" --include-roles
        printf '%s' "${AGENT_KEPT_ROLE_NOTICES:-}"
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

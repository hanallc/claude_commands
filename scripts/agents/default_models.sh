#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/models_config.sh"

list_skills() {
    local key
    {
        printf '%s\n' cli message_review worker
        for key in "${_models_role_keys[@]}"; do
            _approved_role_display_key "$key"
            echo
        done
    } | sort
}

role_scope() {
    local index tool
    case "$1" in
        cli|message_review|message_review.reviewer) printf '%s' "$1"; return ;;
        cli.*)
            while IFS= read -r tool; do
                if [[ "$1" == "cli.$tool" ]]; then
                    printf '%s' "$1"
                    return
                fi
            done < <(_models_cli_tasks)
            ;;
        worker) printf '%s' direct; return ;;
    esac
    for index in "${!_models_role_keys[@]}"; do
        if [[ "$1" == "$(_approved_role_display_key "${_models_role_keys[index]}")" ]]; then
            printf '%s' "${_models_launch_tasks[index]}"
            return
        fi
    done
    printf "ERROR: unknown role '%s'. Choose one of:\n" "$1" >&2
    list_skills >&2
    return 1
}

usage() {
    cat <<'HELP'
Usage: default_models.sh [skills | ROLE | FAMILY | AGENT | TIER]
       default_models.sh ROLE FAMILY|AGENT[:EFFORT]|TIER

Use skills to list role names. Use ROLE to show its entries.
Use worker for all four worker roles. Use worker.review for one.
Use FAMILY to select a family for roles with a matching entry.
Use AGENT to change role models and keep each effort.
Use ROLE AGENT without an effort to use the client default for one role.
Use fast, flex, default, or inherit to set or clear a Codex tier.
Use cli FAMILY to switch CLI tools with an entry for that family.
HELP
}

is_tier() {
    case "$1" in
        fast|flex|default|inherit) return 0 ;;
    esac
    return 1
}

set_tier() {
    local tier="$1" scope="${2:-}" name="${3:-all roles}"
    agents_set_service_tier "$tier" "$scope"
    if [[ "$tier" == inherit ]]; then
        printf '# cleared Codex tiers for %s\n' "$name"
    else
        printf '# set Codex service tier=%s for %s\n' "$tier" "$name"
    fi
}

default_models_main() {
    local scope="" row
    if [[ $# -gt 2 ]]; then
        usage >&2
        return 1
    elif [[ $# -eq 2 ]]; then
        scope="$(role_scope "$1")" || return 1
        if is_tier "$2"; then
            set_tier "$2" "$scope" "$1"
        elif _models_config_has_section "$2.agents"; then
            agents_set_assignment "$scope" "$2" --include-roles
            printf '%s' "${AGENT_KEPT_ROLE_NOTICES:-}"
        elif [[ "$scope" == *.* ]]; then
            agents_set_row "$scope" "$2"
            row="roles.$1"
            if [[ "$scope" == cli.* ]]; then
                row="$scope.$AGENT_ROW_FAMILY.model"
            fi
            if [[ "$AGENT_ROW_ACTIVE" == yes ]]; then
                echo "# updated $row — live"
            else
                echo "# updated $row. $1 uses $AGENT_ROW_ACTIVE_FAMILY."
            fi
        else
            agents_set_model "$2" "$scope"
            echo "# switched $1 to $2 ($AGENT_SWEEP_FAMILY), efforts kept"
        fi
    elif [[ $# -eq 1 ]]; then
        if [[ "$1" == skills ]]; then
            list_skills
            return
        elif [[ "$1" == *.* ]]; then
            scope="$(role_scope "$1")" || return 1
        elif is_tier "$1"; then
            set_tier "$1"
        elif _models_config_has_section "$1.agents"; then
            agents_set_all_assignments "$1" --include-roles
            echo "# selected $1 for roles with a configured entry"
            printf '%s' "$AGENT_KEPT_ROLE_NOTICES"
        elif [[ -n "$(_agents_agent_families_inline "$1")" ]]; then
            agents_set_model "$1"
            echo "# selected $1 ($AGENT_SWEEP_FAMILY) for role models and kept their efforts"
        else
            scope="$(role_scope "$1")" || return 1
        fi
    fi
    if [[ -n "$scope" ]]; then
        if [[ "$scope" == cli.* ]]; then scope=cli; fi
        agents_list_function "$scope"
    else
        agents_list_assignments ""
    fi
    echo
    usage
}

models_registry_edit default_models_main "$@"

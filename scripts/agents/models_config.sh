#!/usr/bin/env bash
# Shared agent registry and resolver.
#
# ~/.claude/config/models.conf maps each function to a family, each subtask to
# an agent and optional effort, and each family to its valid agent catalog.
# Consumers resolve task names through agents_resolve or agent_exec.

# Bash only, and it has to say so rather than limp along. Sourced into zsh this
# file fails two ways at once: zsh leaves BASH_REMATCH unset, so every section
# lookup below matches nothing and returns empty answers with no error; and zsh
# expands aliases while parsing a sourced file, so an interactive alias named
# after a keyword the read loops use -- `continue` is aliased in this setup --
# turns each loop iteration into a spawned command and the lookup hangs outright.
# Every consumer is a bash script, so refusing costs nothing and a wrong answer
# from a registry lookup is worse than no answer.
if [ -n "${ZSH_VERSION:-}" ]; then
    printf '%s\n' "models_config.sh: bash only; sourced into zsh it returns empty rows and can hang." >&2
    printf '%s\n' "  use: bash -c 'source ~/.claude/scripts/agents/models_config.sh; <call>'" >&2
    return 1 2>/dev/null || exit 1
fi

MODELS_CONFIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CODEX_CONFIG_FILE="${CODEX_CONFIG_FILE:-$HOME/.codex/config.toml}"
CODEX_MODELS_CACHE_FILE="${CODEX_MODELS_CACHE_FILE:-$HOME/.codex/models_cache.json}"
CODEX_CATALOG_SYNC_STATE_FILE="${CODEX_CATALOG_SYNC_STATE_FILE:-$HOME/.local/state/codex-agent-catalog-sync/last_success}"
CODEX_PACER_TIER_FILE="${CODEX_PACER_TIER_FILE:-$HOME/.local/state/codex-pacer/tier}"

_agents_program() {
    "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/agent_program.py" "$1"
}

# Resolve the signed-in workers account rather than an inherited CODEX_HOME.
agents_workers_home() {
    "$MODELS_CONFIG_DIR/../lib/py" - "$MODELS_CONFIG_DIR/../.." <<'PY'
import sys
with open(sys.argv[1] + "/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.whoami.agent_accounts import workers_home
try:
    print(workers_home())
except (OSError, ValueError) as error:
    sys.exit(str(error))
PY
}

# The parser supplies the exact editor text and normalized lookup values.
models_registry_text() {
    if [[ "${MODELS_REGISTRY_BASE+x}" == x ]]; then
        printf '%s' "$MODELS_REGISTRY_BASE"
    else
        _models_registry_read models_registry_text
    fi
}

models_launch_configuration() {
    _models_registry_parse --launch || return 1
    export MODELS_LAUNCH_CONFIGURATION MODELS_CONFIG_FILE="$MODELS_REGISTRY_PATH"
}

models_registry_edit() {
    if [[ "${_models_edit_active:-0}" == 1 ]]; then
        "$@"
        return $?
    fi
    local _models_edit_active=1
    _models_registry_scope --edit "$@"
}

_models_registry_scope() {
    local mode="$1"
    shift
    local _models_table_file MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_BASE MODELS_REGISTRY_PATH
    local _models_frozen_catalog=0
    local -a _models_table_sections=() _models_table_keys=() _models_table_values=()
    local -a _models_legacy_tasks=() _models_role_keys=()
    if [[ "$mode" == --profile-launch ]]; then
        _agents_resolve_task_from_table --launch "$@"
        return $?
    fi
    _models_registry_parse "$mode" || return 1
    "$@"
}

# All editors use the same atomic row replay and publication path. The caller's
# local snapshot identifies its changes without reverting a concurrent editor.
models_registry_store() {
    local registry="$1" description="${2:-update registry}" result=0 assignments
    local extra=()
    case "${3:-}" in
        additive-catalog) extra+=(--additive-catalog) ;;
        --keep-quota-overrides) extra+=(--keep-quota-overrides) ;;
    esac
    assignments="$("$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" store \
        --registry "$MODELS_REGISTRY_PATH" --after "$registry" \
        --before <(printf '%s' "$MODELS_REGISTRY_BASE") --description "$description" \
        "${extra[@]}")" || result=$?
    rm -f "$registry"
    [[ "$result" == 0 ]] || return "$result"
    _models_table_load "$assignments"
}

_models_cli_edit() {
    local command="$1" action="$2" reason="$3" catalog="" assignments
    shift 3
    if [[ "$command" == cli-check ]]; then
        catalog="${MODELS_LAUNCH_CONFIGURATION:-}"
    fi
    if [[ "$action" == quota ]]; then
        local family="$1" key
        local -a options=()
        shift
        [[ "$command" != cli-save ]] || options+=(--edit)
        for key in "$@"; do
            options+=(--quota-cli-key "$key")
        done
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" \
            quota-cli --family "$family" --description "$reason" "${options[@]}" || return $?
    else
        MODELS_CONFIG_FILE="$MODELS_REGISTRY_PATH" MODELS_LAUNCH_CONFIGURATION="$catalog" \
            "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/live_settings.py" "$command" "$action" "$reason" "$@" \
            || return $?
    fi
    if [[ "$command" == cli-save ]]; then
        assignments="$(MODELS_LAUNCH_CONFIGURATION="$MODELS_LAUNCH_CONFIGURATION" \
            "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-refresh)" || return 1
        eval "$assignments"
    fi
}

_models_registry_store_with_cli() {
    local candidate="$1" reason="$2" action="$3" saved_rows
    local -a store_options=()
    shift 3
    if [[ "${1:-}" == --keep-quota-overrides ]]; then
        store_options+=("$1")
        shift
    fi
    if [[ $# -eq 0 ]]; then
        models_registry_store "$candidate" "$reason" "${store_options[@]}"
        return $?
    fi
    if ! _models_cli_edit cli-check "$action" "$reason" "$@"; then
        rm -f "$candidate"
        return 1
    fi
    saved_rows="$("$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" changed-rows \
        --before <(models_registry_text) --after "$candidate")" || { rm -f "$candidate"; return 1; }
    if [[ -n "$saved_rows" ]]; then
        models_registry_store "$candidate" "$reason" "${store_options[@]}" || return $?
    else
        rm -f "$candidate"
    fi
    if ! _models_cli_edit cli-save "$action" "$reason" "$@"; then
        if [[ -n "$saved_rows" ]]; then
            printf 'Saved models.conf rows:\n%s\n' "$saved_rows" >&2
        fi
        return 1
    fi
}

models_agent_environment() {
    unset MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_EDIT_BASE STAFF_OPERATION_FD
}

# With an output variable, trim in this shell. Without one, keep the printed API.
models_config_trim() {
    local agents_trim_value="$1"
    agents_trim_value="${agents_trim_value#"${agents_trim_value%%[![:space:]]*}"}"
    agents_trim_value="${agents_trim_value%"${agents_trim_value##*[![:space:]]}"}"
    if [[ $# -gt 1 ]]; then
        printf -v "$2" '%s' "$agents_trim_value"
    else
        printf '%s' "$agents_trim_value"
    fi
}

# Nested readers share their caller's operation table.
_models_registry_read() {
    if [[ -n "${_models_table_file:-}" && "$_models_table_file" == "${MODELS_REGISTRY_PATH:-}" ]]; then
        "$@"
        return $?
    fi
    _models_registry_scope --launch "$@"
}

_models_registry_parse() {
    _models_registry_command shell "$@"
}

_models_registry_command() {
    local command="$1"
    shift
    local assignments argument profile_input=""
    local -a registry=()
    if [[ -n "${MODELS_CONFIG_FILE:-}" ]]; then
        registry=(--registry "$MODELS_CONFIG_FILE")
        for argument in "$@"; do
            case "$argument" in --registry|--registry=*) registry=(); break ;; esac
        done
    fi
    assignments="$(
        if [[ "$command" == role-profile ]]; then
            profile_input="${MODELS_LAUNCH_CONFIGURATION:-}"
            unset MODELS_LAUNCH_CONFIGURATION
            [[ -z "$profile_input" ]] || set -- "$@" --launch-configuration-stdin
        fi
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" \
        "$command" ${registry[@]+"${registry[@]}"} "$@" <<< "$profile_input")" || return 1
    _models_table_load "$assignments"
}

_models_table_load() {
    eval "$1"
    _models_table_file="$MODELS_REGISTRY_PATH"
}

_models_cli_rows() {
    MODELS_LAUNCH_CONFIGURATION="${MODELS_LAUNCH_CONFIGURATION:-}" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" \
        cli-rows --family "$@"
}

_models_cli_value() {
    MODELS_LAUNCH_CONFIGURATION="${MODELS_LAUNCH_CONFIGURATION:-}" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-value --task "$1"
}

_models_cli_family() {
    MODELS_LAUNCH_CONFIGURATION="${MODELS_LAUNCH_CONFIGURATION:-}" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-family --task "$1" "${@:2}"
}

_agents_cli_function_family() {
    _models_cli_family "" || _models_cli_family interactive || _models_cli_family merge_branch
} 2>/dev/null

agents_role_key() {
    _models_registry_read _agents_role_key_from_table "$1.$2"
}

_agents_role_key_from_table() {
    local index
    for index in "${!_models_legacy_tasks[@]}"; do
        if [[ "${_models_legacy_tasks[index]}" == "$1" ]]; then
            printf '%s' "${_models_role_keys[index]}"
            return 0
        fi
    done
}

agents_resolve_profile() {
    _agents_resolve_task "" "" "$1" "${2:-}" "${3:-0}"
}

agents_set_role_profile() {
    local assignments
    assignments="$(MODELS_LAUNCH_CONFIGURATION="${MODELS_LAUNCH_CONFIGURATION:-}" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" \
        role-store --task "$1" --value "$2")" || return 1
    _models_table_load "$assignments"
}

# Rewrite the candidate before the existing registry writer saves it.
_models_apply_role_edits() {
    local candidate="$1" edits="$2" section="${3:-roles}"
    [[ -n "$edits" ]] || return 0
    if ! "$MODELS_CONFIG_DIR/../lib/py" - "$MODELS_CONFIG_DIR/../lib/package_root.py" "$candidate" "$edits" "$section" <<'PYTHON'
import sys
from pathlib import Path

with open(sys.argv[1]) as package_root:
    exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib.registry_rows import RowChange, replay, replay_role_edits

path = Path(sys.argv[2])
section = sys.argv[4]
changes = [RowChange(section, line.partition("=")[0], line if "=" in line else "")
           for line in sys.argv[3].splitlines()]
before = path.read_text(encoding="utf-8")
after = replay_role_edits(before, changes) if section == "roles" else replay(before, changes, False)
path.write_text(after, encoding="utf-8")
PYTHON
    then
        rm -f "$candidate"
        return 1
    fi
}

_agents_migrated_production() {
    [[ "$1" == production ]] && _models_config_roles_configured && ! _models_config_has_section production.claude
}

# Keep the active pair for its family. Family switches keep roles without a target pair.
_agents_role_profile_edits() {
    local family="$1" only="$2" agent="$3" output="$4" index task fn key pair target_pair
    local _role_profile_family _role_profile_pair _role_profile_active_family
    local edits=""
    AGENT_KEPT_ROLE_NOTICES=""
    _models_config_roles_configured || return 0
    for index in "${!_models_role_keys[@]}"; do
        task="${_models_legacy_tasks[index]}"
        fn="${task%%.*}"
        # Producer defaults have their own command and are outside a sweep.
        [[ -n "$only" || "$fn" != producer_defaults ]] || continue
        [[ -z "$only" || "$fn" == "$only" ]] || continue
        key="${_models_role_keys[index]}"
        _models_registry_command role-profile --task "$task" --registry "$MODELS_REGISTRY_PATH" || return 1
        if _agents_migrated_production "$fn"; then
            if [[ -n "$only" && -n "$agent" && "$family" == codex ]]; then
                _agents_pinned_error "$fn" claude
                return 1
            fi
            if [[ -z "$only" || "$family" == codex ]]; then
                if [[ -z "$agent" && -n "$_role_profile_family" && "$family" != "$_role_profile_family" ]]; then
                    AGENT_KEPT_ROLE_NOTICES+="# kept [roles] $key on $_role_profile_family: production starts on claude"$'\n'
                fi
                continue
            fi
        fi
        if [[ -z "$only" && -n "$agent" && "$fn" == design_roles ]] \
            && ! _models_config_has_section "$fn.claude" && ! _models_config_has_section "$fn.codex"; then
            continue
        fi
        if [[ -z "$_role_profile_family" ]] && ! _models_registry_has_key "$fn.$family" "${task#*.}"; then
            continue
        fi
        if [[ -z "$agent" && -z "$_role_profile_family" && "$family" == "$_role_profile_active_family" ]]; then
            continue
        fi
        pair="$_role_profile_pair"
        if [[ "$family" != "$_role_profile_family" ]]; then
            target_pair="$(_models_registry_get "$fn.$family" "${task#*.}")"
            if [[ -z "$target_pair" && -z "$agent" ]]; then
                AGENT_KEPT_ROLE_NOTICES+="# kept [roles] $key on $_role_profile_family: no $family pair for $task"$'\n'
                continue
            fi
            pair="${target_pair:-$pair}"
        fi
        if [[ -n "$agent" ]]; then
            pair="$agent${pair#"${pair%%:*}"}"
        fi
        if ! _agents_validate_pair "$task" "$family" "${pair%:}"; then
            printf 'ERROR: [roles] %s decides this profile. Use default_models.sh %s AGENT[:EFFORT].\n' "$key" "$task" >&2
            return 1
        fi
        [[ "$pair" == *:* ]] || pair="$pair:"
        edits+="$key=$family:$pair"$'\n'
    done
    printf -v "$output" '%s' "$edits"
}

_agents_shadowed_tasks() {
    local planned=$'\n'"${1:-}"$'\n' index key
    for index in "${!_models_role_keys[@]}"; do
        key="${_models_role_keys[index]}"
        if [[ "$planned" == *$'\n'"$key="* ]] || _models_registry_has_key roles "$key"; then
            printf ' %s' "${_models_legacy_tasks[index]}"
        fi
    done
    return 0
}

# Find functions whose legacy tasks all have role rows or planned role tier edits.
_agents_role_only_functions() {
    local only="${1:-}" index task fn key line seen=" " legacy_tasks
    local covered_rows="$2" tier_section="${3:-}" covered_roles=" "
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        key="${line%%=*}"
        if [[ "$tier_section" == roles ]]; then
            key="${key%.service_tier}.model"
        elif [[ "$tier_section" == role_service_tiers ]]; then
            key="$key.model"
        fi
        covered_roles+="$key "
    done <<< "$covered_rows"
    for index in "${!_models_role_keys[@]}"; do
        task="${_models_legacy_tasks[index]}"
        fn="${task%%.*}"
        [[ -n "$only" || "$fn" != producer_defaults ]] || continue
        [[ -z "$only" || "$fn" == "$only" ]] || continue
        key="${_models_role_keys[index]}"
        [[ "$covered_roles" == *" $key "* ]] || continue
        [[ "$seen" != *" $fn "* ]] || continue
        seen+="$fn "
        legacy_tasks="$(
            _models_config_section_values "$fn.codex"
            _models_config_section_values "$fn.claude"
            while IFS= read -r line; do
                [[ "$line" == "$fn".* ]] || continue
                printf '%s\n' "${line#*.}"
            done < <(_models_config_section_values assignments)
        )"
        while IFS= read -r line; do
            [[ -n "$line" ]] || continue
            key="$(_agents_role_key_from_table "$fn.${line%%=*}")"
            if [[ -z "$key" || "$covered_roles" != *" $key "* ]]; then
                continue 2
            fi
        done <<< "$legacy_tasks"
        printf ' %s' "$fn"
    done
}

_models_config_has_section() {
    _models_registry_read _models_table_has_section "$@"
}

_models_config_roles_configured() {
    _models_config_has_section roles
}

_models_table_has_section() {
    local want_section="$1" index keys
    if [[ "$want_section" == cli.codex || "$want_section" == cli.claude ]]; then
        keys="$(_models_cli_rows "${want_section#cli.}" --keys-only)" && [[ -n "$keys" ]]
        return $?
    fi
    for index in "${!_models_table_sections[@]}"; do
        if [[ "${_models_table_sections[index]}" == "$want_section" \
            && -z "${_models_table_keys[index]}" ]]; then
            return 0
        fi
    done
    return 1
}

_models_config_section_values() {
    _models_registry_read _models_table_section_values "$@"
}

_models_table_section_values() {
    local want_section="$1" index
    if [[ "$want_section" == cli.codex || "$want_section" == cli.claude ]]; then
        _models_cli_rows "${want_section#cli.}"
        return $?
    fi
    for index in "${!_models_table_sections[@]}"; do
        [[ "${_models_table_sections[index]}" == "$want_section" ]] || continue
        [[ -n "${_models_table_keys[index]}" ]] || continue
        printf '%s=%s\n' "${_models_table_keys[index]}" "${_models_table_values[index]}"
    done
    return 0
}

_agents_section_keys_inline() {
    _models_registry_read _agents_section_keys_inline_from_table "$@"
}

_agents_section_keys_inline_from_table() {
    local section="$1" line key first=1
    while IFS= read -r line; do
        key="${line%%=*}"
        if [[ "$first" -eq 1 ]]; then
            printf '%s' "$key"
            first=0
        else
            printf ', %s' "$key"
        fi
    done < <(_models_config_section_values "$section")
}

_models_registry_get() {
    _models_registry_read _models_table_get "$@"
}

_models_table_get() {
    local section="$1" key="$2" index
    for index in "${!_models_table_sections[@]}"; do
        [[ "${_models_table_sections[index]}" == "$section" ]] || continue
        [[ "${_models_table_keys[index]}" == "$key" ]] || continue
        printf '%s' "${_models_table_values[index]}"
        return 0
    done
    return 0
}

_models_registry_has_key() {
    _models_registry_read _models_table_has_key "$@"
}

_models_table_has_key() {
    local section="$1" key="$2" index keys
    if [[ "$section" == cli.codex || "$section" == cli.claude ]]; then
        keys="$(_models_cli_rows "${section#cli.}" --keys-only)" || return 1
        [[ $'\n'"$keys"$'\n' == *$'\n'"$key"$'\n'* ]]
        return $?
    fi
    for index in "${!_models_table_sections[@]}"; do
        [[ "${_models_table_sections[index]}" == "$section" ]] || continue
        [[ "${_models_table_keys[index]}" == "$key" ]] && return 0
    done
    return 1
}

_agents_function_families_inline() {
    _models_registry_read _agents_function_families_inline_from_table "$@"
}

_agents_function_families_inline_from_table() {
    local function="$1" family first=1
    for family in codex claude; do
        _models_config_has_section "$function.$family" || continue
        if [[ "$first" -eq 1 ]]; then
            printf '%s' "$family"
            first=0
        else
            printf ', %s' "$family"
        fi
    done
}

# Print the family a function must use to launch agents.
_agents_pinned_family() {
    _models_registry_read _agents_pinned_family_from_table "$@"
}

_agents_pinned_family_from_table() {
    local function="$1" family found=""
    if [[ "$function" == production ]] && _models_config_has_section production.claude; then
        printf '%s' claude
        return 0
    fi
    for family in codex claude; do
        _models_config_has_section "$function.$family" || continue
        [[ -n "$found" ]] && return 0
        found="$family"
    done
    [[ -z "$found" ]] || printf '%s' "$found"
}

_agents_pinned_error() {
    local function="$1" family="$2"
    if _agents_migrated_production "$function"; then
        echo "ERROR: units and showrunners start only on Claude until the pilot ends" >&2
    else
        echo "ERROR: '$function' runs only on $family: [$function.$family] is its only set." >&2
    fi
}

# Every family whose catalog lists <agent>, inline for error text. Agent names
# are disjoint across families, so exactly one match names a row's family and
# two means the catalogs collided and the caller must refuse rather than pick.
_agents_agent_families_inline() {
    _models_registry_read _agents_agent_families_inline_from_table "$@"
}

_agents_agent_families_inline_from_table() {
    local agent="$1" family first=1
    for family in codex claude; do
        if ! _models_registry_has_key "$family.agents" "$agent" \
            && ! _models_registry_has_key "$family.families" "$agent"; then
            continue
        fi
        if [[ "$first" -eq 1 ]]; then
            printf '%s' "$family"
            first=0
        else
            printf ', %s' "$family"
        fi
    done
}

# Every family with an agent catalog, inline for error text.
_agents_families_inline() {
    _models_registry_read _agents_families_inline_from_table "$@"
}

_agents_families_inline_from_table() {
    local family first=1
    for family in codex claude; do
        _models_config_has_section "$family.agents" || continue
        if [[ "$first" -eq 1 ]]; then
            printf '%s' "$family"
            first=0
        else
            printf ', %s' "$family"
        fi
    done
}

# The assignment a task resolves through today: an exact-task override if one
# exists, otherwise the function's.
_agents_active_family() {
    _models_registry_read _agents_active_family_from_table "$@"
}

_agents_active_family_from_table() {
    local function="$1" subtask="$2" family key _role_profile_active_family
    if [[ "$function" == cli ]]; then
        if [[ -z "$subtask" ]] && _models_config_roles_configured; then
            _agents_cli_function_family
        else
            _models_cli_family "$subtask"
        fi
        return $?
    fi
    key="$(_agents_role_key_from_table "$function.$subtask")"
    if [[ -n "$key" ]] && _models_config_roles_configured; then
        _models_registry_command role-profile --task "$function.$subtask" --registry "$MODELS_REGISTRY_PATH" || return 1
        printf '%s' "$_role_profile_active_family"
        return 0
    fi
    family="$(_models_registry_get assignments "$function.$subtask")"
    if [[ -z "$family" ]]; then
        family="$(_models_registry_get assignments "$function")"
    fi
    printf '%s' "$family"
}

_agents_effort_allowed() {
    local allowed="$1" effort="$2" item
    local old_ifs="$IFS"
    IFS=','
    for item in $allowed; do
        models_config_trim "$item" item
        if [[ "$item" == "$effort" ]]; then
            IFS="$old_ifs"
            return 0
        fi
    done
    IFS="$old_ifs"
    return 1
}

# Resolve a family through its provider catalog. Preserve a full model id.
_agents_model_slug() {
    _models_registry_read _agents_model_slug_from_table "$@"
}

_agents_model_slug_from_table() {
    local family="$1" word="$2" model cache_text catalog minimum version program
    if ! _models_registry_has_key "$family.families" "$word"; then
        printf '%s' "$word"
        return 0
    fi
    if [[ "${_models_frozen_catalog:-0}" == 1 ]]; then
        _models_registry_get "$family.families" "$word"
        return 0
    fi
    if [[ "$family" == "claude" ]]; then
        local -a catalogs=()
        for catalog in "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/cache/model-catalog/"*-cc.json; do
            [[ ! -f "$catalog" ]] || catalogs+=("$catalog")
        done
        if [[ ${#catalogs[@]} -gt 0 ]] && cache_text="$(jq -ers --arg word "$word" '
            max_by(.fetchedAt) | .catalog.config
            | .provider_alias_targets[$word].default as $target
            | select($target | type == "string" and length > 0)
            | [$target, ([.models[]? | select(.id == $target)
                | .min_claude_code_version][0] // "")] | @tsv
        ' "${catalogs[@]}" 2>/dev/null)" \
            && program="$(_agents_program claude 2>/dev/null)" \
            && version="$("$program" --version 2>/dev/null)"; then
            IFS=$'\t' read -r model minimum <<< "$cache_text"
            version="${version%%[[:space:]]*}"
            if jq -en --arg installed "$version" --arg minimum "$minimum" '
                def version: select(test("^[0-9]+(\\.[0-9]+)*$")) | split(".") | map(tonumber);
                [($installed | version), (($minimum | select(length > 0)) // "0" | version)]
                | select(length == 2)
                | (map(length) | max) as $length
                | map(. + [range(length; $length) | 0])
                | .[0] >= .[1]
            ' >/dev/null 2>&1; then
                printf '%s' "$model"
                return 0
            fi
        fi
        _models_registry_get "$family.families" "$word"
        return 0
    fi
    if [[ "$family" != "codex" ]]; then
        _models_registry_get "$family.families" "$word"
        return 0
    fi
    cache_text="$("$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/codex_models_cache.py" \
        "$CODEX_MODELS_CACHE_FILE")" || return 1
    if model="$(jq -er --arg family "$word" \
        --arg catalog "$(_models_config_section_values codex.agents)" '
        ($catalog | split("\n") | map(split("=")[0])) as $known_slugs
        |
        [.models[]
            | select(.visibility == "list")
            | .slug | select(type == "string") | . as $slug
            | select($known_slugs | index($slug))
            | capture("^gpt-(?<version>[0-9]+(?:\\.[0-9]+)*)-(?<family>[a-z][a-z0-9_-]*)$")
            | select(.family == $family)
            | . + {slug: $slug, version_numbers: (.version | split(".") | map(tonumber))}]
        | max_by([.version_numbers, .slug])
        | select(. != null)
        | .slug
    ' <<< "$cache_text" 2>/dev/null)" && [[ -n "$model" ]]; then
        printf '%s' "$model"
        return 0
    fi
    echo "no Codex model for '$word' in ~/.codex/models_cache.json; run codex once to refresh the cache, or name the full slug" >&2
    return 1
}

_agents_validate_pair() {
    _models_registry_read _agents_validate_pair_from_table "$@"
}

_agents_validate_pair_from_table() {
    local context="$1" family="$2" pair="$3"
    local word model effort allowed_efforts allowed_agents

    word="${pair%%:*}"
    if [[ "$family" == "claude" ]]; then
        model="$word"
    else
        model="$(_agents_model_slug "$family" "$word")" || return 1
    fi
    effort=""
    if [[ "$pair" == *:* ]]; then
        effort="${pair#*:}"
        if [[ -z "$effort" ]]; then
            echo "ERROR: [$context] effort must not be empty after ':'." >&2
            return 1
        fi
    fi

    if ! _models_registry_has_key "$family.agents" "$model"; then
        allowed_agents="$(_agents_section_keys_inline "$family.agents")"
        echo "ERROR: [$context] agent '$model' is not allowed for family '$family'." >&2
        echo "       Allowed agents in $MODELS_REGISTRY_PATH [$family.agents]: $allowed_agents" >&2
        return 1
    fi
    allowed_efforts="$(_models_registry_get "$family.agents" "$model")"
    if [[ -n "$effort" ]] && ! _agents_effort_allowed "$allowed_efforts" "$effort"; then
        echo "ERROR: [$context] effort '$effort' is not allowed for agent '$model'." >&2
        echo "       Allowed efforts in $MODELS_REGISTRY_PATH [$family.agents] $model: $allowed_efforts" >&2
        return 1
    fi

    AGENT_MODEL="$model"
    AGENT_WORD="$word"
    AGENT_EFFORT="$effort"
}

agents_resolve() {
    _agents_resolve_task "$1"
}

agents_resolve_claude_launcher() {
    agents_resolve "$1" || return $?
    if [[ "$AGENT_FAMILY" != claude ]]; then
        printf '%s: Codex workers must use assign.sh.\n' "$2" >&2
        return 2
    fi
}

_agents_resolve_task() {
    if [[ -n "${_models_table_file:-}" && "$_models_table_file" == "${MODELS_REGISTRY_PATH:-}" ]]; then
        _agents_resolve_task_from_table --reuse "$@"
    else
        _models_registry_scope --profile-launch "$@"
    fi
}

_agents_resolve_task_from_table() {
    local mode="$1" task="$2" family="${3:-}" key="${4:-}" default_key="${5:-}" unique_name="${6:-0}" index
    local _role_profile_task="" _role_profile_family="" _role_profile_pair="" _role_profile_key="" _role_profile_tier=""
    local -a arguments=(--task "$task")
    [[ -z "$family" ]] || arguments+=(--family "$family")
    [[ -z "$key" ]] || arguments+=(--role-key "$key" --role-default-key "$default_key")
    [[ "$unique_name" != 1 ]] || arguments+=(--unique-name)
    if [[ "$mode" == --launch ]]; then
        _models_registry_parse --launch "${arguments[@]}" || return 1
    elif [[ "${local_role_profile_checked:-0}" != 1 ]] && _models_config_roles_configured &&
        [[ -n "$key" || -n "$(_agents_role_key_from_table "$task")" ]]; then
        _models_registry_command role-profile --registry "$MODELS_REGISTRY_PATH" "${arguments[@]}" || return 1
    fi
    if [[ -n "$_role_profile_task" ]]; then
        task="$_role_profile_task"
        local local_role_service_tier="$_role_profile_tier"
        if [[ -n "$_role_profile_family" ]]; then
            _agents_resolve_pair "$task" "$_role_profile_family" "$_role_profile_pair" "$_role_profile_key"
            return $?
        fi
    elif [[ -n "$key" ]]; then
        default_key="${default_key:-${key%%.*}}"
        default_key="${default_key%.model}.model"
        key="${key%.model}.model"
        for index in "${!_models_role_keys[@]}"; do
            if [[ "${_models_role_keys[index]}" == "$key" || "${_models_role_keys[index]}" == "$default_key" ]]; then
                task="${_models_legacy_tasks[index]}"
                break
            fi
        done
        [[ -n "$task" ]] || return 1
    fi
    if [[ -n "$family" ]]; then
        _agents_resolve_in_family_from_table "$task" "$family"
    else
        _agents_resolve_from_table "$task"
    fi
}

_agents_resolve_from_table() {
    local task="$1" function subtask family configured

    function="${task%%.*}"
    subtask="${task#*.}"
    if [[ -z "$function" || -z "$subtask" || "$task" == "$function" || "$subtask" == *.* ]]; then
        echo "ERROR: task '$task' must have exactly two segments: <function>.<subtask>." >&2
        return 1
    fi

    if [[ "$function" == cli ]]; then
        family="$(_models_cli_family "$subtask")" || return 1
        _agents_resolve_in_family_from_table "$task" "$family"
        return $?
    fi
    family="$(_models_registry_get assignments "$task")"
    if [[ -z "$family" ]]; then
        family="$(_models_registry_get assignments "$function")"
    fi
    if [[ -z "$family" ]]; then
        configured="$(_agents_section_keys_inline assignments)"
        echo "ERROR: [$task] no [assignments] entry for '$function'." >&2
        echo "       Configured assignments in $MODELS_REGISTRY_PATH: $configured" >&2
        return 1
    fi
    _agents_resolve_in_family_from_table "$task" "$family"
}

# The part of resolution that follows family selection: section, row, pair.
_agents_resolve_in_family() {
    _agents_resolve_task "$@"
}

_agents_resolve_in_family_from_table() {
    local task="$1" family="$2" function subtask section pair configured allowed_families

    function="${task%%.*}"
    subtask="${task#*.}"
    section="$function.$family"
    if [[ "$function" == cli ]]; then
        pair="$(_models_cli_value "$subtask.$family.model")" || return 1
        _agents_resolve_pair "$task" "$family" "$pair"
        return $?
    fi
    if [[ "$family" == codex ]] && _agents_migrated_production "$function"; then
        _agents_pinned_error "$function" claude
        return 1
    fi
    if ! _models_config_has_section "$section"; then
        allowed_families="$(_agents_function_families_inline "$function")"
        echo "ERROR: [$task] missing set section [$section] in $MODELS_REGISTRY_PATH." >&2
        echo "       Allowed families with a configured set: $allowed_families" >&2
        return 1
    fi
    pair="$(_models_registry_get "$section" "$subtask")"
    if [[ -z "$pair" ]]; then
        configured="$(_agents_section_keys_inline "$section")"
        echo "ERROR: [$task] missing sub-task '$subtask' in [$section]." >&2
        echo "       Allowed sub-tasks: $configured" >&2
        return 1
    fi

    _agents_resolve_pair "$task" "$family" "$pair"
}

_agents_resolve_pair() {
    local task="$1" family="$2" pair="$3"
    AGENT_FAMILY="$family"
    _agents_validate_pair "$task" "$family" "$pair" || return 1
    _agents_resolve_service_tier "$task" "$family" "${4:-}" || return 1
    _agents_resolve_claude_account "$task" "$family"
}

# The account a claude launch runs on, read from the function's options section
# as `claude_account`: `workers` (the default) takes the workers pool, and
# `caller` keeps the caller's own account. A row's own `claude_account.<subtask>`
# beats the function's key. A codex task carries none.
_agents_resolve_claude_account() {
    _models_registry_read _agents_resolve_claude_account_from_table "$@"
}

_agents_resolve_claude_account_from_table() {
    local task="$1" family="$2" function account

    AGENT_CLAUDE_ACCOUNT=""
    [[ "$family" == "claude" ]] || return 0
    function="${task%%.*}"
    account="$(_models_registry_get "$function.options" "claude_account.${task#*.}")"
    [[ -n "$account" ]] || account="$(_models_registry_get "$function.options" claude_account)"
    case "$account" in
        '') AGENT_CLAUDE_ACCOUNT="workers" ;;
        workers|caller) AGENT_CLAUDE_ACCOUNT="$account" ;;
        *)
            echo "ERROR: [$task] claude_account '$account' in [$function.options] is not a launch account." >&2
            echo "       Allowed values: workers, caller" >&2
            return 1
            ;;
    esac
}

# The speed tier is a codex setting, read from the function's options section as
# `codex_service_tier`, so a claude agent never carries one: Claude's fast mode
# bills extra usage. An absent key leaves it empty, and the launch then inherits
# `service_tier` from ~/.codex/config.toml. Codex drops a tier it does not
# recognise without a word and runs at standard speed, so an unknown value is
# refused here instead.
# A row's own `codex_service_tier.<subtask>` beats the function's key.
# `pace` hands the choice to ~/.claude/scripts/whoami/codex_pacer.py, which the
# agent-sessions timer runs every two minutes: each launch takes the tier it last
# wrote, and default once that is over ten minutes old or missing (the Mac has no
# pacer, so there `pace` is default).
_agents_stored_service_tier() {
    _models_registry_read _agents_stored_service_tier_from_table "$@"
}

_agents_stored_service_tier_from_table() {
    local function="$1" subtask="$2" key="${3:-}" tier default_key _role_profile_tier
    local -a role_args=()
    if [[ "$function" == cli ]]; then
        if [[ "${local_cli_service_tier+x}" == x ]]; then
            printf '%s' "$local_cli_service_tier"
            return 0
        fi
        MODELS_LAUNCH_CONFIGURATION="${MODELS_LAUNCH_CONFIGURATION:-}" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-tier --task "$subtask"
        return $?
    fi
    if [[ "${local_role_service_tier+x}" == x ]]; then
        printf '%s' "$local_role_service_tier"
        return 0
    fi
    default_key="$(_agents_role_key_from_table "$function.$subtask")"
    if _models_config_roles_configured && [[ -n "$key" || -n "$default_key" ]]; then
        [[ -z "$key" ]] || role_args=(--role-key "$key")
        _models_registry_command role-profile --task "$function.$subtask" --registry "$MODELS_REGISTRY_PATH" \
            ${role_args[@]+"${role_args[@]}"} || return 1
        printf '%s' "$_role_profile_tier"
        return 0
    fi
    if [[ -n "$default_key" ]]; then
        tier="$(_models_registry_get roles "${default_key%.model}.service_tier")"
        if [[ -z "$tier" && "$default_key" == worker.* ]]; then
            tier="$(_models_registry_get roles worker.service_tier)"
        fi
        if [[ -n "$tier" ]]; then
            printf '%s' "$tier"
            return 0
        fi
    fi
    tier="$(_models_registry_get "$function.options" "codex_service_tier.$subtask")"
    [[ -n "$tier" ]] || tier="$(_models_registry_get "$function.options" codex_service_tier)"
    printf '%s' "$tier"
}

_agents_resolve_service_tier() {
    _models_registry_read _agents_resolve_service_tier_from_table "$@"
}

_agents_resolve_service_tier_from_table() {
    local task="$1" family="$2" function tier

    AGENT_SERVICE_TIER=""
    AGENT_SERVICE_TIER_PACED=""
    [[ "$family" == "codex" ]] || return 0
    function="${task%%.*}"
    tier="$(_agents_stored_service_tier "$function" "${task#*.}" "${3:-}")" || return 1
    case "$tier" in
        ''|fast|flex|default) AGENT_SERVICE_TIER="$tier" ;;
        pace)
            AGENT_SERVICE_TIER="$(_agents_pace_tier)"
            AGENT_SERVICE_TIER_PACED="yes"
            ;;
        *)
            echo "ERROR: [$task] codex_service_tier '$tier' in [$function.options] is not a codex service tier." >&2
            echo "       Allowed values: fast, flex, default, pace" >&2
            return 1
            ;;
    esac
}

# The pacer's current decision, fast or default; default when it is stale or absent.
_agents_pace_tier() {
    local tier=""
    if [[ -n "$(find "$CODEX_PACER_TIER_FILE" -mmin -10 2>/dev/null)" ]]; then
        read -r tier < "$CODEX_PACER_TIER_FILE" || true
    fi
    case "$tier" in
        fast) printf 'fast' ;;
        *) printf 'default' ;;
    esac
}

# The top-level `service_tier` in ~/.codex/config.toml: what a codex row with no
# registry tier runs at. Empty when the Codex config sets none.
_agents_codex_config_tier() {
    local line
    [[ -f "$CODEX_CONFIG_FILE" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        models_config_trim "${line%%#*}" line
        [[ "$line" == \[* ]] && return 0
        if [[ "$line" =~ ^service_tier[[:space:]]*=[[:space:]]*\"?([^\"]*)\"?$ ]]; then
            printf '%s' "${BASH_REMATCH[1]}"
            return 0
        fi
    done < "$CODEX_CONFIG_FILE"
}

# A running Codex turn uses only the registry. An empty setting means default.
# A task without a row uses only the function's setting.
agents_turn_service_tier() {
    _models_registry_read _agents_turn_service_tier_from_table "$@"
}

_agents_turn_service_tier_from_table() {
    local task="${1:-delegate}"
    [[ "$task" == *.* ]] || task="$task."
    _agents_resolve_service_tier "$task" codex || return
    printf '%s' "${AGENT_SERVICE_TIER:-default}"
}

# A row's tier as /default_models shows it: `-` for claude, which never takes one; the
# registry tier for codex, `pace(<its current decision>)`, or
# `inherit(<config.toml tier>)` when there is none.
_agents_tier_display() {
    local family="$1" tier="$2"
    if [[ "$family" != "codex" ]]; then
        printf '%s' '-'
    elif [[ "$tier" == "pace" ]]; then
        printf 'pace(%s)' "$(_agents_pace_tier)"
    elif [[ -n "$tier" ]]; then
        printf '%s' "$tier"
    else
        tier="$(_agents_codex_config_tier)"
        printf 'inherit%s' "${tier:+($tier)}"
    fi
}

_agents_print_resolved() {
    _models_registry_read _agents_print_resolved_from_table "$@"
}

_agents_print_resolved_from_table() {
    local tier="$AGENT_SERVICE_TIER" word_field="" active="${2:-}"
    if _models_registry_has_key "$AGENT_FAMILY.families" "$AGENT_WORD"; then
        word_field=" word=$AGENT_WORD"
    fi
    [[ -n "${AGENT_SERVICE_TIER_PACED:-}" ]] && tier="pace"
    printf 'task=%s family=%s agent=%s effort=%s%s tier=%s%s\n' \
        "$1" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "${active:+ active=$active}" \
        "$(_agents_tier_display "$AGENT_FAMILY" "$tier")" "$word_field"
}

agents_resolve_print() {
    _models_registry_read _agents_resolve_print_from_table "$@"
}

_agents_resolve_print_from_table() {
    local task="$1"
    agents_resolve "$task" || return 1
    _agents_print_resolved "$task"
}

_agents_resolve_print_in_family() {
    _models_registry_read _agents_resolve_print_in_family_from_table "$@"
}

_agents_resolve_print_in_family_from_table() {
    local task="$1" family="$2"
    AGENT_FAMILY="$family"
    _agents_resolve_in_family "$task" "$family" || return 1
    _agents_print_resolved "$task"
}

# Print one function's rows in one family, skipping sub-tasks an exact-task
# assignment override shadows (those print once, from their own key).
_agents_list_function_rows() {
    _models_registry_read _agents_list_function_rows_from_table "$@"
}

_agents_list_function_rows_from_table() {
    local function="$1" family="$2" role_tasks="${3:-}" line subtask
    while IFS= read -r line; do
        subtask="${line%%=*}"
        if [[ "$role_tasks" == *" $function.$subtask "* ]]; then
            continue
        fi
        if [[ -n "$(_models_registry_get assignments "$function.$subtask")" ]]; then
            continue
        fi
        _agents_resolve_print_in_family "$function.$subtask" "$family" || return 1
    done < <(_models_config_section_values "$function.$family")
}

agents_list_assignments() {
    _models_registry_read _agents_list_assignments_from_table "$@"
}

_agents_list_assignments_from_table() {
    local filter="${1:-}" assignment key family matched=0 role_tasks
    _agents_list_role_rows "$filter" "" role_tasks || return 1
    [[ "$role_tasks" == " " ]] || matched=1
    while IFS= read -r assignment; do
        key="${assignment%%=*}"
        models_config_trim "${assignment#*=}" family
        if [[ -n "$filter" && "$key" != "$filter" && "$key" != "$filter".* ]]; then
            continue
        fi
        matched=1
        if [[ "$key" == *.* ]]; then
            if [[ "$role_tasks" == *" $key "* ]]; then
                continue
            fi
            agents_resolve_print "$key" || return 1
            continue
        fi
        _agents_list_function_rows "$key" "$family" "$role_tasks" || return 1
    done < <(_models_config_section_values assignments)
    if [[ -z "$filter" || "$filter" == cli ]] && ! _models_registry_has_key assignments cli; then
        for task in interactive merge_branch; do
            _models_cli_family "$task" >/dev/null 2>&1 || continue
            matched=1
            agents_resolve_print "cli.$task" || return 1
        done
    fi
    if [[ -n "$filter" && "$matched" -eq 0 ]]; then
        echo "ERROR: no [assignments] entry for '$filter'." >&2
        echo "       Configured assignments in $MODELS_REGISTRY_PATH: $(_agents_section_keys_inline assignments)" >&2
        return 1
    fi
}

_agents_list_role_rows() {
    local filter="$1" active="$2" tasks_output="$3" families_output="${4:-}"
    local task tasks=" " families=""
    local _role_profile_task _role_profile_family _role_profile_active_family _role_profile_pair
    local _role_profile_key _role_profile_tier local_role_service_tier
    if _models_config_roles_configured; then
        for task in "${_models_legacy_tasks[@]}"; do
            [[ -z "$filter" || "$filter" == "${task%%.*}" || "$filter" == "$task" ]] || continue
            _models_registry_command role-profile --task "$task" --registry "$MODELS_REGISTRY_PATH" || return 1
            [[ -n "$_role_profile_family" ]] || continue
            local_role_service_tier="$_role_profile_tier"
            _agents_resolve_pair "$task" "$_role_profile_family" "$_role_profile_pair" "$_role_profile_key" || return 1
            _agents_print_resolved "$task" "$active"
            tasks+="$task "
            families+=" $AGENT_FAMILY"
        done
    fi
    printf -v "$tasks_output" '%s' "$tasks"
    [[ -z "$families_output" ]] || printf -v "$families_output" '%s' "$families"
}

# Print every family's rows for one function, then a comment naming the
# active family (plus any per-subtask assignment overrides).
agents_list_function() {
    _models_registry_read _agents_list_function_from_table "$@"
}

_agents_list_function_from_table() {
    local function="$1" active family line key subtask pair model effort overrides=""
    local row_family row_active tier word_field resolved_model role_tasks live_families

    active="$(_models_registry_get assignments "$function")"
    _agents_list_role_rows "$function" yes role_tasks live_families || return 1
    if [[ -z "$active" && "$function" == cli ]]; then
        active="$(_models_cli_family interactive 2>/dev/null)" || active="$(_models_cli_family merge_branch 2>/dev/null)"
    fi
    if [[ -z "$active" && "$role_tasks" == " " ]]; then
        echo "ERROR: no [assignments] entry for '$function'." >&2
        echo "       Configured assignments in $MODELS_REGISTRY_PATH: $(_agents_section_keys_inline assignments)" >&2
        return 1
    fi
    for family in codex claude; do
        _models_config_has_section "$function.$family" || continue
        while IFS= read -r line; do
            subtask="${line%%=*}"
            [[ "$role_tasks" != *" $function.$subtask "* || "$function" == direct ]] || continue
            row_family="$(_agents_active_family "$function" "$subtask")" || row_family=""
            if [[ "$role_tasks" == *" $function.$subtask "* && "$row_family" == "$family" ]]; then
                continue
            fi
            [[ -n "$active" || -n "$row_family" ]] || continue
            models_config_trim "${line#*=}" pair
            model="${pair%%:*}"
            word_field=""
            if _models_registry_has_key "$family.families" "$model"; then
                word_field=" word=$model"
                if resolved_model="$(_agents_model_slug "$family" "$model" 2>&1)"; then
                    model="$resolved_model"
                else
                    model="$model (unresolved: $resolved_model)"
                fi
            fi
            effort=""
            [[ "$pair" == *:* ]] && effort="${pair#*:}"
            if [[ "$row_family" == "$family" ]]; then
                row_active="yes"
                live_families="$live_families $family"
            else
                row_active="no"
            fi
            tier=""
            [[ "$family" == "codex" ]] && tier="$(_agents_stored_service_tier "$function" "$subtask")"
            tier="$(_agents_tier_display "$family" "$tier")"
            printf 'task=%s family=%s agent=%s effort=%s active=%s tier=%s%s\n' \
                "$function.$subtask" "$family" "$model" "$effort" "$row_active" "$tier" "$word_field"
        done < <(_models_config_section_values "$function.$family")
    done
    while IFS= read -r line; do
        key="${line%%=*}"
        [[ "$key" == "$function".* ]] || continue
        [[ "$role_tasks" != *" $key "* ]] || continue
        models_config_trim "${line#*=}" pair
        overrides="$overrides, ${key#"$function".}=$pair"
    done < <(_models_config_section_values assignments)
    if [[ "$role_tasks" != " " ]]; then
        case "${live_families# }" in
            *codex*claude*|*claude*codex*) active="mixed" ;;
            *) active="${live_families# }"; active="${active%% *}" ;;
        esac
    fi
    if [[ -n "$overrides" ]]; then
        echo "# current family: $active (overrides:${overrides#,})"
    else
        echo "# current family: $active"
    fi
}

agents_set_assignment() {
    if [[ "${3:-}" == --quota-worker ]]; then
        local family="$2"
        shift 3
        models_registry_edit _agents_set_worker_assignments "$family" "$@"
    else
        models_registry_edit _agents_set_assignment "$@"
    fi
}

_agents_set_worker_assignments() {
    local family="$1" index key task current pair tmp_file edits="" saved_codex="" current_family
    local row assignment setting cli_edits=""
    local -a cli_changes=()
    shift
    for index in "${!_models_role_keys[@]}"; do
        task="${_models_legacy_tasks[index]}"
        [[ "$task" == direct.* ]] || continue
        key="${_models_role_keys[index]}"
        [[ " $* " == *" ${key%.model} "* ]] || continue
        current="$(_models_registry_get roles "$key")"
        [[ -n "$current" ]] || current="$(_models_registry_get roles worker.model)"
        current_family="${current%%:*}"
        if [[ -z "$current_family" ]]; then
            current_family="$(_models_registry_get assignments "$task")"
            [[ -n "$current_family" ]] || current_family="$(_models_registry_get assignments direct)"
        fi
        [[ -n "$current_family" && "$current_family" != "$family" ]] || continue
        task="${task#direct.}"
        pair="$(_models_registry_get "direct.$family" "$task")"
        _agents_validate_pair "direct.$task" "$family" "${pair%:}" || return 1
        [[ "$pair" == *:* ]] || pair+=:
        edits+="$key=$family:$pair"$'\n'
        if [[ "$family" == claude && -n "$current" ]]; then
            current="${current#codex:}"
            current="${current%:}"
            if [[ "$current" != "$(_models_registry_get direct.codex "$task")" ]]; then
                saved_codex+="$task=$current"$'\n'
            fi
        fi
    done
    # Legacy recovery leaves the CLI family on Claude.
    if [[ "$family" == claude && -z "$(_agents_pinned_family cli)" ]]; then
        for task in interactive merge_branch; do
            if { _models_registry_has_key assignments "cli.$task" || _models_registry_has_key quota_recovery "cli.$task"; } \
                && ! _models_registry_has_key cli.claude "$task"; then
                echo "ERROR: cannot assign 'cli.$task' to 'claude': [cli.claude] has no row '$task'." >&2
                return 1
            fi
        done
        while IFS= read -r row; do
            assignment="${row%%=*}"
            [[ "$assignment" == cli || "$assignment" == cli.* ]] || continue
            cli_edits+="$assignment=claude"$'\n'
        done < <(_models_config_section_values assignments)
        for assignment in cli cli.interactive cli.merge_branch; do
            setting="$(_models_registry_get quota_recovery "$assignment")"
            [[ -n "$setting" ]] || continue
            [[ ${#cli_changes[@]} -ne 0 ]] || cli_changes=("$family")
            cli_changes+=("$setting")
        done
    fi
    [[ -n "$edits$cli_edits${cli_changes[0]:-}" ]] || return 0
    tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    models_registry_text > "$tmp_file"
    _models_apply_role_edits "$tmp_file" "$edits" || return $?
    _models_apply_role_edits "$tmp_file" "$saved_codex" direct.codex || return $?
    _models_apply_role_edits "$tmp_file" "$cli_edits" assignments || return $?
    _models_registry_store_with_cli "$tmp_file" "set worker assignments to $family" quota \
        --keep-quota-overrides "${cli_changes[@]}"
}

agents_finish_quota_recovery() { models_registry_edit _agents_finish_quota_recovery "$@"; }

_agents_finish_quota_recovery() {
    local group="$1" task edits="" candidate
    shift
    _models_config_roles_configured || return 0
    if [[ "$group" == direct ]] && _models_registry_has_key quota_recovery direct; then
        edits+=$'direct=codex\n'
    fi
    for task in "$@"; do
        _models_registry_has_key quota_recovery "$task" && edits+="$task"$'\n'
    done
    [[ -n "$edits" ]] || return 0
    candidate="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    models_registry_text > "$candidate"
    _models_apply_role_edits "$candidate" "$edits" quota_recovery || return $?
    models_registry_store "$candidate" "finish quota recovery"
}

_agents_set_assignment() {
    local function="$1" family="$2" section line subtask pair tmp_file allowed_families pinned
    local role_edits="" role_only shadowed=" "
    AGENT_KEPT_ROLE_NOTICES=""

    if [[ -z "$function" || "$function" == *.* ]]; then
        echo "ERROR: assignment function must be one segment; got '$function'." >&2
        return 1
    fi
    pinned="$(_agents_pinned_family "$function")"
    if [[ "${3:-}" == --include-roles ]] && _models_config_has_section "$family.agents"; then
        _agents_role_profile_edits "$family" "$function" "" role_edits || return 1
        role_only="$(_agents_role_only_functions "$function" "$(_models_config_section_values roles)"$'\n'"$role_edits")" || return 1
        shadowed="$(_agents_shadowed_tasks "$role_edits") " || return 1
        if [[ -n "$role_edits" || -n "$AGENT_KEPT_ROLE_NOTICES" ]] && {
            [[ -n "$role_only" || ( -n "$pinned" && "$family" != "$pinned" ) ]] \
                || ! _models_registry_has_key assignments "$function";
        }; then
            tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
            models_registry_text > "$tmp_file"
            _models_apply_role_edits "$tmp_file" "$role_edits" || return $?
            models_registry_store "$tmp_file" "set $function assignment to $family"
            return $?
        fi
    fi
    if [[ -n "$pinned" && "$family" != "$pinned" ]]; then
        _agents_pinned_error "$function" "$pinned"
        return 1
    fi
    section="$function.$family"
    if ! _models_config_has_section "$section"; then
        allowed_families="$(_agents_function_families_inline "$function")"
        echo "ERROR: cannot assign '$function' to '$family': missing [$section]." >&2
        echo "       Allowed families with a configured set: $allowed_families" >&2
        return 1
    fi
    while IFS= read -r line; do
        subtask="${line%%=*}"
        [[ "$shadowed" != *" $function.$subtask "* ]] || continue
        pair="${line#*=}"
        if ! _agents_validate_pair "$function.$subtask" "$family" "$pair"; then
            echo "ERROR: assignment rejected because [$section] row '$subtask' is invalid." >&2
            return 1
        fi
    done < <(_models_config_section_values "$section")

    if [[ "$function" == cli && "${3:-}" == --include-roles ]] && _models_config_roles_configured; then
        _models_cli_edit cli-check set "/default_models cli $family" family "$family" || return $?
        _models_cli_edit cli-save set "/default_models cli $family" family "$family"
        return $?
    fi

    tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    if ! awk -v fn="$function" -v fam="$family" '
        /^\[assignments\]/ { in_section = 1; print; next }
        /^\[/ { in_section = 0; print; next }
        in_section && index($0, fn "=") == 1 {
            print fn "=" fam
            found = 1
            next
        }
        { print }
        END { if (!found) exit 2 }
    ' <(models_registry_text) > "$tmp_file"; then
        rm -f "$tmp_file"
        echo "ERROR: no [assignments] entry for '$function'; $MODELS_REGISTRY_PATH was not changed." >&2
        return 1
    fi
    _models_apply_role_edits "$tmp_file" "$role_edits" || return $?
    models_registry_store "$tmp_file" "set $function assignment to $family" || return $?
}

_agents_operator_assignment_rows() {
    local family
    _models_config_section_values assignments
    if [[ "$1" == --include-roles ]] && _models_config_roles_configured \
        && ! _models_registry_has_key assignments cli \
        && family="$(_agents_cli_function_family)"; then
        printf 'cli=%s\n' "$family"
    fi
}

# Switch every [assignments] entry — functions and any exact-task overrides —
# to one family. Validated wholesale first, so a switch that would leave any
# task unresolvable is rejected before a single line is written.
agents_set_all_assignments() { models_registry_edit _agents_set_all_assignments "$@"; }

_agents_set_all_assignments() {
    local family="$1" line key fn subtask section row pinned seen="" tmp_file
    local role_edits="" role_only=" " shadowed=" "
    local -a cli_changes=()
    AGENT_KEPT_FUNCTIONS=""
    AGENT_KEPT_ROLE_NOTICES=""

    if [[ -z "$family" ]] || ! _models_config_has_section "$family.agents"; then
        echo "ERROR: unknown family '$family'." >&2
        echo "       Configured families in $MODELS_REGISTRY_PATH: $(_agents_families_inline)" >&2
        return 1
    fi
    # Quota fallback passes just a family. It records only [assignments] changes.
    if [[ "${2:-}" == --include-roles ]]; then
        _agents_role_profile_edits "$family" "" "" role_edits || return 1
        role_only="$(_agents_role_only_functions "" "$(_models_config_section_values roles)"$'\n'"$role_edits") " || return 1
        shadowed="$(_agents_shadowed_tasks "$role_edits") " || return 1
    fi
    while IFS= read -r line; do
        key="${line%%=*}"
        fn="${key%%.*}"
        [[ "$role_only" != *" $fn "* ]] || continue
        [[ "$shadowed" != *" $key "* ]] || continue
        pinned="$(_agents_pinned_family "$fn")"
        if [[ -n "$pinned" ]]; then
            case " $AGENT_KEPT_FUNCTIONS " in
                *" $fn "*) ;;
                *) AGENT_KEPT_FUNCTIONS="${AGENT_KEPT_FUNCTIONS:+$AGENT_KEPT_FUNCTIONS }$fn" ;;
            esac
            continue
        fi
        section="$fn.$family"
        if ! _models_config_has_section "$section"; then
            echo "ERROR: cannot assign '$fn' to '$family': missing [$section]." >&2
            echo "       Allowed families with a configured set: $(_agents_function_families_inline "$fn")" >&2
            return 1
        fi
        if [[ "$key" == *.* ]]; then
            subtask="${key#*.}"
            if ! _models_registry_has_key "$section" "$subtask"; then
                echo "ERROR: cannot assign '$key' to '$family': [$section] has no row '$subtask'." >&2
                echo "       Allowed sub-tasks: $(_agents_section_keys_inline "$section")" >&2
                return 1
            fi
        fi
        case " $seen " in
            *" $section "*) continue ;;
        esac
        seen="$seen $section"
        while IFS= read -r row; do
            [[ "$shadowed" != *" $fn.${row%%=*} "* ]] || continue
            if ! _agents_validate_pair "$fn.${row%%=*}" "$family" "${row#*=}"; then
                echo "ERROR: switch rejected because [$section] row '${row%%=*}' is invalid." >&2
                return 1
            fi
        done < <(_models_config_section_values "$section")
        if [[ "$fn" == cli && "${2:-}" == --include-roles ]] && _models_config_roles_configured; then
            cli_changes=(family-sweep "$family")
        fi
    done < <(_agents_operator_assignment_rows "${2:-}")

    tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    if ! awk -v fam="$family" -v role_only="$role_only" -v shadowed="$shadowed" \
        -v roles="${role_edits:+yes}${AGENT_KEPT_ROLE_NOTICES:+yes}" -v cli="${cli_changes[0]:-}" \
        -v kept=" $AGENT_KEPT_FUNCTIONS " '
        /^\[/ {
            in_section = ($0 == "[assignments]")
            print
            next
        }
        in_section {
            content = $0
            hash = index(content, "#")
            before_comment = hash ? substr(content, 1, hash - 1) : content
            equals = index(before_comment, "=")
            if (equals) {
                found = 1
                key = substr(before_comment, 1, equals - 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
                if (index(shadowed, " " key " ") > 0) { print; next }
                sub(/\..*/, "", key)
                if ((cli && key == "cli") || index(kept, " " key " ") > 0 ||
                    index(role_only, " " key " ") > 0) { print; next }
                match(before_comment, /[[:space:]]*$/)
                spacing = substr(before_comment, RSTART)
                comment = hash ? substr(content, hash) : ""
                print substr(before_comment, 1, equals) fam spacing comment
                next
            }
        }
        { print }
        END { if (!found && roles == "" && !cli) exit 2 }
    ' <(models_registry_text) > "$tmp_file"; then
        rm -f "$tmp_file"
        echo "ERROR: [assignments] has no entries; $MODELS_REGISTRY_PATH was not changed." >&2
        return 1
    fi
    _models_apply_role_edits "$tmp_file" "$role_edits" || return $?
    _models_registry_store_with_cli "$tmp_file" "set all assignments to $family" set \
        "${cli_changes[@]}" || return $?
}

# Select one agent for every function or one function.
# Switch its assignments to the agent's family and keep each row's effort.
# Validate all rows before writing. Set AGENT_SWEEP_FAMILY.
agents_set_model() { models_registry_edit _agents_set_model "$@"; }

_agents_set_model() {
    local agent="$1" only="${2:-}" family line key fn section row pair pinned rows candidate
    local sections="" matched=0 tmp_file role_edits="" role_only shadowed cli_family=""
    local -a cli_changes=()
    AGENT_KEPT_FUNCTIONS=""

    if [[ -z "$agent" || "$agent" == *:* ]]; then
        echo "ERROR: name the agent alone; each row keeps its own effort. Got '$agent'." >&2
        return 1
    fi
    family="$(_agents_agent_families_inline "$agent")"
    if [[ -z "$family" ]]; then
        echo "ERROR: unknown agent '$agent'." >&2
        echo "       Allowed agents in $MODELS_REGISTRY_PATH [codex.agents]: $(_agents_section_keys_inline codex.agents)" >&2
        echo "       Allowed agents in $MODELS_REGISTRY_PATH [claude.agents]: $(_agents_section_keys_inline claude.agents)" >&2
        return 1
    fi
    if [[ "$family" == *,* ]]; then
        echo "ERROR: agent '$agent' is listed by more than one family ($family)." >&2
        echo "       Remove the duplicate in $MODELS_REGISTRY_PATH so an agent names exactly one family." >&2
        return 1
    fi

    _agents_role_profile_edits "$family" "$only" "$agent" role_edits || return 1
    role_only="$(_agents_role_only_functions "$only" "$(_models_config_section_values roles)"$'\n'"$role_edits") " || return 1
    shadowed="$(_agents_shadowed_tasks "$role_edits") " || return 1
    [[ -z "$role_edits" ]] || matched=1
    while IFS= read -r line; do
        key="${line%%=*}"
        fn="${key%%.*}"
        [[ -n "$only" && "$fn" != "$only" ]] && continue
        [[ "$role_only" != *" $fn "* ]] || continue
        [[ "$shadowed" != *" $key "* ]] || continue
        matched=1
        pinned="$(_agents_pinned_family "$fn")"
        if [[ -n "$pinned" ]]; then
            if [[ -z "$only" ]]; then
                case " $AGENT_KEPT_FUNCTIONS " in
                    *" $fn "*) ;;
                    *) AGENT_KEPT_FUNCTIONS="${AGENT_KEPT_FUNCTIONS:+$AGENT_KEPT_FUNCTIONS }$fn" ;;
                esac
                continue
            fi
            if [[ "$family" != "$pinned" ]]; then
                _agents_pinned_error "$fn" "$pinned"
                return 1
            fi
        fi
        section="$fn.$family"
        if ! _models_config_has_section "$section"; then
            echo "ERROR: cannot assign '$fn' to '$agent': missing [$section]." >&2
            echo "       Allowed families with a configured set: $(_agents_function_families_inline "$fn")" >&2
            return 1
        fi
        if [[ "$key" == *.* ]] && ! _models_registry_has_key "$section" "${key#*.}"; then
            echo "ERROR: cannot assign '$key' to '$agent': [$section] has no row '${key#*.}'." >&2
            echo "       Allowed sub-tasks: $(_agents_section_keys_inline "$section")" >&2
            return 1
        fi
        case " $sections " in
            *" $section "*) continue ;;
        esac
        sections="$sections $section"
        rows="$(_models_config_section_values "$section")" || return 1
        if [[ "$fn" == cli ]] && _models_config_roles_configured; then
            cli_family="$family"
            cli_changes+=(family-sweep "$family")
        fi
        while IFS= read -r row; do
            [[ -n "$row" ]] || continue
            [[ "$shadowed" != *" $fn.${row%%=*} "* ]] || continue
            models_config_trim "${row#*=}" pair
            candidate="$agent${pair#"${pair%%:*}"}"
            if ! _agents_validate_pair "$fn.${row%%=*}" "$family" "$candidate"; then
                echo "ERROR: change rejected because [$section] row '${row%%=*}' keeps an effort '$agent' does not allow." >&2
                return 1
            fi
            if [[ "$fn" == cli ]]; then
                cli_changes+=("${row%%=*}.$family.model" "$candidate")
            fi
        done <<< "$rows"
    done < <(_agents_operator_assignment_rows --include-roles)
    if [[ -n "$only" && "$matched" -eq 0 ]]; then
        echo "ERROR: no [assignments] entry for '$only'." >&2
        echo "       Configured assignments in $MODELS_REGISTRY_PATH: $(_agents_section_keys_inline assignments)" >&2
        return 1
    fi

    tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    if ! NEW_AGENT="$agent" awk -v fam="$family" -v only="$only" -v role_only="$role_only" -v cli="$cli_family" \
        -v secs="$sections " -v shadowed="$shadowed" \
        -v kept=" $AGENT_KEPT_FUNCTIONS " '
        /^\[/ {
            name = substr($0, 2, length($0) - 2)
            in_assign = ($0 == "[assignments]")
            in_rows = !in_assign && index(secs, " " name " ") > 0
            row_fn = substr(name, 1, index(name, ".") - 1)
            print
            next
        }
        in_assign || in_rows {
            content = $0
            hash = index(content, "#")
            before_comment = hash ? substr(content, 1, hash - 1) : content
            equals = index(before_comment, "=")
            if (equals) {
                key = substr(before_comment, 1, equals - 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
                task = in_rows ? row_fn "." key : key
                if (index(shadowed, " " task " ") > 0) { print; next }
                value = substr(before_comment, equals + 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
                match(before_comment, /[[:space:]]*$/)
                spacing = substr(before_comment, RSTART)
                comment = hash ? substr(content, hash) : ""
                if (in_rows) {
                    colon = index(value, ":")
                    print substr(before_comment, 1, equals) ENVIRON["NEW_AGENT"] \
                        (colon ? substr(value, colon) : "") spacing comment
                    next
                }
                fn = substr(before_comment, 1, equals - 1)
                sub(/\..*/, "", fn)
                if ((cli && fn == "cli") || index(kept, " " fn " ") > 0 ||
                    index(role_only, " " fn " ") > 0) { print; next }
                if (only == "" || fn == only) {
                    print substr(before_comment, 1, equals) fam spacing comment
                    next
                }
            }
        }
        { print }
    ' <(models_registry_text) > "$tmp_file"; then
        rm -f "$tmp_file"
        echo "ERROR: rewrite failed; $MODELS_REGISTRY_PATH was not changed." >&2
        return 1
    fi
    _models_apply_role_edits "$tmp_file" "$role_edits" || return $?
    _models_registry_store_with_cli "$tmp_file" "/default_models ${only:+$only }$agent" set \
        "${cli_changes[@]}" || return $?
    AGENT_SWEEP_FAMILY="$family"
}

# Edit one row in the agent's family.
# Set AGENT_ROW_FAMILY, AGENT_ROW_ACTIVE_FAMILY and AGENT_ROW_ACTIVE.
agents_set_row() { models_registry_edit _agents_set_row "$@"; }

_agents_set_row() {
    local task="$1" pair="$2" function subtask family families active
    local section tmp_file configured pinned reason

    function="${task%%.*}"
    subtask="${task#*.}"
    if [[ -z "$function" || -z "$subtask" || "$task" == "$function" || "$subtask" == *.* ]]; then
        echo "ERROR: task '$task' must have exactly two segments: <function>.<subtask>." >&2
        return 1
    fi

    active="$(_agents_active_family "$function" "$subtask")"
    if [[ -z "$active" ]]; then
        configured="$(_agents_section_keys_inline assignments)"
        echo "ERROR: [$task] no [assignments] entry for '$function'." >&2
        echo "       Configured assignments in $MODELS_REGISTRY_PATH: $configured" >&2
        return 1
    fi

    families="$(_agents_agent_families_inline "${pair%%:*}")"
    if [[ -z "$families" ]]; then
        echo "ERROR: [$task] unknown agent '${pair%%:*}'." >&2
        echo "       Allowed agents in $MODELS_REGISTRY_PATH [codex.agents]: $(_agents_section_keys_inline codex.agents)" >&2
        echo "       Allowed agents in $MODELS_REGISTRY_PATH [claude.agents]: $(_agents_section_keys_inline claude.agents)" >&2
        return 1
    fi
    if [[ "$families" == *,* ]]; then
        echo "ERROR: [$task] agent '${pair%%:*}' is listed by more than one family ($families)." >&2
        echo "       Remove the duplicate in $MODELS_REGISTRY_PATH so an agent names exactly one family." >&2
        return 1
    fi
    family="$families"
    pinned="$(_agents_pinned_family "$function")"
    if [[ -n "$pinned" && "$family" != "$pinned" ]]; then
        _agents_pinned_error "$function" "$pinned"
        return 1
    fi

    section="$function.$family"
    if ! _models_config_has_section "$section"; then
        echo "ERROR: [$task] '${pair%%:*}' is a $family agent, but there is no [$section]." >&2
        echo "       Families with a configured set for '$function': $(_agents_function_families_inline "$function")" >&2
        return 1
    fi
    if ! _models_registry_has_key "$section" "$subtask"; then
        configured="$(_agents_section_keys_inline "$section")"
        echo "ERROR: [$task] missing sub-task '$subtask' in [$section]." >&2
        echo "       Allowed sub-tasks: $configured" >&2
        return 1
    fi
    _agents_validate_pair "$task" "$family" "$pair" || return 1

    if [[ "$function" == cli ]]; then
        reason="/default_models $task $pair"
        _models_cli_edit cli-check set "$reason" "$subtask.$family.model" "$pair" || return $?
        _models_cli_edit cli-save set "$reason" "$subtask.$family.model" "$pair" || return $?
    else
        tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
        if ! NEW_PAIR="$pair" awk -v sec="$section" -v row="$subtask" '
        /^\[/ {
            in_section = ($0 == "[" sec "]")
            print
            next
        }
        in_section {
            content = $0
            hash = index(content, "#")
            before_comment = hash ? substr(content, 1, hash - 1) : content
            equals = index(before_comment, "=")
            if (equals && substr(before_comment, 1, equals - 1) == row) {
                match(before_comment, /[[:space:]]*$/)
                spacing = substr(before_comment, RSTART)
                comment = hash ? substr(content, hash) : ""
                print substr(before_comment, 1, equals) ENVIRON["NEW_PAIR"] spacing comment
                found = 1
                next
            }
        }
        { print }
        END { if (!found) exit 2 }
        ' <(models_registry_text) > "$tmp_file"; then
            rm -f "$tmp_file"
            echo "ERROR: no [$section] row '$subtask'; $MODELS_REGISTRY_PATH was not changed." >&2
            return 1
        fi
        models_registry_store "$tmp_file" "set $task to $pair" || return $?
    fi

    AGENT_ROW_FAMILY="$family"
    AGENT_ROW_ACTIVE_FAMILY="$active"
    if [[ "$family" == "$AGENT_ROW_ACTIVE_FAMILY" ]]; then
        AGENT_ROW_ACTIVE="yes"
    else
        AGENT_ROW_ACTIVE="no"
    fi
}

# Set the codex speed tier for every function, for <function>, or for one
# <function>.<subtask> row; `inherit` deletes the key at that level. A row key
# beats its function's key, so a function or every-function write also deletes
# the row keys beneath it: every codex row in scope then runs the named tier.
# Only functions with a codex set are written. A function running claude keeps
# the key dormant until it switches. A new [<function>.options] goes after the
# function's last row, and a section left empty by `inherit` goes with it, so a
# set and its inherit round-trip byte for byte. Sets AGENT_TIER_FUNCTIONS, the
# functions in scope.
agents_set_service_tier() { models_registry_edit _agents_set_service_tier "$@"; }

_agents_role_tier_edits() {
    local scope="$1" value="$2" section="$3" index model_key key task workers=0
    local suffix=".service_tier"
    if [[ "$section" == role_service_tiers ]]; then
        suffix=""
    fi
    for index in "${!_models_role_keys[@]}"; do
        model_key="${_models_role_keys[index]}"
        key="${model_key%.model}"
        task="${_models_legacy_tasks[index]}"
        [[ -n "$scope" || "$task" != producer_defaults.model ]] || continue
        [[ -z "$scope" || "$scope" == "$task" || "$scope" == "${task%%.*}" ]] || continue
        if [[ "$section" == role_service_tiers ]] && ! _models_registry_has_key roles "$key.service_tier" \
            && ! { [[ "$key" == worker.* ]] && _models_registry_has_key roles worker.service_tier; }; then
            continue
        fi
        if [[ "$key" == worker.* && "$scope" != *.* ]]; then
            workers=1
        else
            printf '%s%s\n' "$key$suffix" "${value:+=$value}"
        fi
    done
    if [[ "$workers" == 1 ]]; then
        printf 'worker%s%s\n' "$suffix" "${value:+=$value}"
        for model_key in "${_models_role_keys[@]}"; do
            [[ "$model_key" != worker.* ]] || printf '%s%s\n' "${model_key%.model}" "$suffix"
        done
    fi
}

_agents_set_service_tier() {
    local tier="$1" scope="${2:-}" function subtask="" line fn fns="" value="" tmp_file
    local registry_fns="" tasks task action=set role_edits role_only tier_section=role_service_tiers
    local -a cli_changes=()

    case "$tier" in
        fast|flex|default|pace) value="$tier" ;;
        inherit) action=inherit ;;
        *)
            echo "ERROR: '$tier' is not a codex service tier." >&2
            echo "       Allowed: fast, flex, default, pace, or inherit to follow ~/.codex/config.toml" >&2
            return 1
            ;;
    esac
    if _models_config_roles_configured; then
        tier_section=roles
    fi
    role_edits="$(_agents_role_tier_edits "$scope" "$value" "$tier_section")" || return 1
    role_only=" "
    if [[ -n "$role_edits" && "$tier" != inherit && "$scope" != *.* ]]; then
        role_only="$(_agents_role_only_functions "$scope" "$role_edits" "$tier_section") " || return 1
    fi
    if [[ -z "$scope" ]]; then
        while IFS= read -r line; do
            fn="${line%%=*}"
            fn="${fn%%.*}"
            [[ "$role_only" != *" $fn "* ]] || continue
            case " $fns " in
                *" $fn "*) continue ;;
            esac
            _models_config_has_section "$fn.codex" && fns="$fns $fn"
        done < <(_agents_operator_assignment_rows --include-roles)
        if [[ -z "$fns" && -z "$role_edits" ]]; then
            echo "ERROR: no function in [assignments] has a codex set; nothing takes a codex tier." >&2
            return 1
        fi
    else
        function="${scope%%.*}"
        [[ "$scope" == *.* ]] && subtask="${scope#*.}"
        if [[ -z "$function" || "$subtask" == *.* || ( "$scope" == *. ) ]]; then
            echo "ERROR: '$scope' must be <function> or <function>.<subtask>." >&2
            return 1
        fi
        if [[ -n "$role_edits" ]]; then
            if [[ "$tier" == inherit ]] || { [[ -z "$subtask" && "$role_only" != *" $function "* ]] \
                && _models_config_has_section "$function.codex"; }; then
                fns=" $function"
            fi
        elif [[ -z "$(_models_registry_get assignments "$function")" ]] &&
            [[ "$function" != cli || "$tier_section" != roles ]]; then
            echo "ERROR: no [assignments] entry for '$function'." >&2
            echo "       Configured assignments in $MODELS_REGISTRY_PATH: $(_agents_section_keys_inline assignments)" >&2
            return 1
        elif ! _models_config_has_section "$function.codex"; then
            echo "ERROR: '$function' has no [$function.codex], and the tier is a codex setting." >&2
            return 1
        elif [[ -n "$subtask" ]] && ! _models_registry_has_key "$function.codex" "$subtask"; then
            echo "ERROR: [$scope] missing sub-task '$subtask' in [$function.codex]." >&2
            echo "       Allowed sub-tasks: $(_agents_section_keys_inline "$function.codex")" >&2
            return 1
        else
            fns=" $function"
        fi
    fi

    for fn in $fns; do
        if [[ "$fn" == cli ]]; then
            tasks="$subtask"
            if [[ -z "$tasks" ]]; then
                tasks="$(_models_cli_rows codex --keys-only)" || return 1
            fi
            while IFS= read -r task; do
                cli_changes+=("$task.codex.service_tier" "$value")
            done <<< "$tasks"
        else
            registry_fns="$registry_fns $fn"
        fi
    done
    tmp_file="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")"
    if ! TIER_FNS="$registry_fns" TIER_ROW="$subtask" TIER_VALUE="$value" awk '
        function key_of(line,    hash, equals, key) {
            hash = index(line, "#")
            if (hash) line = substr(line, 1, hash - 1)
            equals = index(line, "=")
            if (!equals) return ""
            key = substr(line, 1, equals - 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", key)
            return key
        }
        BEGIN {
            fns = ENVIRON["TIER_FNS"] " "
            row = ENVIRON["TIER_ROW"]
            value = ENVIRON["TIER_VALUE"]
            target = "codex_service_tier" (row == "" ? "" : "." row)
            prefix = "codex_service_tier."
        }
        # Pass 1: find each function'\''s options header, its tier keys, and
        # the last row of its sections.
        NR == FNR {
            if (/^\[/) {
                sec = substr($0, 2, index($0, "]") - 2)
                fn = index(sec, ".") ? substr(sec, 1, index(sec, ".") - 1) : ""
                mine = fn != "" && index(fns, " " fn " ") > 0
                opts = mine && sec == fn ".options"
                if (opts) header[fn] = FNR
                next
            }
            if (/^[[:space:]]*$/) { blank[FNR] = 1; next }
            if (!mine) next
            key = key_of($0)
            # A comment is never dropped, so only another line keeps a section.
            if (key == "") { if (opts && !/^[[:space:]]*#/) other[fn] = 1; next }
            if (!opts) { last_row[fn] = FNR; next }
            if (key == target) {
                has_target[fn] = 1
                if (value == "") drop[FNR] = 1; else replace[FNR] = 1
            } else if (row == "" && index(key, prefix) == 1) {
                drop[FNR] = 1
            } else {
                other[fn] = 1
                anchor[fn] = FNR
            }
            next
        }
        # Pass 2 opens by planning each function: insert the key, or drop a
        # section inherit leaves empty along with the blank line above it.
        FNR == 1 {
            count = split(fns, list, " ")
            for (i = 1; i <= count; i++) {
                fn = list[i]
                if (value == "") {
                    if ((fn in header) && !(fn in other)) {
                        drop[header[fn]] = 1
                        if ((header[fn] - 1) in blank) drop[header[fn] - 1] = 1
                    }
                } else if (fn in has_target) {
                    continue
                } else if (fn in header) {
                    insert[(fn in anchor) ? anchor[fn] : header[fn]] = target "=" value
                } else if (fn in last_row) {
                    insert[last_row[fn]] = "\n[" fn ".options]\n" target "=" value
                } else {
                    tail = tail "\n[" fn ".options]\n" target "=" value "\n"
                }
            }
        }
        FNR in drop { next }
        FNR in replace {
            hash = index($0, "#")
            before_comment = hash ? substr($0, 1, hash - 1) : $0
            match(before_comment, /[[:space:]]*$/)
            spacing = substr(before_comment, RSTART)
            print substr(before_comment, 1, index(before_comment, "=")) value spacing \
                (hash ? substr($0, hash) : "")
            next
        }
        { print }
        FNR in insert { print insert[FNR] }
        END { printf "%s", tail }
    ' <(models_registry_text) <(models_registry_text) > "$tmp_file"; then
        rm -f "$tmp_file"
        echo "ERROR: rewrite failed; $MODELS_REGISTRY_PATH was not changed." >&2
        return 1
    fi
    _models_apply_role_edits "$tmp_file" "$role_edits" "$tier_section" || return $?
    _models_registry_store_with_cli "$tmp_file" "/default_models ${scope:+$scope }$tier" "$action" \
        "${cli_changes[@]}" || return $?
    AGENT_TIER_FUNCTIONS="${fns# }"
    # default_models.sh uses the applied role edits in its receipt.
    # shellcheck disable=SC2034
    AGENT_TIER_ROLE_EDITS="$role_edits"
    # shellcheck disable=SC2034
    AGENT_TIER_ROLE_SECTION="$tier_section"
}

agents_codex_args() {
    printf '%s %s' '-m' "$AGENT_MODEL"
    if [[ -n "$AGENT_EFFORT" ]]; then
        printf ' %s %s' '-c' "model_reasoning_effort=\"$AGENT_EFFORT\""
    fi
    if [[ -n "${AGENT_SERVICE_TIER:-}" ]]; then
        printf ' %s %s' '-c' "service_tier=\"$AGENT_SERVICE_TIER\""
    fi
    printf '\n'
}

agents_claude_args() {
    printf '%s %s' '--model' "$AGENT_MODEL"
    if [[ -n "$AGENT_EFFORT" ]]; then
        printf ' %s %s' '--effort' "$AGENT_EFFORT"
    fi
    printf '\n'
}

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
    _models_registry_parse --launch --no-role-projection || return 1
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
    local _models_message_review_task=""
    local -a _models_table_sections=() _models_table_keys=() _models_table_values=()
    local -a _models_launch_tasks=() _models_role_keys=() _models_invalid_role_tasks=()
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
    [[ "${3:-}" != additive-catalog ]] || extra+=(--additive-catalog)
    assignments="$("$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" store \
        --registry "$MODELS_REGISTRY_PATH" --after "$registry" \
        --before <(printf '%s' "$MODELS_REGISTRY_BASE") --description "$description" \
        "${extra[@]}")" || result=$?
    rm -f "$registry"
    [[ "$result" == 0 ]] || return "$result"
    _models_table_load "$assignments"
}

_models_cli_edit() {
    local command="$1" action="$2" reason="$3" catalog=""
    shift 3
    if [[ "$command" == cli-check ]]; then
        catalog="${MODELS_LAUNCH_CONFIGURATION:-}"
    fi
    MODELS_CONFIG_FILE="$MODELS_REGISTRY_PATH" MODELS_LAUNCH_CONFIGURATION="$catalog" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/live_settings.py" "$command" "$action" "$reason" "$@" \
        || return $?
    if [[ "$command" == cli-save ]]; then
        _models_cli_refresh
    fi
}

_models_cli_refresh() {
    local assignments
    assignments="$(MODELS_LAUNCH_CONFIGURATION="$MODELS_LAUNCH_CONFIGURATION" \
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-refresh)" || return 1
    eval "$assignments"
}

_models_registry_store_with_cli() {
    local candidate="$1" reason="$2" action="$3" saved_rows
    shift 3
    if [[ $# -eq 0 ]]; then
        models_registry_store "$candidate" "$reason"
        return $?
    fi
    if ! _models_cli_edit cli-check "$action" "$reason" "$@"; then
        rm -f "$candidate"
        return 1
    fi
    saved_rows="$("$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" changed-rows \
        --before <(models_registry_text) --after "$candidate")" || { rm -f "$candidate"; return 1; }
    if [[ -n "$saved_rows" ]]; then
        models_registry_store "$candidate" "$reason" || return $?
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
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-family --task "$1"
}

agents_role_key() {
    _models_registry_read _agents_role_key_from_table "$1.$2"
}

_agents_role_key_from_table() {
    local index
    for index in "${!_models_launch_tasks[@]}"; do
        if [[ "${_models_launch_tasks[index]}" == "$1" ]]; then
            printf '%s' "${_models_role_keys[index]}"
            return 0
        fi
    done
}

_agents_read_role_key_from_table() {
    if [[ -n "${_models_message_review_task:-}" && "$1" == "$_models_message_review_task" ]]; then
        printf '%s.model' "$1"
    else
        _agents_role_key_from_table "$1"
    fi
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
from scripts.lib.registry_rows import RowChange, replay
from scripts.lib.models_registry import role_profile_changes

path = Path(sys.argv[2])
section = sys.argv[4]
changes = [RowChange(section, line.partition("=")[0], line if "=" in line else "")
           for line in sys.argv[3].splitlines()]
before = path.read_text(encoding="utf-8")
after = replay(before, role_profile_changes(before, changes) if section == "roles" else changes, False)
path.write_text(after, encoding="utf-8")
PYTHON
    then
        rm -f "$candidate"
        return 1
    fi
}

_agents_claude_production() {
    [[ "$1" == production ]] || return 1
    [[ "${2:-}" != showrunner ]] ||
        { [[ -z "${3:-}" ]] && ! _models_registry_has_key production.codex showrunner; }
}

_approved_role_display_key() {
    local key="${1%.model}"
    case "$key" in reviewer|reviewer.*) key="design_reviewer${key#reviewer}" ;; esac
    printf '%s' "$key"
}

# Keep the active pair for its family. Family switches keep roles without a target pair.
_agents_role_profile_edits() {
    local family="$1" only="$2" agent="$3" output="$4" index task fn key pair target_pair
    local _role_profile_family _role_profile_pair _role_profile_active_family
    local edits=""
    AGENT_KEPT_ROLE_NOTICES=""
    for index in "${!_models_role_keys[@]}"; do
        task="${_models_launch_tasks[index]}"
        fn="${task%%.*}"
        # Producer defaults have their own command and are outside a sweep.
        [[ -n "$only" || "$fn" != producer_defaults ]] || continue
        [[ -z "$only" || "$fn" == "$only" ]] || continue
        key="${_models_role_keys[index]}"
        _models_registry_command role-profile --task "$task" --registry "$MODELS_REGISTRY_PATH" || return 1
        if _agents_claude_production "$fn" "${task#*.}" "${only:+$agent}"; then
            if [[ -n "$only" && -n "$agent" && "$family" == codex ]]; then
                _agents_pinned_error "$fn" claude
                return 1
            fi
            if [[ -z "$only" || "$family" == codex ]]; then
                if [[ -z "$agent" && -n "$_role_profile_family" && "$family" != "$_role_profile_family" ]]; then
                    AGENT_KEPT_ROLE_NOTICES+="# kept [roles] $(_approved_role_display_key "$key") on $_role_profile_family: production starts on claude"$'\n'
                fi
                continue
            fi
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
                AGENT_KEPT_ROLE_NOTICES+="# kept [roles] $(_approved_role_display_key "$key") on $_role_profile_family: no $family pair for $task"$'\n'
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
        if [[ "$planned" == *$'\n'"$key="* ]] || _models_registry_has_key roles "$key" ||
            { [[ "$key" == worker.* ]] && _models_registry_has_key roles worker.model; }; then
            printf ' %s' "${_models_launch_tasks[index]}"
        fi
    done
    return 0
}

_models_config_has_section() {
    _models_registry_read _models_table_has_section "$@"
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
    for family in codex claude; do
        _models_config_has_section "$function.$family" || continue
        [[ -n "$found" ]] && return 0
        found="$family"
    done
    [[ -z "$found" ]] || printf '%s' "$found"
}

_agents_pinned_error() {
    local function="$1" family="$2"
    if _agents_claude_production "$function"; then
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

_agents_active_family() {
    _models_registry_read _agents_active_family_from_table "$@"
}

_agents_active_family_from_table() {
    local function="$1" subtask="$2" _role_profile_active_family
    if [[ "$function" == cli ]]; then
        _models_cli_family "$subtask"
        return $?
    fi
    _models_registry_command role-profile --task "$function.$subtask" --registry "$MODELS_REGISTRY_PATH" || return 1
    printf '%s' "$_role_profile_active_family"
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
    local word model effort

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

    _agents_validate_model_effort "$context" "$family" "$model" "$effort" || return 1
    AGENT_MODEL="$model"
    AGENT_WORD="$word"
    AGENT_EFFORT="$effort"
}

_agents_validate_model_effort() {
    local context="$1" family="$2" model="$3" effort="$4" allowed_efforts allowed_agents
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
    local mode="$1" task="$2" family="${3:-}" key="${4:-}" default_key="${5:-}" unique_name="${6:-0}"
    local _role_profile_task="" _role_profile_family="" _role_profile_pair="" _role_profile_key="" _role_profile_tier=""
    local -a arguments=(--task "$task")
    [[ -z "$family" ]] || arguments+=(--family "$family")
    [[ -z "$key" ]] || arguments+=(--role-key "$key" --role-default-key "$default_key")
    [[ "$unique_name" != 1 ]] || arguments+=(--unique-name)
    if [[ "$mode" == --launch ]]; then
        _models_registry_parse --launch "${arguments[@]}" || return 1
    elif [[ "${local_role_profile_checked:-0}" != 1 ]] &&
        [[ -n "$key" || -n "$(_agents_read_role_key_from_table "$task")" ]]; then
        _models_registry_command role-profile --registry "$MODELS_REGISTRY_PATH" "${arguments[@]}" || return 1
    fi
    if [[ -n "$_role_profile_task" ]]; then
        task="$_role_profile_task"
        local local_role_service_tier="$_role_profile_tier"
        if [[ -n "$_role_profile_family" ]]; then
            _agents_resolve_pair "$task" "$_role_profile_family" "$_role_profile_pair" "$_role_profile_key"
            return $?
        fi
        printf 'ERROR: [%s] no configured %s model.
' "$task" "${family:-assigned}" >&2
        return 1
    fi
    if [[ -n "$family" ]]; then
        _agents_resolve_in_family_from_table "$task" "$family"
    else
        _agents_resolve_from_table "$task"
    fi
}

_agents_resolve_from_table() {
    local task="$1" function subtask family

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
    printf 'ERROR: [%s] no configured model.
' "$task" >&2
    return 1
}

# The part of resolution that follows family selection: section, row, pair.
_agents_resolve_in_family() {
    _agents_resolve_task "$@"
}

_agents_resolve_in_family_from_table() {
    local task="$1" family="$2" function subtask pair

    [[ "$task" != message_review.reviewer ]] || return 1
    function="${task%%.*}"
    subtask="${task#*.}"
    if [[ "$function" == cli ]]; then
        pair="$(_models_cli_value "$subtask.$family.model")" || return 1
        _agents_resolve_pair "$task" "$family" "$pair"
        return $?
    fi
    printf 'ERROR: [%s] no configured %s model.
' "$task" "$family" >&2
    return 1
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
_agents_stored_service_tier() {
    _models_registry_read _agents_stored_service_tier_from_table "$@"
}

_agents_stored_service_tier_from_table() {
    local function="$1" subtask="$2" key="${3:-}" default_key _role_profile_tier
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
    default_key="$(_agents_read_role_key_from_table "$function.$subtask")"
    if [[ -n "$key" || -n "$default_key" ]]; then
        [[ -z "$key" ]] || role_args=(--role-key "$key")
        _models_registry_command role-profile --task "$function.$subtask" --registry "$MODELS_REGISTRY_PATH" \
            ${role_args[@]+"${role_args[@]}"} || return 1
        printf '%s' "$_role_profile_tier"
        return 0
    fi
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
            echo "ERROR: [$task] service tier '$tier' is invalid." >&2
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
agents_list_assignments() {
    _models_registry_read _agents_list_assignments_from_table "$@"
}

_agents_list_assignments_from_table() {
    local filter="${1:-}" role_tasks task matched=0
    _agents_list_role_rows "$filter" "" role_tasks || return 1
    if [[ -z "$filter" || "$filter" == cli || "$filter" == cli.* ]]; then
        for task in interactive merge_branch; do
            [[ "$filter" != cli.* || "$filter" == "cli.$task" ]] || continue
            _models_cli_family "$task" >/dev/null 2>&1 || continue
            agents_resolve_print "cli.$task" || return 1
            matched=1
        done
    fi
    if [[ -n "$filter" && "$role_tasks" == " " && "$matched" == 0 ]]; then
        printf "ERROR: no model setting for '%s'.
" "$filter" >&2
        return 1
    fi
}

_agents_list_role_rows() {
    local filter="$1" active="$2" tasks_output="$3" families_output="${4:-}"
    local task tasks=" " families=""
    local _role_profile_task _role_profile_family _role_profile_active_family _role_profile_pair
    local _role_profile_key _role_profile_tier local_role_service_tier
    for task in "${_models_launch_tasks[@]}" ${_models_message_review_task:+"$_models_message_review_task"}; do
        [[ -z "$filter" || "$filter" == "${task%%.*}" || "$filter" == "$task" ]] || continue
        _models_registry_command role-profile --task "$task" --registry "$MODELS_REGISTRY_PATH" || return 1
        [[ -n "$_role_profile_family" ]] || continue
        local_role_service_tier="$_role_profile_tier"
        _agents_resolve_pair "$task" "$_role_profile_family" "$_role_profile_pair" "$_role_profile_key" || return 1
        _agents_print_resolved "$task" "$active"
        tasks+="$task "
        families+=" $AGENT_FAMILY"
    done
    printf -v "$tasks_output" '%s' "$tasks"
    [[ -z "$families_output" ]] || printf -v "$families_output" '%s' "$families"
}

# Print every family's rows for one function, then a comment naming the
# active family (plus any per-subtask assignment overrides).
agents_list_function() {
    _models_registry_read _agents_list_function_from_table "$@"
}

_agents_list_function_from_table() {
    local function="$1" active="" family line subtask pair model effort task
    local row_family row_active tier word_field resolved_model live_families=""
    for task in "${_models_invalid_role_tasks[@]}"; do
        [[ "${task%%.*}" == "$function" ]] || continue
        _models_registry_command role-profile --task "$task" --registry "$MODELS_REGISTRY_PATH" || return 1
    done
    for family in codex claude; do
        _models_config_has_section "$function.$family" || continue
        while IFS= read -r line; do
            subtask="${line%%=*}"
            task="$function.$subtask"
            row_family="$(_agents_active_family "$function" "$subtask")" || row_family=""
            [[ -n "$row_family" ]] || continue
            models_config_trim "${line#*=}" pair
            row_active="no"
            if [[ "$row_family" == "$family" ]]; then
                row_active="yes"
                live_families="$live_families $family"
                if [[ "$function" != cli ]]; then
                    _agents_resolve_pair "$task" "$family" "$pair" || return 1
                    _agents_print_resolved "$task" "$row_active"
                    continue
                fi
            fi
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
            tier=""
            [[ "$family" == "codex" ]] && tier="$(_agents_stored_service_tier "$function" "$subtask")"
            tier="$(_agents_tier_display "$family" "$tier")"
            printf 'task=%s family=%s agent=%s effort=%s active=%s tier=%s%s\n' \
                "$task" "$family" "$model" "$effort" "$row_active" "$tier" "$word_field"
        done < <(_models_config_section_values "$function.$family")
    done
    if [[ -z "$live_families" ]]; then
        printf "ERROR: no model setting for '%s'.\n" "$function" >&2
        return 1
    fi
    case "${live_families# }" in
        *codex*claude*|*claude*codex*) active="mixed" ;;
        *) active="${live_families# }"; active="${active%% *}" ;;
    esac
    echo "# current family: $active"
}

agents_set_assignment() { models_registry_edit _agents_set_assignment "$@"; }

_agents_set_worker_default_family() {
    local family="$1" candidate _role_profile_family _role_profile_pair _role_profile_active_family
    local _role_profile_task _role_profile_key _role_profile_tier
    _models_registry_command role-profile --registry "$MODELS_REGISTRY_PATH" --task direct.impl \
        --role-key worker.model --role-default-key worker.implement.model --family "$family" || return 1
    if [[ -z "$_role_profile_family" ]]; then
        printf '# kept [roles] worker on %s: no %s pair for direct.impl\n' "$_role_profile_active_family" "$family"
        return 0
    fi
    _agents_validate_pair direct.impl "$family" "${_role_profile_pair%:}" || return 1
    [[ "$_role_profile_pair" == *:* ]] || _role_profile_pair+=:
    candidate="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")" || return 1
    models_registry_text > "$candidate"
    _models_apply_role_edits "$candidate" "worker.model=$family:$_role_profile_pair" || return $?
    models_registry_store "$candidate" "set direct assignment to $family"
}

_agents_set_assignment() {
    local function="$1" family="$2" role_edits=""
    if [[ "$function" == cli ]]; then
        "$MODELS_CONFIG_DIR/../lib/py" "$MODELS_CONFIG_DIR/../lib/models_registry.py" cli-set-family \
            --registry "$MODELS_REGISTRY_PATH" --family "$family" || return $?
        _models_registry_parse --registry "$MODELS_REGISTRY_PATH"
        return $?
    fi
    if [[ "$function" == direct && "${4:-}" == --worker-default ]]; then
        _agents_set_worker_default_family "$family"
        return $?
    fi
    _agents_role_profile_edits "$family" "$function" "" role_edits || return 1
    _agents_save_role_edits "$role_edits" "set $function family to $family"
}

agents_set_all_assignments() {
    models_registry_edit _agents_set_all_assignments "$@"
}

_agents_set_all_assignments() {
    local family="$1" role_edits=""
    _agents_role_profile_edits "$family" "" "" role_edits || return 1
    _agents_save_role_edits "$role_edits" "set role families to $family"
}

_agents_save_role_edits() {
    local edits="$1" reason="$2" candidate
    if [[ -z "$edits" ]]; then
        [[ -n "$AGENT_KEPT_ROLE_NOTICES" ]] && return 0
        printf 'ERROR: no role model rows match this change.
' >&2
        return 1
    fi
    candidate="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")" || return 1
    models_registry_text > "$candidate"
    _models_apply_role_edits "$candidate" "$edits" || return $?
    models_registry_store "$candidate" "$reason"
}

agents_set_model() {
    models_registry_edit _agents_set_model "$@"
}

_agents_set_model() {
    local agent="$1" function="${2:-}" family role_edits=""
    family="$(_agents_agent_families_inline "$agent")"
    if [[ "$family" != claude && "$family" != codex ]]; then
        printf 'ERROR: unknown or ambiguous model %s.
' "$agent" >&2
        return 1
    fi
    _agents_role_profile_edits "$family" "$function" "$agent" role_edits || return 1
    _agents_save_role_edits "$role_edits" "/default_models ${function:+$function }$agent" || return $?
    AGENT_SWEEP_FAMILY="$family"
}

agents_set_row() {
    models_registry_edit _agents_set_row "$@"
}

_agents_set_row() {
    local task="$1" pair="$2" function="${1%%.*}" subtask="${1#*.}" family active key reason
    family="$(_agents_agent_families_inline "${pair%%:*}")"
    if [[ "$family" != claude && "$family" != codex ]]; then
        printf 'ERROR: unknown or ambiguous model %s.\n' "${pair%%:*}" >&2
        return 1
    fi
    active="$(_agents_active_family "$function" "$subtask")" || return 1
    if [[ "$function" == cli ]]; then
        reason="/default_models $task $pair"
        key="$subtask.$family.model"
        _agents_validate_pair "$task" "$family" "$pair" || return 1
        _models_cli_edit cli-check set "$reason" "$key" "$pair" || return $?
        _models_cli_edit cli-save set "$reason" "$key" "$pair" || return $?
    else
        key="$(_agents_role_key_from_table "$task")"
        if [[ -z "$key" ]]; then
            printf 'ERROR: no model setting for %s.\n' "$task" >&2
            return 1
        fi
        if [[ "$family" == codex ]] && _agents_claude_production "$function" "$subtask" "${pair%%:*}"; then
            _agents_pinned_error "$function" claude
            return 1
        fi
        [[ "$pair" == *:* ]] || pair="$pair:"
        agents_set_role_profile "$key" "$family:$pair" || return $?
        active="$family"
    fi
    AGENT_ROW_FAMILY="$family"
    AGENT_ROW_ACTIVE_FAMILY="$active"
    AGENT_ROW_ACTIVE=no
    [[ "$family" != "$active" ]] || AGENT_ROW_ACTIVE=yes
}

agents_set_service_tier() {
    models_registry_edit _agents_set_service_tier "$@"
}

_agents_role_tier_edits() {
    local scope="$1" value="$2" index model_key key task workers=0
    for index in "${!_models_role_keys[@]}"; do
        model_key="${_models_role_keys[index]}"
        key="$(_approved_role_display_key "$model_key")"
        task="${_models_launch_tasks[index]}"
        [[ -n "$scope" || "$task" != producer_defaults.model ]] || continue
        [[ -z "$scope" || "$scope" == "$task" || "$scope" == "${task%%.*}" ]] || continue
        if [[ "$key" == worker.* && "$scope" != *.* ]]; then
            workers=1
        else
            printf '%s%s
' "$key" "${value:+=$value}"
        fi
    done
    if [[ "$workers" == 1 ]]; then
        printf 'worker%s
' "${value:+=$value}"
        for model_key in "${_models_role_keys[@]}"; do
            [[ "$model_key" != worker.* ]] || printf '%s
' "${model_key%.model}"
        done
    fi
}

_agents_set_service_tier() {
    local tier="$1" scope="${2:-}" value="" action=set tasks="" task role_edits candidate
    local -a cli_changes=()
    case "$tier" in
        fast|flex|default|pace) value="$tier" ;;
        inherit) action=inherit ;;
        *)
            printf "ERROR: '%s' is not a Codex service tier.
" "$tier" >&2
            return 1
            ;;
    esac
    role_edits="$(_agents_role_tier_edits "$scope" "$value")" || return 1
    case "$scope" in
        ""|cli) tasks="$(_models_cli_rows codex --keys-only)" || return 1 ;;
        cli.*) tasks="${scope#*.}" ;;
    esac
    if [[ -n "$tasks" ]]; then
        while IFS= read -r task; do
            cli_changes+=("$task.codex.service_tier" "$value")
        done <<< "$tasks"
    fi
    if [[ -z "$role_edits" && -z "$tasks" ]]; then
        printf 'ERROR: no Codex service tier setting for %s.
' "$scope" >&2
        return 1
    fi
    candidate="$(mktemp "${MODELS_REGISTRY_PATH}.XXXXXX")" || return 1
    models_registry_text > "$candidate"
    _models_apply_role_edits "$candidate" "$role_edits" service_tiers || return $?
    _models_registry_store_with_cli "$candidate" "/default_models ${scope:+$scope }$tier" "$action" "${cli_changes[@]}"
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

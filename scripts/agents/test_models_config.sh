#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/../lib/test_models_registry.sh"
TEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/agents-config.XXXXXX")"
trap 'rm -rf "$TEST_DIR"' EXIT

export HOME="$TEST_DIR/home"
mkdir -p "$HOME"
export CLAUDE_CONFIG_DIR="$TEST_DIR/claude-config"

export CONF_DIR="$TEST_DIR"
unset MODELS_CONFIG_FILE
MODELS_CONFIG_PUBLISH=0
CODEX_CONFIG_FILE="$TEST_DIR/codex.toml"
CODEX_MODELS_CACHE_FILE="$TEST_DIR/models.json"
CODEX_CATALOG_SYNC_STATE_FILE="$TEST_DIR/last_success"
export MODELS_CONFIG_PUBLISH CODEX_CONFIG_FILE
export CODEX_MODELS_CACHE_FILE CODEX_CATALOG_SYNC_STATE_FILE

touch "$CODEX_CATALOG_SYNC_STATE_FILE"

write_fixture() {
    mkdir -p "$CONF_DIR"
    cp "$1" "$CONF_DIR/models.conf"
}

write_test_registry "$TEST_DIR/base.conf" --replace-section roles \
    roles/worker.implement=codex:gpt-test:high \
    roles/worker.test=claude:opus:max \
    roles/unit=claude:opus:xhigh
write_fixture "$TEST_DIR/base.conf"
source "$SCRIPT_DIR/models_config.sh"

test_approved_message_reviewer_status() (
    CONF_DIR="$TEST_DIR/message-review"
    export MODELS_CONFIG_TIER_ONLY=1
    mkdir -p "$CONF_DIR"
    cat > "$CONF_DIR/models.conf" <<'EOF'
[roles]
unit=claude:opus:high
message_review.reviewer=claude:opus:medium

[claude.agents]
opus=medium,high
EOF
    local result expected='task=message_review.reviewer family=claude agent=opus effort=medium'
    result="$(agents_resolve_print message_review.reviewer)"
    [[ "$result" == "$expected tier=-" ]]
    result="$(agents_list_assignments message_review)"
    [[ "$result" == "$expected tier=-" ]]
    result="$(bash "$SCRIPT_DIR/default_models.sh" message_review)"
    [[ "$result" == "$expected active=yes tier=-"$'\n# current family: claude\n'* ]]
)
test_approved_message_reviewer_status

test_approved_message_reviewer_alternate_status() (
    CONF_DIR="$TEST_DIR/message-review-alternate"
    export MODELS_CONFIG_TIER_ONLY=1
    mkdir -p "$CONF_DIR"
    cat > "$CONF_DIR/models.conf" <<'EOF'
[roles]
message_review.reviewer=claude:opus:medium, codex:gpt-test:high

[claude.agents]
opus=medium

[codex.agents]
gpt-test=high
EOF
    local result
    result="$(bash "$SCRIPT_DIR/default_models.sh" message_review)"
    [[ "$result" == *'task=message_review.reviewer family=codex agent=gpt-test effort=high active=no tier=inherit'* ]] || {
        printf 'Message reviewer alternate is missing:\n%s\n' "$result" >&2
        exit 1
    }
)
test_approved_message_reviewer_alternate_status

fail() {
    echo "$1" >&2
    exit 1
}

assert_fails() {
    local description="$1"
    shift
    if "$@" >/dev/null 2>&1; then
        fail "$description unexpectedly succeeded"
    fi
}

test_failed_registry_write_removes_candidate() (
    local MODELS_REGISTRY_PATH="$TEST_DIR/write-failure/models.conf"
    mkdir -p "$TEST_DIR/write-failure"
    cp "$TEST_DIR/base.conf" "$MODELS_REGISTRY_PATH"
    models_registry_text() {
        cat "$MODELS_REGISTRY_PATH"
        return 1
    }
    models_registry_store() {
        fail "The editor tried to save a failed write."
    }
    assert_fails "The registry write" _agents_save_role_edits "worker.model=claude:opus:high" "test write failure"
    if compgen -G "$MODELS_REGISTRY_PATH.??????" >/dev/null; then
        fail "The failed registry write left a candidate."
    fi
)
test_failed_registry_write_removes_candidate

test_status_rejects_invalid_role_effort() (
    CONF_DIR="$TEST_DIR/invalid-status-effort"
    write_test_registry "$CONF_DIR/models.conf" --replace-section roles roles/worker=claude:opus:bad
    local output
    if output="$(bash "$SCRIPT_DIR/default_models.sh" worker 2>&1)"; then
        fail "direct status accepted an invalid worker effort"
    fi
    [[ "$output" == *"effort 'bad' is not allowed for agent 'opus'"* ]] \
        || fail "direct status gave the wrong effort error: $output"
)
test_status_rejects_invalid_role_effort

test_status_rejects_invalid_or_unresolved_active_roles() (
    CONF_DIR="$TEST_DIR/invalid-active-role"
    CODEX_MODELS_CACHE_FILE="$TEST_DIR/missing-active-role.json"
    export MODELS_CONFIG_TIER_ONLY=1
    local profile expected output failed=0
    while IFS='|' read -r profile expected; do
        write_test_registry "$CONF_DIR/models.conf" --replace-section roles \
            roles/worker=claude:opus:high "roles/worker.review=$profile" codex.families/sol=gpt-test
        if output="$(bash "$SCRIPT_DIR/default_models.sh" worker 2>&1)"; then
            echo "direct status accepted worker.review=$profile" >&2
            failed=1
        elif [[ "$output" != *"$expected"* ]]; then
            echo "direct status gave the wrong error for worker.review=$profile: $output" >&2
            failed=1
        fi
    done <<'EOF'
invalid|expected <family>:<model>:<effort>
codex:sol:high|the models cache could not be read:
EOF
    return "$failed"
)
test_status_rejects_invalid_or_unresolved_active_roles

test_status_rejects_invalid_launch_options() (
    CONF_DIR="$TEST_DIR/invalid-launch-options"
    export MODELS_CONFIG_TIER_ONLY=1
    local function role option expected output failed=0
    while IFS='|' read -r function role option expected; do
        write_test_registry "$CONF_DIR/models.conf" --replace-section roles "roles/$role" "$option" \
            || fail "cannot write the $function status fixture"
        if output="$(bash "$SCRIPT_DIR/default_models.sh" "$function" 2>&1)"; then
            echo "$function status accepted $option" >&2
            failed=1
        elif [[ "$output" != *"$expected"* ]]; then
            echo "$function status gave the wrong error: $output" >&2
            failed=1
        fi
    done <<'EOF'
unit|unit=claude:opus:high|production.options/claude_account.director=invalid|models.conf: obsolete section [production.options]. Use [roles]
worker|worker.test=codex:gpt-test:high|service_tiers/worker.test=invalid|ERROR: [worker.test] service tier 'invalid' is invalid.
EOF
    return "$failed"
)

test_production_status_displays_the_claude_alias() (
    CONF_DIR="$TEST_DIR/director-alias"
    export MODELS_CONFIG_TIER_ONLY=1
    write_test_registry "$CONF_DIR/models.conf" --replace-section roles \
        roles/unit=claude:opus:high claude.families/opus=claude-opus-fixture \
        || fail "cannot write the director alias fixture"
    local output
    output="$(bash "$SCRIPT_DIR/default_models.sh" unit)" || fail "production status failed"
    [[ "$output" == *'task=unit family=claude agent=opus effort=high active=yes'* ]] \
        || fail "production status did not display the director alias: $output"
)

status_failures=0
test_status_rejects_invalid_launch_options || status_failures=1
test_production_status_displays_the_claude_alias || status_failures=1
[[ "$status_failures" == 0 ]] || exit 1

# Compare every semantic row so edits outside the requested target fail.
assert_registry_matches() {
    diff -u <(registry_records < "$1") <(models_registry_text | registry_records)
}

test_resolve_reads_registry_once() (
    CONF_DIR="$TEST_DIR/read-once"
    write_fixture "$TEST_DIR/base.conf"
    registry_read_probe "$TEST_DIR" "$CONF_DIR/models.conf"
    for task in direct.impl direct.test; do
        : > "$TEST_REGISTRY_READS"
        agents_resolve "$task" || fail "read-count task did not resolve: $task"
        read_count="$(wc -l < "$TEST_REGISTRY_READS")"
        [[ "$read_count" -eq 1 ]] \
            || fail "$task read the registry $read_count times; expected one read per resolve"
        if [[ "$task" == direct.impl ]]; then
            [[ "$AGENT_FAMILY" == codex && "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == high ]] \
                || fail "single-read resolve changed the Codex result"
        else
            [[ "$AGENT_FAMILY" == claude && "$AGENT_MODEL" == opus && "$AGENT_EFFORT" == max ]] \
                || fail "single-read resolve changed the worker pass override"
        fi
    done
    write_fixture "$TEST_DIR/base.conf"
    printf '\n# %0150000d\n' 0 >> "$CONF_DIR/models.conf"
    : > "$TEST_REGISTRY_READS"
    _models_registry_scope --launch agents_resolve production.director \
        || fail "the captured large registry did not resolve"
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == claude:opus:xhigh ]] \
        || fail "the captured large registry changed the director profile"
    [[ "$(wc -l < "$TEST_REGISTRY_READS")" -eq 1 ]] \
        || fail "the large registry did not share its first read"
    echo "models_config single-read tests passed"
)

test_inherited_editor_writes_without_catalog_sync() (
    CONF_DIR="$TEST_DIR/inherited-editor"
    export MODELS_LAUNCH_CONFIGURATION="" MODELS_CONFIG_TIER_ONLY=0
    export CODEX_CONFIG_FILE="$TEST_DIR/editor-codex.toml"
    export CODEX_MODELS_CACHE_FILE="$TEST_DIR/editor-models.json"
    export CODEX_CATALOG_SYNC_STATE_FILE="$TEST_DIR/editor-last-success"
    write_test_registry "$CONF_DIR/models.conf"
    printf '%s\n' 'model = "gpt-test"' > "$CODEX_CONFIG_FILE"
    printf '%s\n' '{"models":[{"slug":"gpt-test","visibility":"list","supported_reasoning_levels":[{"effort":"high"}]}]}' > "$CODEX_MODELS_CACHE_FILE"
    touch -t 200001010000 "$CODEX_CATALOG_SYNC_STATE_FILE"
    touch -t 200001010001 "$CODEX_CONFIG_FILE" "$CODEX_MODELS_CACHE_FILE"
    export MODELS_REGISTRY_EDIT_BASE
    MODELS_REGISTRY_EDIT_BASE="$("$SCRIPT_DIR/../lib/py" - "$SCRIPT_DIR/../.." <<'PYTHON'
import os, sys
from pathlib import Path
with open(sys.argv[1] + "/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib.models_registry import RegistryEditBase
path = Path(os.environ["CONF_DIR"]) / "models.conf"
print(RegistryEditBase(path, path.read_text(), ()).environment({})["MODELS_REGISTRY_EDIT_BASE"])
PYTHON
    )"
    registry_read_probe "$TEST_DIR" "$CONF_DIR/models.conf"
    bash "$SCRIPT_DIR/default_models.sh" worker.implement gpt-test:medium > "$TEST_DIR/editor-output" \
        || fail "the inherited editor write failed"
    # The local save reads under the lock and returns the text it saved.
    [[ "$(wc -l < "$TEST_REGISTRY_READS")" -eq 1 ]] \
        || fail "the inherited editor must read the registry once for the local save: $(cat "$TEST_REGISTRY_READS")"
    grep -q '^worker.implement=codex:gpt-test:medium, claude:opus:high$' "$CONF_DIR/models.conf" \
        || fail "the inherited editor did not publish its row"
)

test_registry_edit_refreshes_readers() (
    CONF_DIR="$TEST_DIR/edit-refresh"
    write_fixture "$TEST_DIR/base.conf"
    agents_resolve direct.impl
    [[ "$AGENT_EFFORT" == high ]] || fail "edit fixture did not start at high effort"
    store_changed_effort() {
        sed 's/^worker.implement=codex:gpt-test:high$/worker.implement=codex:gpt-test:medium/' < <(models_registry_text) \
            > "$TEST_DIR/edited-registry.conf"
        models_registry_store "$TEST_DIR/edited-registry.conf" "test effort edit"
    }
    models_registry_edit store_changed_effort
    agents_resolve direct.impl
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == medium ]] \
        || fail "same-shell resolve kept registry values from before the edit"
    echo "models_config edit refresh tests passed"
)

test_changed_registry_file_refreshes_readers() (
    CONF_DIR="$TEST_DIR/first-registry"
    write_fixture "$TEST_DIR/base.conf"
    mkdir -p "$TEST_DIR/second-registry"
    sed 's/^worker.implement=codex:gpt-test:high$/worker.implement=codex:gpt-test:medium/' "$TEST_DIR/base.conf" \
        > "$TEST_DIR/second-registry/models.conf"
    agents_resolve direct.impl
    [[ "$AGENT_EFFORT" == high ]] || fail "first registry did not resolve high effort"
    CONF_DIR="$TEST_DIR/second-registry"
    agents_resolve direct.impl
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == medium ]] \
        || fail "same-shell resolve kept values from the previous registry file"
    CONF_DIR="$TEST_DIR/first-registry"
    agents_resolve direct.impl
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == high ]] \
        || fail "switching back to the first registry kept the second file's values"
    echo "models_config file refresh tests passed"
)

test_spaced_keys_and_shell_quoting() (
    CONF_DIR="$TEST_DIR/spaced registry"
    write_test_registry "$CONF_DIR/models.conf" roles/worker=codex:gpt-test:high
    sed 's/^worker=codex:gpt-test:high$/  worker = codex:gpt-test:high   # chosen family/' "$CONF_DIR/models.conf" > "$TEST_DIR/spaced.conf"
    mv "$TEST_DIR/spaced.conf" "$CONF_DIR/models.conf"
    cat >> "$CONF_DIR/models.conf" <<'EOF'

[empty]
[quoted]
key = a 'quoted' $(exit 9) value # keep the source comment
EOF
    agents_resolve direct.impl
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == codex:gpt-test:high ]] \
        || fail "spaced keys changed the resolved assignment"
    _models_config_has_section empty || fail "the parser discarded an empty section"
    [[ "$(_models_registry_get quoted key)" == "a 'quoted' \$(exit 9) value" ]] \
        || fail "the shell changed a quoted registry value"
)

test_editor_uses_matching_text_and_values_after_a_concurrent_edit() (
    CONF_DIR="$TEST_DIR/editor-base"
    write_fixture "$TEST_DIR/base.conf"
    cp "$CONF_DIR/models.conf" "$TEST_DIR/editor-before.conf"
    sed 's/^worker.implement=codex:gpt-test:high$/worker.implement=codex:gpt-test:medium/' "$CONF_DIR/models.conf" > "$TEST_DIR/editor-peer.conf"
    registry_read_probe "$TEST_DIR" "$CONF_DIR/models.conf"
    parser="$(declare -f _models_registry_parse)"
    eval "${parser/_models_registry_parse /test_original_registry_parse }"
    _models_registry_parse() {
        test_original_registry_parse "$@"
        cp "$TEST_DIR/editor-peer.conf" "$CONF_DIR/models.conf"
    }
    validate_editor_base() {
        models_registry_text > "$TEST_DIR/editor-source.conf"
        cmp "$TEST_DIR/editor-before.conf" "$TEST_DIR/editor-source.conf" \
            || fail "editor source text changed after the read"
        [[ "$(_models_registry_get roles worker.implement.model)" == codex:gpt-test:high ]] \
            || fail "editor validation read another generation"
    }
    models_registry_edit validate_editor_base
    [[ "$(wc -l < "$TEST_REGISTRY_READS")" -eq 1 ]] || fail "editor read more than one base"
    cmp "$TEST_DIR/editor-peer.conf" "$CONF_DIR/models.conf" || fail "editor replaced the concurrent edit"
)

test_resolve_reads_registry_once
test_inherited_editor_writes_without_catalog_sync
test_registry_edit_refreshes_readers
test_changed_registry_file_refreshes_readers
test_spaced_keys_and_shell_quoting
test_editor_uses_matching_text_and_values_after_a_concurrent_edit

test_model_families() (
    CONF_DIR="$TEST_DIR/families"
    # /default_models sources the resolver in a child; keep the freshness gate closed
    # so these effort-less cache fixtures exercise resolution alone.
    MODELS_CONFIG_TIER_ONLY=1
    export MODELS_CONFIG_TIER_ONLY
    write_test_registry "$CONF_DIR/models.conf" --replace-provided-sections \
        roles/worker.implement=codex:sol:xhigh \
        roles/worker.test=codex:sol: \
        roles/worker.fix=codex:gpt-6.9-sol:high \
        roles/designer=codex:sol:max \
        roles/design_reviewer=codex:terra:high \
        roles/worker.review=claude:haiku:high \
        codex.agents/gpt-6.9-sol=high,max \
        codex.agents/gpt-6.10-sol=medium,high,xhigh \
        codex.agents/gpt-9-sol=high,max \
        codex.agents/gpt-6-terra=high \
        codex.families/sol=gpt-6.9-sol \
        codex.families/terra \
        claude.agents/haiku=low,medium,high,xhigh,max \
        claude.families/haiku=haiku
    cat > "$CODEX_MODELS_CACHE_FILE" <<'EOF'
{"models":[
  {"slug":"gpt-6.10-sol","visibility":"list"},
  {"slug":"gpt-9-sol","visibility":"hide"},
  {"slug":"gpt-6-terra","visibility":"list"},
  {"slug":"gpt-6.9-sol","visibility":"list"},
  {"slug":"gpt-99-solar","visibility":"list"}
]}
EOF

    agents_resolve direct.impl || fail "Codex model family did not resolve"
    [[ "$AGENT_FAMILY" == codex && "$AGENT_MODEL" == gpt-6.10-sol && "$AGENT_EFFORT" == xhigh ]] \
        || fail "sol did not select the highest numeric visible version from the current cache"
    [[ "$(agents_codex_args)" == '-m gpt-6.10-sol -c model_reasoning_effort="xhigh"' ]] \
        || fail "Codex launch arguments did not use the resolved family slug"
    agents_resolve direct.test || fail "bare Codex model family did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.10-sol && -z "$AGENT_EFFORT" ]] \
        || fail "bare family did not preserve the CLI's default effort"
    agents_resolve direct.fix || fail "full slug stopped resolving beside a family row"
    [[ "$AGENT_MODEL" == gpt-6.9-sol && "$AGENT_EFFORT" == high ]] \
        || fail "full slug was upgraded to the newest family model"

    assert_fails "family effort only supported by an older slug" agents_resolve design_roles.designer
    stderr_out="$(agents_resolve design_roles.designer 2>&1 >/dev/null || true)"
    [[ "$stderr_out" == *"effort 'max' is not allowed"* ]] \
        || fail "invalid family effort was reported as an unknown model"
    assert_fails "cache family absent from [codex.families]" agents_resolve design_roles.reviewer

    admin_output="$(bash "$SCRIPT_DIR/default_models.sh" worker)" \
        || fail "/default_models could not display family assignments"
    family_display="$(printf '%s\n' "$admin_output" | awk '$1 == "task=worker.implement" { print }')"
    [[ "$family_display" == *" word=sol"* && "$family_display" == *" agent=gpt-6.10-sol "* ]] \
        || fail "/default_models did not display both the family word and its current slug"

    # Unreadable and hidden-only caches must never fall back to the
    # previously generated family row. Explicit slugs remain usable offline.
    no_model_message="no Codex model for 'sol' in ~/.codex/models_cache.json; run codex once to refresh the cache, or name the full slug"
    for cache_state in other-family hidden-only missing empty malformed unreadable; do
        expected_error="the models cache could not be read: $CODEX_MODELS_CACHE_FILE"
        case "$cache_state" in
            other-family) printf '%s\n' '{"models":[{"slug":"gpt-6-astra","visibility":"list"}]}' > "$CODEX_MODELS_CACHE_FILE"; expected_error="$no_model_message" ;;
            hidden-only) printf '%s\n' '{"models":[{"slug":"gpt-9-sol","visibility":"hide"}]}' > "$CODEX_MODELS_CACHE_FILE"; expected_error="$no_model_message" ;;
            missing) rm -f "$CODEX_MODELS_CACHE_FILE" ;;
            empty) : > "$CODEX_MODELS_CACHE_FILE" ;;
            malformed) printf '%s\n' '{invalid' > "$CODEX_MODELS_CACHE_FILE" ;;
            unreadable)
                printf '%s\n' '{"models":[{"slug":"gpt-6.10-sol","visibility":"list"}]}' > "$CODEX_MODELS_CACHE_FILE"
                chmod 000 "$CODEX_MODELS_CACHE_FILE"
                ;;
        esac
        # Root can read mode-000 files, so it cannot exercise this case.
        if [[ "$cache_state" == unreadable && -r "$CODEX_MODELS_CACHE_FILE" ]]; then
            chmod 600 "$CODEX_MODELS_CACHE_FILE"
            continue
        fi
        resolve_status=0
        stderr_out="$(agents_resolve direct.impl 2>&1 >/dev/null)" || resolve_status=$?
        [[ "$resolve_status" -eq 1 && "$stderr_out" == *"$expected_error"* ]] \
            || fail "$cache_state cache did not refuse sol with the named recovery message: $stderr_out"
        if [[ "$expected_error" != "$no_model_message" && "$stderr_out" == *"no Codex model"* ]]; then
            fail "$cache_state cache was mistaken for a missing model"
        fi
        agents_resolve direct.fix || fail "full slug required a usable cache ($cache_state)"
        [[ "$AGENT_MODEL" == gpt-6.9-sol && "$AGENT_EFFORT" == high ]] \
            || fail "offline full slug resolved incorrectly ($cache_state)"
        agents_resolve direct.review || fail "Claude alias required a Codex cache ($cache_state)"
        [[ "$AGENT_MODEL" == haiku && "$AGENT_EFFORT" == high ]] \
            || fail "Claude family alias was not passed to its CLI"
        [[ "$cache_state" != unreadable ]] || chmod 600 "$CODEX_MODELS_CACHE_FILE"
    done
    rm -f "$CODEX_MODELS_CACHE_FILE"

    for catalog_case in at-minimum above-minimum below-minimum no-catalog newest-catalog \
        null-minimum absent-minimum missing-target malformed-catalog; do
        for word in fable opus sonnet haiku; do
            export CLAUDE_CONFIG_DIR="$TEST_DIR/claude-$catalog_case-$word"
            catalog_dir="$CLAUDE_CONFIG_DIR/cache/model-catalog"
            mkdir -p "$catalog_dir" "$CLAUDE_CONFIG_DIR/bin"
            cat > "$CLAUDE_CONFIG_DIR/bin/claude" <<'EOF'
#!/bin/sh
printf '%s (Claude Code)\n' "$TEST_CLAUDE_VERSION"
EOF
            chmod +x "$CLAUDE_CONFIG_DIR/bin/claude"
            export TEST_CLAUDE_VERSION=2.1.319
            minimum='"2.1.319"'
            target="claude-$word-fixture-current"
            expected_model="$target"
            case "$catalog_case" in
                above-minimum) TEST_CLAUDE_VERSION=2.1.1000 ;;
                below-minimum) TEST_CLAUDE_VERSION=2.1.99; expected_model="$word" ;;
                no-catalog|missing-target|malformed-catalog) expected_model="$word" ;;
                null-minimum) minimum=null; TEST_CLAUDE_VERSION=1.0.0 ;;
                absent-minimum) minimum=null; TEST_CLAUDE_VERSION=1.0.0 ;;
            esac
            write_test_registry "$CONF_DIR/models.conf" --replace-provided-sections \
                "roles/worker.implement=claude:$word:high" \
                "claude.agents/$word=low,medium,high,max" \
                "claude.families/$word=$word"
            if [[ "$catalog_case" != no-catalog ]]; then
                jq -n --arg word "$word" --arg target "$target" --argjson minimum "$minimum" \
                    --arg catalog_case "$catalog_case" '
                    {fetchedAt: 2000, catalog: {config: {
                        provider_alias_targets: {($word): {default: $target}},
                        models: [
                            {id: "claude-unrelated-fixture", min_claude_code_version: "999.0.0"},
                            ({id: $target, min_claude_code_version: $minimum}
                             | if $catalog_case == "absent-minimum" then del(.min_claude_code_version) else . end)
                        ]
                    }}}' > "$catalog_dir/a-current-cc.json"
            fi
            if [[ "$catalog_case" == newest-catalog ]]; then
                jq --arg word "$word" --arg target "claude-$word-fixture-old" '
                    .fetchedAt = 1000
                    | .catalog.config.provider_alias_targets[$word].default = $target
                    | .catalog.config.models = [{id: $target}]' \
                    "$catalog_dir/a-current-cc.json" > "$catalog_dir/z-old-cc.json"
                jq '.fetchedAt = 3000' "$catalog_dir/z-old-cc.json" > "$catalog_dir/newest-web.json"
            fi
            if [[ "$catalog_case" == missing-target ]]; then
                jq --arg word "$word" 'del(.catalog.config.provider_alias_targets[$word])' \
                    "$catalog_dir/a-current-cc.json" > "$catalog_dir/without-target.json"
                mv "$catalog_dir/without-target.json" "$catalog_dir/a-current-cc.json"
            elif [[ "$catalog_case" == malformed-catalog ]]; then
                printf '%s\n' '{invalid' > "$catalog_dir/a-current-cc.json"
            fi
            PATH="$CLAUDE_CONFIG_DIR/bin:$PATH" agents_resolve direct.impl \
                || fail "$catalog_case: $word did not resolve"
            [[ "$AGENT_FAMILY" == claude && "$AGENT_MODEL" == "$word" && "$AGENT_EFFORT" == high ]] \
                || fail "$catalog_case: $word did not preserve its family word and effort"
            resolved_model="$(PATH="$CLAUDE_CONFIG_DIR/bin:$PATH" _agents_model_slug claude "$AGENT_MODEL")" \
                || fail "$catalog_case: $word did not resolve at launch"
            [[ "$resolved_model" == "$expected_model" ]] \
                || fail "$catalog_case: $word resolved to $resolved_model; expected $expected_model"
        done
    done
    echo "models_config model-family tests passed"
)

test_model_families

test_family_repairs() (
    CONF_DIR="$TEST_DIR/family-repairs"
    CODEX_MODELS_CACHE_FILE="$TEST_DIR/family-repairs.json"
    MODELS_CONFIG_TIER_ONLY=1
    export MODELS_CONFIG_TIER_ONLY
    write_test_registry "$CONF_DIR/models.conf" --replace-provided-sections \
        'roles/worker.implement=codex:gpt-6.1-sol:xhigh, claude:haiku:high' \
        'roles/worker.review=codex:gpt-6.1-sol:high, claude:haiku:max' \
        roles/worker.test=codex:sol:high \
        'roles/worker.fix=claude:haiku:high, codex:gpt-6.1-sol:high' \
        codex.agents/gpt-6.1-sol=high,xhigh,max \
        codex.agents/gpt-6.01-sol=high,xhigh,max \
        codex.families/sol=gpt-6.1-sol \
        claude.agents/haiku=low,medium,high,xhigh,max \
        claude.families/haiku=haiku
    # A newly visible release cannot launch until its catalog row is known.
    cat > "$CODEX_MODELS_CACHE_FILE" <<'EOF'
{"models":[
  {"slug":"gpt-6.1-sol","visibility":"list","supported_reasoning_levels":[{"effort":"high"}]},
  {"slug":"gpt-7-sol","visibility":"list"}
]}
EOF
    agents_resolve direct.test || fail "incomplete newest release blocked the usable family model"
    [[ "$AGENT_MODEL" == gpt-6.1-sol ]] \
        || fail "family selected a new release without a catalog row"

    # Equal numeric versions use the same slug regardless of cache order.
    for slug_order in 'gpt-6.1-sol gpt-6.01-sol' 'gpt-6.01-sol gpt-6.1-sol'; do
        read -r first_slug second_slug <<< "$slug_order"
        printf '{"models":[{"slug":"%s","visibility":"list"},{"slug":"%s","visibility":"list"}]}\n' \
            "$first_slug" "$second_slug" > "$CODEX_MODELS_CACHE_FILE"
        agents_resolve direct.test || fail "equal-version family candidates did not resolve"
        [[ "$AGENT_MODEL" == gpt-6.1-sol ]] \
            || fail "numeric version tie depended on cache order: $slug_order"
    done

    models_registry_text > "$TEST_DIR/family-row-before.conf"
    sed 's/^worker.review=codex:gpt-6.1-sol:high,/worker.review=codex:sol:max,/' \
        "$TEST_DIR/family-row-before.conf" > "$TEST_DIR/family-row-expected.conf"
    bash "$SCRIPT_DIR/default_models.sh" worker.review sol:max > "$TEST_DIR/family-admin-output" \
        || fail "/default_models worker.review sol:max rejected a valid family edit"
    assert_registry_matches "$TEST_DIR/family-row-expected.conf" \
        || fail "family row edit stored a slug or changed another registry row"
    agents_resolve direct.review || fail "stored family review row did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.1-sol && "$AGENT_EFFORT" == max ]] \
        || fail "stored family review row lost its effort"

    # The all-function command stores the word while preserving each effort.
    sed -e 's/^worker.implement=codex:gpt-6.1-sol:/worker.implement=codex:sol:/' \
        -e 's/^worker.fix=claude:haiku:high, codex:gpt-6.1-sol:high$/worker.fix=codex:sol:high, claude:haiku:high/' \
        "$TEST_DIR/family-row-expected.conf" > "$TEST_DIR/family-sweep-expected.conf"
    bash "$SCRIPT_DIR/default_models.sh" sol > "$TEST_DIR/family-admin-output" \
        || fail "/default_models sol rejected a valid family sweep"
    assert_registry_matches "$TEST_DIR/family-sweep-expected.conf" \
        || fail "family sweep expanded the word to a slug, lost efforts, or changed unrelated rows"
    agents_resolve direct.impl || fail "swept family implementation row did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.1-sol && "$AGENT_EFFORT" == xhigh ]] \
        || fail "family sweep changed the implementation effort"

    bash "$SCRIPT_DIR/default_models.sh" worker.review sol:high > "$TEST_DIR/family-admin-output"
    grep -Fq 'task=worker.review family=codex agent=gpt-6.1-sol effort=high active=yes' "$TEST_DIR/family-admin-output" \
        || fail "worker.review did not use the selected effort"

    bash "$SCRIPT_DIR/default_models.sh" worker.fix haiku:high > "$TEST_DIR/family-admin-output"
    write_test_registry "$CONF_DIR/models.conf" --update \
        roles/worker.implement=claude:haiku:high roles/worker.test=claude:haiku:high \
        roles/worker.review=codex:gpt-6.1-sol:max
    rm "$CODEX_MODELS_CACHE_FILE"
    no_model_message="the models cache could not be read: $CODEX_MODELS_CACHE_FILE"
    admin_output="$(bash "$SCRIPT_DIR/default_models.sh" worker)" \
        || fail "missing cache blocked status for a function running on Claude"
    dormant_display="$(printf '%s\n' "$admin_output" | awk '/^task=worker.fix family=codex /')"
    [[ "$dormant_display" == *"sol (unresolved: $no_model_message"* && "$dormant_display" == *"active=no"* ]] \
        || fail "status omitted the unresolved dormant family and its recovery reason: $admin_output"
    [[ "$admin_output" == *"task=worker.fix family=claude agent=haiku effort=high active=yes"* \
        && "$admin_output" == *"# current family: mixed"* ]] \
        || fail "unresolved Codex status stopped before the active Claude row"
    agents_resolve direct.fix || fail "unresolved dormant family blocked a Claude launch"
    [[ "$AGENT_MODEL" == haiku ]] || fail "Claude launch used the dormant family"
    write_test_registry "$CONF_DIR/models.conf" --update roles/worker.test=codex:sol:high
    resolve_status=0
    stderr_out="$(agents_resolve direct.test 2>&1 >/dev/null)" || resolve_status=$?
    [[ "$resolve_status" -eq 1 && "$stderr_out" == *"$no_model_message"* ]] \
        || fail "a launch needing the unresolved family did not fail with the recovery reason"
    echo "models_config family repair tests passed"
)

test_family_repairs
admin() {
    CODEX_CONFIG_FILE="$CODEX_CONFIG_FILE" \
        CODEX_MODELS_CACHE_FILE="$CODEX_MODELS_CACHE_FILE" \
        CODEX_CATALOG_SYNC_STATE_FILE="$CODEX_CATALOG_SYNC_STATE_FILE" \
        bash "$SCRIPT_DIR/default_models.sh" "$@"
}

test_canonical_profiles() (
    CONF_DIR="$TEST_DIR/canonical"
    mkdir -p "$CONF_DIR"
    write_test_registry "$CONF_DIR/models.conf" --replace-section roles
    cat >> "$CONF_DIR/models.conf" <<'EOF'

[roles]
unit=claude:opus:high
unit.ops%231/na%2Eme%20%3D%20caf%C3%A9%25=codex:gpt-test:medium
unit.na%2Eme%20%3D%20caf%C3%A9%25=claude:sonnet:max
unit.single=claude:sonnet:high
showrunner.ops%231=claude:opus:high
showrunner.ops%25231=claude:sonnet:max
worker.implement=codex:gpt-test:
worker.test=codex:gpt-test:high

[service_tiers]
worker=flex
worker.implement=fast
EOF
    cat > "$CONF_DIR/cli.conf" <<'EOF'
interactive.family=claude
interactive.claude.model=sonnet:high
merge_branch.family=codex
merge_branch.codex.model=gpt-test:medium
merge_branch.codex.service_tier=default
EOF
    agents_resolve_profile 'unit.ops%231/na%2Eme%20%3D%20caf%C3%A9%25.model' unit.model 1
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == codex:gpt-test:medium ]] \
        || fail "encoded unit profile did not resolve"
    while read -r unique_name expected; do
        agents_resolve_profile unit.east/single.model unit.model "$unique_name"
        [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == "$expected" ]] \
            || fail "bare unit fallback did not match verified uniqueness"
    done <<'EOF'
1 claude:sonnet:high
0 claude:opus:high
EOF
    agents_resolve_profile showrunner.ops%231.model
    [[ "$AGENT_MODEL:$AGENT_EFFORT" == opus:high ]] || fail "literal hash profile did not resolve"
    agents_resolve_profile showrunner.ops%25231.model
    [[ "$AGENT_MODEL:$AGENT_EFFORT" == sonnet:max ]] || fail "literal percent profile collided with the hash profile"
    agents_resolve direct.impl
    [[ "$(agents_codex_args)" == '-m gpt-test -c service_tier="fast"' ]] \
        || fail "implement did not preserve native effort or its pass tier"
    agents_resolve_profile worker.implement.model
    [[ "$(agents_codex_args)" == '-m gpt-test -c service_tier="fast"' ]] \
        || fail "the worker pass profile did not resolve without a default key"
    agents_resolve direct.test
    [[ "$AGENT_SERVICE_TIER" == flex ]] || fail "test did not inherit the worker tier"
    output="$(agents_list_assignments)"
    [[ "$output" == *'task=cli.merge_branch family=codex agent=gpt-test effort=medium tier=default'* ]] \
        || fail "canonical CLI selection did not appear in assignment status"
    output="$(agents_list_function production)"
    [[ "$output" == *'task=unit family=claude agent=opus effort=high'* ]] \
        || fail "canonical unit default did not appear in function status"

    cp "$CONF_DIR/models.conf" "$CONF_DIR/before-production-refusal.conf"
    while read -r task model; do
        if output="$(admin "$task" "$model" 2>&1)"; then
            fail "a production edit selected Codex: $task"
        fi
        [[ "$output" == 'ERROR: units and showrunners start only on Claude until the pilot ends' ]] \
            || fail "the production edit gave the wrong error: $output"
    done <<'EOF'
unit gpt-test
unit gpt-test:medium
EOF
    cmp "$CONF_DIR/before-production-refusal.conf" "$CONF_DIR/models.conf" \
        || fail "the production edit changed the registry"
)
test_canonical_profiles

test_cli_family_switch() (
    local checkout="$1" output
    cp "$CONF_DIR/models.conf" "$checkout/models-before-cli.conf"
    cat >> "$CONF_DIR/cli.conf" <<'EOF'
merge_branch.claude.model=opus:high
merge_branch.claude.model.west=opus:bad
EOF
    cp "$CONF_DIR/cli.conf" "$checkout/cli-invalid.conf"
    if output="$(admin cli claude 2>&1)"; then
        fail "the CLI family switch accepted an invalid host model"
    fi
    [[ "$output" == *"effort 'bad' is not allowed for agent 'opus'"* ]] \
        || fail "the CLI family switch gave the wrong model error: $output"
    cmp "$checkout/cli-invalid.conf" "$CONF_DIR/cli.conf" || fail "the refused switch changed CLI choices"
    cp "$checkout/cli-before.conf" "$CONF_DIR/cli.conf"
    sed 's/^interactive.family=codex$/interactive.family=claude/' "$CONF_DIR/cli.conf" > "$checkout/cli-input.conf"
    cp "$checkout/cli-input.conf" "$CONF_DIR/cli.conf"
    output="$(admin cli codex)" || fail "the CLI family switch failed"
    cmp "$checkout/cli-before.conf" "$CONF_DIR/cli.conf" || fail "the CLI family switch changed unrelated settings"
    cmp "$checkout/models-before-cli.conf" "$CONF_DIR/models.conf" || fail "the CLI family switch changed models.conf"
    [[ "$output" == *'task=cli.interactive family=codex agent=gpt-test effort=high'* ]] \
        || fail "the CLI family switch did not report the saved family"
    output="$(admin cli claude)" || fail "the reverse CLI family switch failed"
    cmp "$checkout/cli-input.conf" "$CONF_DIR/cli.conf" || fail "the switch changed a tool without a target model"
    [[ "$output" == *'# kept cli.merge_branch on codex: no claude pair for cli.merge_branch'* ]] \
        || fail "the CLI family switch did not report the kept tool"
    admin cli codex >/dev/null || fail "the second CLI family switch failed"
)

test_cli_family_switch_uses_the_refreshed_catalog() (
    local checkout="$TEST_DIR/cli-family-refresh" output
    export CONF_DIR="$checkout/config" XDG_STATE_HOME="$checkout/state"
    export CODEX_CONFIG_FILE="$checkout/codex.toml" CODEX_MODELS_CACHE_FILE="$checkout/models.json"
    export CODEX_CATALOG_SYNC_STATE_FILE="$checkout/last_success"
    unset MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_EDIT_BASE
    write_test_registry "$CONF_DIR/models.conf" --replace-section roles roles/unit=claude:opus:high
    cat > "$CONF_DIR/cli.conf" <<'EOF'
# one of: claude, codex
interactive.family=claude

# agent: claude
interactive.claude.model=opus:high

# agent: codex
interactive.codex.model=gpt-refresh-fixture:medium
EOF
    git -C "$checkout" init -q --template=
    git -C "$checkout" add config
    git -C "$checkout" -c user.name=Fixture -c user.email=fixture@example.invalid \
        -c core.hooksPath=/dev/null -c commit.gpgsign=false commit -qm 'Seed CLI settings for catalog refresh'
    printf '%s\n' 'model = "gpt-refresh-fixture"' > "$CODEX_CONFIG_FILE"
    printf '%s\n' '{"models":[{"slug":"gpt-refresh-fixture","visibility":"list","supported_reasoning_levels":[{"effort":"medium"}]}]}' \
        > "$CODEX_MODELS_CACHE_FILE"
    export MODELS_REGISTRY_EDIT_BASE
    MODELS_REGISTRY_EDIT_BASE="$(MODELS_CONFIG_TIER_ONLY=1 "$SCRIPT_DIR/../lib/py" - "$SCRIPT_DIR/../.." <<'PYTHON'
import os, sys
with open(sys.argv[1] + "/scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib.models_registry import edit_base
print(edit_base(os.environ).environment({})["MODELS_REGISTRY_EDIT_BASE"])
PYTHON
    )"
    output="$(admin cli codex)" || fail "the CLI family switch rejected the model from refresh"
    grep -Fxq 'interactive.family=codex' "$CONF_DIR/cli.conf" || fail "the CLI family switch did not save the family"
    [[ "$output" == *'task=cli.interactive family=codex agent=gpt-refresh-fixture effort=medium active=yes'* ]] \
        || fail "the CLI status did not show the model from refresh: $output"
)
test_cli_family_switch_uses_the_refreshed_catalog

test_approved_role_writes() (
    local checkout="$TEST_DIR/approved-roles"
    export CONF_DIR="$checkout/config" XDG_STATE_HOME="$checkout/state"
    mkdir -p "$CONF_DIR"
    unset MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_EDIT_BASE
    cat > "$CONF_DIR/models.conf" <<'EOF'
[roles]
unit=claude:opus:high
showrunner=claude:opus:high
worker=codex:gpt-test:high, claude:opus:high
designer=codex:gpt-test:medium
design_reviewer=codex:gpt-test:medium

[codex.agents]
gpt-test=low,medium,high

[claude.agents]
opus=low,medium,high
sonnet=low,medium,high
EOF
    admin unit sonnet > "$CONF_DIR/status"
    grep -Fxq 'showrunner=claude:opus:high' "$CONF_DIR/models.conf" || fail "unit sonnet changed the showrunner"
    grep -Fxq 'unit=claude:sonnet:' "$CONF_DIR/models.conf" || fail "unit did not use the native effort"
    admin unit opus:high > "$CONF_DIR/status"
    grep -Fxq 'showrunner=claude:opus:high' "$CONF_DIR/models.conf" || fail "unit changed the showrunner"
    admin unit fast > "$CONF_DIR/status"
    grep -Fxq 'unit=fast' "$CONF_DIR/models.conf" || fail "unit did not save the tier"
    admin design_reviewer sonnet:high > "$CONF_DIR/status"
    grep -Fxq 'design_reviewer=claude:sonnet:high, codex:gpt-test:medium' "$CONF_DIR/models.conf" \
        || fail "design_reviewer did not keep its Codex entry"
    admin worker claude > "$CONF_DIR/status"
    grep -Fx 'worker=claude:opus:high, codex:gpt-test:high' "$CONF_DIR/models.conf" \
        || fail "the family switch did not reorder the worker row"
    admin designer claude > "$CONF_DIR/status"
    grep -F '# kept [roles] designer on codex: no claude pair for designer' "$CONF_DIR/status" \
        || fail "a role with one entry must keep its family when the switch names no model"
    admin designer sonnet:high > "$CONF_DIR/status"
    grep -Fx 'designer=claude:sonnet:high, codex:gpt-test:medium' "$CONF_DIR/models.conf" \
        || fail "the named model switch did not retain the previous entry"
    if admin unit gpt-test:high > "$CONF_DIR/status" 2>&1; then
        fail "the unit default changed during the Codex pilot"
    fi
    grep -Fxq 'unit=claude:opus:high' "$CONF_DIR/models.conf" || fail "the unit default changed"
    admin showrunner gpt-test:high > "$CONF_DIR/status"
    grep -Fxq 'showrunner=codex:gpt-test:high, claude:opus:high' "$CONF_DIR/models.conf" \
        || fail "the named model move did not add the showrunner's Codex entry"
    admin worker.test flex > "$CONF_DIR/status"
    grep -Fx '[service_tiers] worker.test=flex' < <(registry_records < "$CONF_DIR/models.conf") \
        || fail "the tier edit did not write the approved section"

    cat > "$CONF_DIR/cli.conf" <<'EOF'
# one of: claude, codex
interactive.family=codex

# agent: codex
interactive.codex.model=gpt-test:high

# agent: claude
interactive.claude.model=opus:high

# one of: claude, codex
merge_branch.family=codex

# agent: codex
merge_branch.codex.model=gpt-test:medium

# one of: claude, codex
hand_made.family=claude

# agent: claude
hand_made.claude.model=opus:high
EOF
    git -C "$checkout" init -q --template=
    git -C "$checkout" add config
    git -C "$checkout" -c user.name=Fixture -c user.email=fixture@example.invalid \
        -c core.hooksPath=/dev/null -c commit.gpgsign=false commit -qm 'Seed approved CLI settings'
    cp "$CONF_DIR/cli.conf" "$checkout/cli-before.conf"
    admin claude > "$checkout/status"
    cmp "$checkout/cli-before.conf" "$CONF_DIR/cli.conf" || fail "a role family change changed CLI choices"
    admin cli.interactive opus:high > "$checkout/status"
    cmp "$checkout/cli-before.conf" "$CONF_DIR/cli.conf" || fail "an unchanged model changed CLI choices"
    test_cli_family_switch "$checkout"
    admin cli.merge_branch fast > "$checkout/status"
    grep -Fxq 'merge_branch.codex.service_tier=fast' "$CONF_DIR/cli.conf" || fail "the CLI tier was not saved"
    admin cli.hand_made opus:medium > "$checkout/status" || fail "the hand_made edit failed"
    grep -Fxq 'hand_made.claude.model=opus:medium' "$CONF_DIR/cli.conf" || fail "the hand_made edit did not save"
    grep -q '^task=cli.interactive ' "$checkout/status" || fail "the CLI edit omitted interactive"
    grep -q '^task=cli.merge_branch ' "$checkout/status" || fail "the CLI edit omitted merge_branch"
    cp "$CONF_DIR/models.conf" "$checkout/models-before-error.conf"
    cp "$CONF_DIR/cli.conf" "$checkout/cli-before-error.conf"
    if bash -c 'if source "$0"; then exit 0; else exit 1; fi' "$SCRIPT_DIR/default_models.sh" missing opus > "$checkout/status" 2>&1; then
        fail "the conditional command accepted an unknown role"
    fi
    grep -q 'unknown role' "$checkout/status" || fail "the conditional command omitted the role error"
    cmp "$checkout/models-before-error.conf" "$CONF_DIR/models.conf" || fail "an unknown role changed models"
    cmp "$checkout/cli-before-error.conf" "$CONF_DIR/cli.conf" || fail "an unknown role changed CLI choices"
)
test_approved_role_writes

echo "models_config tests passed"

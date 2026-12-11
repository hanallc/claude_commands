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

write_test_registry "$TEST_DIR/base.conf" --replace-provided-sections --replace-section claude.families \
    assignments/alpha=codex \
    assignments/alpha.claude_task=claude \
    assignments/bare=codex \
    assignments/bare_catalog=codex \
    assignments/bare_catalog_effort=codex \
    assignments/missing_set=codex \
    assignments/bad_agent=codex \
    assignments/bad_effort=codex \
    assignments/empty_effort=codex \
    assignments/switchable=codex \
    assignments/assignable=codex \
    assignments/editable=codex \
    assignments/literal=codex \
    assignments/literalxwork=claude \
    alpha.codex/work=gpt-test:high \
    alpha.claude/claude_task=opus:max \
    bare.codex/work=gpt-test \
    bare_catalog.codex/work=gpt-bare \
    bare_catalog_effort.codex/work=gpt-bare:high \
    bad_agent.codex/work=gpt-missing:high \
    bad_effort.codex/work=gpt-test:xhigh \
    empty_effort.codex/work=gpt-test: \
    switchable.codex/work=gpt-test:high \
    switchable.claude/work=opus:max \
    switchable.claude/broken=missing:max \
    assignable.codex/work=gpt-test:high \
    assignable.claude/work=opus:max \
    'editable.codex/work=gpt-test:high    # alias: edit' \
    editable.claude/work=opus:max \
    literal.codex/work=gpt-test:high \
    literal.claude/work=opus:max \
    codex.agents/gpt-test=low,medium,high \
    codex.agents/gpt-bare= \
    'codex.agents/gpt\bs=low' \
    codex.agents/collide=low \
    claude.agents/opus=low,medium,high,max \
    claude.agents/collide=low

write_test_registry "$TEST_DIR/list.conf" --replace-provided-sections \
    assignments/override=codex \
    assignments/override.work=claude \
    override.codex/work=gpt-test:high \
    override.claude/work=opus:max \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max

write_test_registry "$TEST_DIR/switchall.conf" --replace-provided-sections \
    assignments/one=codex \
    assignments/one.work=codex \
    'assignments/two=codex    # trailing comment' \
    one.codex/work=gpt-test:high \
    one.claude/work=opus:max \
    two.codex/work=gpt-test:high \
    two.claude/work=opus:max \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max

write_test_registry "$TEST_DIR/model.conf" --replace-provided-sections \
    assignments/one=claude \
    assignments/one.work=claude \
    'assignments/two=claude    # trailing comment' \
    one.codex/work=gpt-test:high \
    one.codex/bare=gpt-test \
    one.claude/work=opus:max \
    one.claude/bare=opus \
    'two.codex/work=gpt-test:medium    # alias: w' \
    two.claude/work=opus:max \
    codex.agents/gpt-test=low,medium,high \
    codex.agents/gpt-new=low,medium,high \
    codex.agents/gpt-low=low \
    claude.agents/opus=low,medium,high,max \
    claude.agents/sonnet=low,medium,high,max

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

# Compare every semantic row so edits outside the requested target fail.
assert_registry_matches() {
    diff -u <(registry_records < "$1") <(models_registry_text | registry_records)
}

test_resolve_reads_registry_once() (
    CONF_DIR="$TEST_DIR/read-once"
    write_fixture "$TEST_DIR/base.conf"
    registry_read_probe "$TEST_DIR" "$CONF_DIR/models.conf"
    for task in alpha.work alpha.claude_task; do
        : > "$TEST_REGISTRY_READS"
        agents_resolve "$task" || fail "read-count task did not resolve: $task"
        read_count="$(wc -l < "$TEST_REGISTRY_READS")"
        [[ "$read_count" -eq 1 ]] \
            || fail "$task read the registry $read_count times; expected one read per resolve"
        if [[ "$task" == alpha.work ]]; then
            [[ "$AGENT_FAMILY" == codex && "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == high ]] \
                || fail "single-read resolve changed the Codex result"
        else
            [[ "$AGENT_FAMILY" == claude && "$AGENT_MODEL" == opus && "$AGENT_EFFORT" == max ]] \
                || fail "single-read resolve changed the exact-task override"
        fi
    done
    write_fixture "$TEST_DIR/production.conf"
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
    bash "$SCRIPT_DIR/default_models.sh" direct.impl gpt-test:medium > "$TEST_DIR/editor-output" \
        || fail "the inherited editor write failed"
    # The local save reads under the lock and returns the text it saved.
    [[ "$(wc -l < "$TEST_REGISTRY_READS")" -eq 1 ]] \
        || fail "the inherited editor must read the registry once for the local save: $(cat "$TEST_REGISTRY_READS")"
    grep -q '^impl=gpt-test:medium$' "$CONF_DIR/models.conf" \
        || fail "the inherited editor did not publish its row"
)

test_registry_edit_refreshes_readers() (
    CONF_DIR="$TEST_DIR/edit-refresh"
    write_fixture "$TEST_DIR/base.conf"
    agents_resolve alpha.work
    [[ "$AGENT_EFFORT" == high ]] || fail "edit fixture did not start at high effort"
    store_changed_effort() {
        sed 's/^work=gpt-test:high$/work=gpt-test:medium/' < <(models_registry_text) \
            > "$TEST_DIR/edited-registry.conf"
        models_registry_store "$TEST_DIR/edited-registry.conf" "test effort edit"
    }
    models_registry_edit store_changed_effort
    agents_resolve alpha.work
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == medium ]] \
        || fail "same-shell resolve kept registry values from before the edit"
    echo "models_config edit refresh tests passed"
)

test_changed_registry_file_refreshes_readers() (
    CONF_DIR="$TEST_DIR/first-registry"
    write_fixture "$TEST_DIR/base.conf"
    mkdir -p "$TEST_DIR/second-registry"
    sed 's/^work=gpt-test:high$/work=gpt-test:medium/' "$TEST_DIR/base.conf" \
        > "$TEST_DIR/second-registry/models.conf"
    agents_resolve alpha.work
    [[ "$AGENT_EFFORT" == high ]] || fail "first registry did not resolve high effort"
    CONF_DIR="$TEST_DIR/second-registry"
    agents_resolve alpha.work
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == medium ]] \
        || fail "same-shell resolve kept values from the previous registry file"
    CONF_DIR="$TEST_DIR/first-registry"
    agents_resolve alpha.work
    [[ "$AGENT_MODEL" == gpt-test && "$AGENT_EFFORT" == high ]] \
        || fail "switching back to the first registry kept the second file's values"
    echo "models_config file refresh tests passed"
)

test_spaced_keys_and_shell_quoting() (
    CONF_DIR="$TEST_DIR/spaced registry"
    write_test_registry "$CONF_DIR/models.conf" assignments/direct=codex
    sed 's/^direct=codex$/  direct = codex   # chosen family/' "$CONF_DIR/models.conf" > "$TEST_DIR/spaced.conf"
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
    sed 's/^work=gpt-test:high$/work=gpt-test:medium/' "$CONF_DIR/models.conf" > "$TEST_DIR/editor-peer.conf"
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
        [[ "$(_models_registry_get alpha.codex work)" == gpt-test:high ]] \
            || fail "editor validation read another generation"
    }
    models_registry_edit validate_editor_base
    [[ "$(wc -l < "$TEST_REGISTRY_READS")" -eq 1 ]] || fail "editor read more than one base"
    cmp "$TEST_DIR/editor-peer.conf" "$CONF_DIR/models.conf" || fail "editor replaced the concurrent edit"
)

test_model_families() (
    # Keep these fixtures separate from the legacy mutation cases below. A
    # generated family row may lag the cache until the next catalog sync.
    CONF_DIR="$TEST_DIR/families"
    # /default_models sources the resolver in a child; keep the freshness gate closed
    # so these effort-less cache fixtures exercise resolution alone.
    MODELS_CONFIG_TIER_ONLY=1
    export MODELS_CONFIG_TIER_ONLY
    write_test_registry "$CONF_DIR/models.conf" --replace-provided-sections \
        assignments/launch=codex \
        assignments/launch.claude=claude \
        launch.codex/work=sol:xhigh \
        launch.codex/bare=sol \
        launch.codex/pinned=gpt-6.9-sol:high \
        launch.codex/bad=sol:max \
        launch.codex/undeclared=terra:high \
        launch.claude/claude=haiku:high \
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

    agents_resolve launch.work || fail "Codex model family did not resolve"
    [[ "$AGENT_FAMILY" == codex && "$AGENT_MODEL" == gpt-6.10-sol && "$AGENT_EFFORT" == xhigh ]] \
        || fail "sol did not select the highest numeric visible version from the current cache"
    [[ "$(agents_codex_args)" == '-m gpt-6.10-sol -c model_reasoning_effort="xhigh"' ]] \
        || fail "Codex launch arguments did not use the resolved family slug"
    agents_resolve launch.bare || fail "bare Codex model family did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.10-sol && -z "$AGENT_EFFORT" ]] \
        || fail "bare family did not preserve the CLI's default effort"
    agents_resolve launch.pinned || fail "full slug stopped resolving beside a family row"
    [[ "$AGENT_MODEL" == gpt-6.9-sol && "$AGENT_EFFORT" == high ]] \
        || fail "full slug was upgraded to the newest family model"

    assert_fails "family effort only supported by an older slug" agents_resolve launch.bad
    stderr_out="$(agents_resolve launch.bad 2>&1 >/dev/null || true)"
    [[ "$stderr_out" == *"effort 'max' is not allowed"* ]] \
        || fail "invalid family effort was reported as an unknown model"
    assert_fails "cache family absent from [codex.families]" agents_resolve launch.undeclared

    admin_output="$(bash "$SCRIPT_DIR/default_models.sh" launch)" \
        || fail "/default_models could not display family assignments"
    family_display="$(printf '%s\n' "$admin_output" | awk '$1 == "task=launch.work" { print }')"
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
        stderr_out="$(agents_resolve launch.work 2>&1 >/dev/null)" || resolve_status=$?
        [[ "$resolve_status" -eq 1 && "$stderr_out" == *"$expected_error"* ]] \
            || fail "$cache_state cache did not refuse sol with the named recovery message: $stderr_out"
        if [[ "$expected_error" != "$no_model_message" && "$stderr_out" == *"no Codex model"* ]]; then
            fail "$cache_state cache was mistaken for a missing model"
        fi
        agents_resolve launch.pinned || fail "full slug required a usable cache ($cache_state)"
        [[ "$AGENT_MODEL" == gpt-6.9-sol && "$AGENT_EFFORT" == high ]] \
            || fail "offline full slug resolved incorrectly ($cache_state)"
        agents_resolve launch.claude || fail "Claude alias required a Codex cache ($cache_state)"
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
                assignments/launch=claude \
                "launch.claude/work=$word:high" \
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
            PATH="$CLAUDE_CONFIG_DIR/bin:$PATH" agents_resolve launch.work \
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
        assignments/direct=codex \
        assignments/probe=codex \
        assignments/dormant=claude \
        direct.codex/impl=gpt-6.1-sol:xhigh \
        direct.codex/review=gpt-6.1-sol:high \
        direct.claude/impl=haiku:high \
        direct.claude/review=haiku:max \
        probe.codex/work=sol:high \
        dormant.codex/work=gpt-6.1-sol:high \
        dormant.claude/work=haiku:high \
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
    agents_resolve probe.work || fail "incomplete newest release blocked the usable family model"
    [[ "$AGENT_MODEL" == gpt-6.1-sol ]] \
        || fail "family selected a new release without a catalog row"

    # Equal numeric versions use the same slug regardless of cache order.
    for slug_order in 'gpt-6.1-sol gpt-6.01-sol' 'gpt-6.01-sol gpt-6.1-sol'; do
        read -r first_slug second_slug <<< "$slug_order"
        printf '{"models":[{"slug":"%s","visibility":"list"},{"slug":"%s","visibility":"list"}]}\n' \
            "$first_slug" "$second_slug" > "$CODEX_MODELS_CACHE_FILE"
        agents_resolve probe.work || fail "equal-version family candidates did not resolve"
        [[ "$AGENT_MODEL" == gpt-6.1-sol ]] \
            || fail "numeric version tie depended on cache order: $slug_order"
    done

    models_registry_text > "$TEST_DIR/family-row-before.conf"
    awk '/^\[/ { editing = ($0 == "[direct.codex]") }
         editing { sub(/^review=gpt-6.1-sol:high$/, "review=sol:max") }
         { print }' "$TEST_DIR/family-row-before.conf" > "$TEST_DIR/family-row-expected.conf"
    bash "$SCRIPT_DIR/default_models.sh" direct.review sol:max > "$TEST_DIR/family-admin-output" \
        || fail "/default_models direct.review sol:max rejected a valid family edit"
    assert_registry_matches "$TEST_DIR/family-row-expected.conf" \
        || fail "family row edit stored a slug or changed another registry row"
    agents_resolve direct.review || fail "stored family review row did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.1-sol && "$AGENT_EFFORT" == max ]] \
        || fail "stored family review row lost its effort"

    # The all-function command stores the word while preserving each effort.
    awk '/^\[/ { codex_rows = ($0 ~ /^\[(direct|probe|dormant)\.codex\]$/) }
         /^dormant=claude$/ { $0 = "dormant=codex" }
         codex_rows { sub(/=gpt-6.1-sol:/, "=sol:") }
         { print }' "$TEST_DIR/family-row-expected.conf" > "$TEST_DIR/family-sweep-expected.conf"
    bash "$SCRIPT_DIR/default_models.sh" sol > "$TEST_DIR/family-admin-output" \
        || fail "/default_models sol rejected a valid family sweep"
    assert_registry_matches "$TEST_DIR/family-sweep-expected.conf" \
        || fail "family sweep expanded the word to a slug, lost efforts, or changed unrelated rows"
    agents_resolve direct.impl || fail "swept family implementation row did not resolve"
    [[ "$AGENT_MODEL" == gpt-6.1-sol && "$AGENT_EFFORT" == xhigh ]] \
        || fail "family sweep changed the implementation effort"

    agents_set_assignment dormant claude
    rm "$CODEX_MODELS_CACHE_FILE"
    no_model_message="the models cache could not be read: $CODEX_MODELS_CACHE_FILE"
    admin_output="$(bash "$SCRIPT_DIR/default_models.sh" dormant)" \
        || fail "missing cache blocked status for a function running on Claude"
    dormant_display="$(printf '%s\n' "$admin_output" | awk '/^task=dormant.work family=codex /')"
    [[ "$dormant_display" == *"sol (unresolved: $no_model_message"* && "$dormant_display" == *"active=no"* ]] \
        || fail "status omitted the unresolved dormant family and its recovery reason: $admin_output"
    [[ "$admin_output" == *"task=dormant.work family=claude agent=haiku effort=high active=yes"* \
        && "$admin_output" == *"# current family: claude"* ]] \
        || fail "unresolved Codex status stopped before the active Claude row"
    agents_resolve dormant.work || fail "unresolved dormant family blocked a Claude launch"
    [[ "$AGENT_MODEL" == haiku ]] || fail "Claude launch used the dormant family"
    admin_output="$(bash "$SCRIPT_DIR/default_models.sh" probe)" \
        || fail "missing cache blocked status for an active family row"
    [[ "$admin_output" == *"sol (unresolved: $no_model_message"* ]] \
        || fail "active family status did not show its resolution failure"
    resolve_status=0
    stderr_out="$(agents_resolve probe.work 2>&1 >/dev/null)" || resolve_status=$?
    [[ "$resolve_status" -eq 1 && "$stderr_out" == *"$no_model_message"* ]] \
        || fail "a launch needing the unresolved family did not fail with the recovery reason"
    echo "models_config family repair tests passed"
)

test_family_repairs

agents_resolve alpha.work
[[ "$AGENT_FAMILY" == "codex" ]] || fail "codex family did not resolve"
[[ "$AGENT_MODEL" == "gpt-test" ]] || fail "codex agent did not resolve"
[[ "$AGENT_EFFORT" == "high" ]] || fail "codex effort did not resolve"

agents_resolve alpha.claude_task
[[ "$AGENT_FAMILY" == "claude" ]] || fail "exact-task override did not beat function assignment"
[[ "$AGENT_MODEL" == "opus" && "$AGENT_EFFORT" == "max" ]] || fail "claude pair did not resolve"

assert_fails "missing assignment" agents_resolve absent.work
assert_fails "missing set section" agents_resolve missing_set.work
assert_fails "missing sub-task row" agents_resolve alpha.absent
assert_fails "unknown agent" agents_resolve bad_agent.work
assert_fails "invalid effort" agents_resolve bad_effort.work
assert_fails "empty effort" agents_resolve empty_effort.work

agents_resolve literal.work
[[ "$AGENT_FAMILY" == "codex" ]] || fail "regex-like exact-task key matched literal.work"
[[ -z "$(_models_registry_get assignments literal.work)" ]] || fail "literal lookup matched literalxwork"
[[ "$(_models_registry_get assignments literalxwork)" == "claude" ]] || fail "literal lookup missed literalxwork"

agents_resolve bare.work
[[ "$AGENT_MODEL" == "gpt-test" && -z "$AGENT_EFFORT" ]] || fail "bare agent did not produce empty effort"

agents_resolve bare_catalog.work
[[ "$AGENT_MODEL" == "gpt-bare" && -z "$AGENT_EFFORT" ]] || fail "empty-effort catalog agent did not resolve bare"
assert_fails "effort on empty-effort catalog agent" agents_resolve bare_catalog_effort.work
stderr_out="$(agents_resolve bare_catalog_effort.work 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"effort 'high' is not allowed"* ]] || fail "empty-effort catalog agent with effort did not fail as an effort error"
[[ "$stderr_out" != *"is not allowed for family"* ]] || fail "empty-effort catalog agent with effort failed as an unknown-agent error"

before="$TEST_DIR/before.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
assert_fails "invalid assignment set" agents_set_assignment switchable claude
assert_registry_matches "$before" || fail "rejected assignment changed the registry"

before="$TEST_DIR/assignable-before.conf"
expected="$TEST_DIR/assignable-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
sed 's/^assignable=codex$/assignable=claude/' "$before" > "$expected"
agents_set_assignment assignable claude
assert_registry_matches "$expected" || fail "successful assignment changed rows other than its assignment"
agents_resolve assignable.work
[[ "$AGENT_FAMILY" == "claude" ]] || fail "updated assignment did not resolve to claude"
[[ "$AGENT_MODEL" == "opus" && "$AGENT_EFFORT" == "max" ]] || fail "updated assignment resolved the wrong pair"

before="$TEST_DIR/editable-before.conf"
expected="$TEST_DIR/editable-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
assert_fails "invalid row agent" agents_set_row editable.work nosuch:high
assert_registry_matches "$before" || fail "rejected row agent changed the registry"
assert_fails "invalid row effort" agents_set_row editable.work gpt-test:max
assert_registry_matches "$before" || fail "rejected row effort changed the registry"
awk '/^\[/ { editing = ($0 == "[editable.codex]") }
     editing { sub(/^work=gpt-test:high([[:space:]]*#.*)?$/, "work=gpt-bare") }
     { print }' "$before" > "$expected"
agents_set_row editable.work gpt-bare
assert_registry_matches "$expected" || fail "successful row edit changed rows other than its target"
agents_resolve editable.work
[[ "$AGENT_MODEL" == "gpt-bare" && -z "$AGENT_EFFORT" ]] || fail "updated row resolved the wrong pair"
agents_set_row editable.work gpt-test:high
assert_registry_matches "$before" || fail "row edit reversal changed registry rows"
awk '/^\[/ { editing = ($0 == "[editable.codex]") }
     editing && /^work=gpt-test:high([[:space:]]*#.*)?$/ { print "work=gpt\\bs:low"; next }
     { print }' "$before" > "$expected"
agents_set_row editable.work 'gpt\bs:low'
assert_registry_matches "$expected" || fail "row edit did not preserve a literal backslash in the agent name"

write_fixture "$TEST_DIR/base.conf"
before="$TEST_DIR/infer-before.conf"
expected="$TEST_DIR/infer-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"

# The agent names its own family: a claude agent edits the claude row even
# though the function is assigned to codex, and reports the row as dormant.
awk '/^\[/ { in_sec = ($0 == "[editable.claude]") }
     in_sec && $0 == "work=opus:max" { print "work=opus:high"; next }
     { print }' "$before" > "$expected"
agents_set_row editable.work opus:high
assert_registry_matches "$expected" || fail "cross-family row edit changed more than the claude row"
[[ "$AGENT_ROW_FAMILY" == "claude" ]] || fail "cross-family row edit reported the wrong family"
[[ "$AGENT_ROW_ACTIVE" == "no" ]] || fail "dormant row edit was not reported dormant"
[[ "$AGENT_ROW_ACTIVE_FAMILY" == "codex" ]] || fail "dormant row edit reported the wrong active family"
agents_resolve editable.work
[[ "$AGENT_MODEL" == "gpt-test" && "$AGENT_EFFORT" == "high" ]] || fail "dormant row edit changed what the task resolves to"

# Editing the active family's row reports it live.
write_fixture "$TEST_DIR/base.conf"
agents_set_row editable.work gpt-test:medium
[[ "$AGENT_ROW_FAMILY" == "codex" ]] || fail "same-family row edit reported the wrong family"
[[ "$AGENT_ROW_ACTIVE" == "yes" ]] || fail "active row edit was not reported live"
agents_resolve editable.work
[[ "$AGENT_EFFORT" == "medium" ]] || fail "active row edit did not change resolution"

# An exact-task override decides liveness, not the function's assignment.
write_fixture "$TEST_DIR/base.conf"
agents_set_row alpha.claude_task opus:high
[[ "$AGENT_ROW_FAMILY" == "claude" ]] || fail "override row edit wrote the wrong family"
[[ "$AGENT_ROW_ACTIVE" == "yes" ]] || fail "exact-task override row was not reported live"

write_fixture "$TEST_DIR/base.conf"
before="$TEST_DIR/reject-before.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"

assert_fails "agent in two catalogs" agents_set_row editable.work collide:low
assert_registry_matches "$before" || fail "ambiguous agent changed the registry"
stderr_out="$(agents_set_row editable.work collide:low 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"more than one family"* ]] || fail "ambiguous agent did not fail as an ambiguity error"

stderr_out="$(agents_set_row editable.work nosuch:high 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"[codex.agents]"* && "$stderr_out" == *"[claude.agents]"* ]] \
    || fail "unknown agent error did not list both catalogs"

# A Claude agent cannot move a function that has only a Codex set.
assert_fails "switching a Codex-only row to Claude" agents_set_row bare.work opus:high
assert_registry_matches "$before" || fail "rejected Codex-only row edit changed the registry"
stderr_out="$(agents_set_row bare.work opus:high 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"'bare' runs only on codex: [bare.codex] is its only set."* ]] \
    || fail "one-family row refusal did not name its only set"

function_list="$(agents_list_function editable)"
printf '%s\n' "$function_list" | grep -q '^task=editable.work family=codex agent=gpt-test effort=high active=yes tier=inherit$' \
    || fail "active codex row was not marked active"
printf '%s\n' "$function_list" | grep -q '^task=editable.work family=claude agent=opus effort=max active=no tier=-$' \
    || fail "dormant claude row was not marked inactive"

write_fixture "$TEST_DIR/list.conf"
assignment_list="$(agents_list_assignments)"
override_count="$(printf '%s\n' "$assignment_list" | awk '$1 == "task=override.work" { count++ } END { print count + 0 }')"
[[ "$override_count" -eq 1 ]] || fail "exact-task override was listed $override_count times"
printf '%s\n' "$assignment_list" | grep -q '^task=override.work family=claude ' \
    || fail "exact-task override did not use the override family"

# A bare family switches every [assignments] entry, exact-task overrides too.
write_fixture "$TEST_DIR/switchall.conf"
before="$TEST_DIR/switchall-before.conf"
expected="$TEST_DIR/switchall-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
sed -e 's/^one=codex$/one=claude/' \
    -e 's/^one\.work=codex$/one.work=claude/' \
    -e 's/^two=codex$/two=claude/' \
    "$before" > "$expected"
agents_set_all_assignments claude
assert_registry_matches "$expected" || fail "switch-all changed rows other than the assignments"
agents_resolve one.work
[[ "$AGENT_FAMILY" == "claude" && "$AGENT_MODEL" == "opus" ]] || fail "switch-all did not move the exact-task override"
agents_resolve two.work
[[ "$AGENT_FAMILY" == "claude" ]] || fail "switch-all did not move a commented assignment"
agents_set_all_assignments codex
assert_registry_matches "$before" || fail "switch-all reversal changed registry rows"

before="$TEST_DIR/switchall-reject.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
assert_fails "unknown family" agents_set_all_assignments nosuch
assert_registry_matches "$before" || fail "unknown family changed the registry"
stderr_out="$(agents_set_all_assignments nosuch 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"Configured families"* ]] || fail "unknown family error did not list the families"

# A function with no set in either family still rejects a whole switch;
# codex-only functions in this fixture are pinned and do not cause it.
write_fixture "$TEST_DIR/base.conf"
before="$TEST_DIR/switchall-base.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
assert_fails "switch-all with a missing set" agents_set_all_assignments claude
assert_registry_matches "$before" || fail "rejected switch-all changed the registry"
stderr_out="$(agents_set_all_assignments claude 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"missing [missing_set.claude]"* ]] \
    || fail "switch-all refusal was not caused by the function with no set"

# An agent change selects its family for every assignment.
# Each row in that family uses the agent and keeps its effort.
write_fixture "$TEST_DIR/model.conf"
before="$TEST_DIR/model-before.conf"
expected="$TEST_DIR/model-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"
sed -e 's/^one=claude$/one=codex/' \
    -e 's/^one\.work=claude$/one.work=codex/' \
    -e 's/^two=claude$/two=codex/' \
    -e 's/^work=gpt-test:/work=gpt-new:/' \
    -e 's/^bare=gpt-test$/bare=gpt-new/' \
    "$before" > "$expected"
agents_set_model gpt-new
assert_registry_matches "$expected" || fail "agent sweep changed the wrong lines"
[[ "$AGENT_SWEEP_FAMILY" == "codex" ]] || fail "agent sweep reported the wrong family"
agents_resolve two.work
[[ "$AGENT_FAMILY" == "codex" && "$AGENT_MODEL" == "gpt-new" && "$AGENT_EFFORT" == "medium" ]] \
    || fail "agent sweep did not keep the row's effort"

# The other family's rows follow the same rule.
agents_set_model sonnet
agents_resolve one.work
[[ "$AGENT_FAMILY" == "claude" && "$AGENT_MODEL" == "sonnet" && "$AGENT_EFFORT" == "max" ]] \
    || fail "claude agent sweep did not switch and keep effort"

# A kept effort the agent's catalog lacks rejects the whole sweep.
write_fixture "$TEST_DIR/model.conf"
assert_fails "sweep to an agent missing a kept effort" agents_set_model gpt-low
assert_registry_matches "$before" || fail "rejected agent sweep changed the registry"
assert_fails "sweep with an effort" agents_set_model gpt-new:high
assert_fails "sweep to an unknown agent" agents_set_model nosuch
assert_registry_matches "$before" || fail "rejected agent sweep changed the registry"

# Scoped to one function, only that function and its overrides move.
sed -e 's/^one=claude$/one=codex/' \
    -e 's/^one\.work=claude$/one.work=codex/' \
    "$before" > "$expected"
awk '/^\[/ { in_sec = ($0 == "[one.codex]") }
     in_sec { sub(/=gpt-test/, "=gpt-new") }
     { print }' "$expected" > "$expected.tmp" && mv "$expected.tmp" "$expected"
agents_set_model gpt-new one
assert_registry_matches "$expected" || fail "scoped agent sweep changed lines outside its function"
assert_fails "scoped sweep of an unknown function" agents_set_model gpt-new absent

AGENT_MODEL="gpt-test"
AGENT_EFFORT="high"
[[ "$(agents_codex_args)" == '-m gpt-test -c model_reasoning_effort="high"' ]] || fail "codex args with effort are wrong"
AGENT_EFFORT=""
[[ "$(agents_codex_args)" == "-m gpt-test" ]] || fail "codex args without effort are wrong"

AGENT_MODEL="opus"
AGENT_EFFORT="max"
[[ "$(agents_claude_args)" == "--model opus --effort max" ]] || fail "claude args with effort are wrong"
AGENT_EFFORT=""
[[ "$(agents_claude_args)" == "--model opus" ]] || fail "claude args without effort are wrong"

# Only a codex row gets a speed tier: Claude's fast mode bills extra usage.
write_test_registry "$TEST_DIR/tier.conf" --replace-provided-sections \
    assignments/tiered=codex \
    assignments/tiered.claude_task=claude \
    assignments/untiered=codex \
    assignments/mistyped=codex \
    tiered.codex/work=gpt-test:high \
    tiered.claude/claude_task=opus:max \
    tiered.options/codex_service_tier=fast \
    untiered.codex/work=gpt-test:high \
    mistyped.codex/work=gpt-test:high \
    mistyped.options/codex_service_tier=fsat \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max
write_fixture "$TEST_DIR/tier.conf"

agents_resolve tiered.work
[[ "$AGENT_SERVICE_TIER" == "fast" ]] || fail "codex row did not carry its function's tier"
[[ "$(agents_codex_args)" == '-m gpt-test -c model_reasoning_effort="high" -c service_tier="fast"' ]] \
    || fail "codex args did not carry the tier"
agents_resolve tiered.claude_task
[[ -z "$AGENT_SERVICE_TIER" ]] || fail "claude row carried a codex tier"
agents_resolve untiered.work
[[ -z "$AGENT_SERVICE_TIER" ]] || fail "a function without the key did not inherit the codex config"
[[ "$(agents_codex_args)" == '-m gpt-test -c model_reasoning_effort="high"' ]] \
    || fail "codex args named a tier the registry does not set"
# Codex silently runs an unknown tier at standard speed, so a typo must stop here.
assert_fails "unknown service tier" agents_resolve mistyped.work
stderr_out="$(agents_resolve mistyped.work 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"Allowed values: fast, flex, default"* ]] || fail "unknown tier error did not list the allowed values"

# A claude task takes its launch account from a models.conf row, never from its name.
write_test_registry "$TEST_DIR/account.conf" --replace-provided-sections \
    assignments/own=claude \
    assignments/rowed=claude \
    assignments/plain=claude \
    assignments/wrong=claude \
    assignments/coded=codex \
    own.claude/work=opus:max \
    own.options/claude_account=caller \
    rowed.claude/work=opus:max \
    rowed.claude/other=opus:max \
    rowed.options/claude_account=caller \
    rowed.options/claude_account.other=workers \
    plain.claude/work=opus:max \
    wrong.claude/work=opus:max \
    wrong.options/claude_account=mine \
    coded.codex/work=gpt-test:high \
    coded.options/claude_account=caller \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max
write_fixture "$TEST_DIR/account.conf"

agents_resolve own.work
[[ "$AGENT_CLAUDE_ACCOUNT" == "caller" ]] || fail "a function's claude_account did not reach its row"
agents_resolve rowed.work
[[ "$AGENT_CLAUDE_ACCOUNT" == "caller" ]] || fail "a row without its own key did not take the function's account"
agents_resolve rowed.other
[[ "$AGENT_CLAUDE_ACCOUNT" == "workers" ]] || fail "a row's own claude_account did not beat the function's key"
agents_resolve plain.work
[[ "$AGENT_CLAUDE_ACCOUNT" == "workers" ]] || fail "a claude task with no claude_account did not take the workers pool"
agents_resolve coded.work
[[ -z "$AGENT_CLAUDE_ACCOUNT" ]] || fail "a codex task carried a claude account"
assert_fails "unknown claude account" agents_resolve wrong.work
stderr_out="$(agents_resolve wrong.work 2>&1 >/dev/null || true)"
[[ "$stderr_out" == *"Allowed values: workers, caller"* ]] || fail "unknown account error did not list the allowed values"
write_fixture "$TEST_DIR/tier.conf"

# A codex row with no registry tier shows what ~/.codex/config.toml gives it.
printf 'model = "gpt-test"\nservice_tier = "fast"\n\n[profiles.x]\nservice_tier = "flex"\n' > "$TEST_DIR/codex-fast.toml"
assignment_list="$(CODEX_CONFIG_FILE="$TEST_DIR/codex-fast.toml" agents_list_assignments untiered)"
[[ "$assignment_list" == *"task=untiered.work family=codex agent=gpt-test effort=high tier=inherit(fast)"* ]] \
    || fail "inherited tier did not show the Codex config value"
assignment_list="$(agents_list_assignments tiered)"
[[ "$assignment_list" == *"task=tiered.work family=codex agent=gpt-test effort=high tier=fast"* ]] \
    || fail "resolved listing did not show the registry tier"
[[ "$assignment_list" == *"task=tiered.claude_task family=claude agent=opus effort=max tier=-"* ]] \
    || fail "claude row showed a tier"

# Setting the tier at each level. `resting` runs claude, so its tier is stored
# and dormant; `clauded` has no codex set, so nothing is written for it.
write_test_registry "$TEST_DIR/tierset.conf" --replace-provided-sections \
    assignments/kept=codex \
    assignments/bare=codex \
    assignments/resting=claude \
    assignments/clauded=claude \
    kept.codex/work=gpt-test:high \
    kept.codex/check=gpt-test:high \
    kept.claude/work=opus:max \
    kept.claude/check=opus:max \
    'kept.options/other_flag=1    # another launch flag' \
    'kept.options/codex_service_tier=flex    # tuned' \
    bare.codex/work=gpt-test:high \
    bare.claude/work=opus:max \
    resting.codex/work=gpt-test:high \
    resting.claude/work=opus:max \
    clauded.claude/work=opus:max \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max
write_fixture "$TEST_DIR/tierset.conf"
before="$TEST_DIR/tierset-before.conf"
expected="$TEST_DIR/tierset-expected.conf"
models_registry_text | sed 's/[[:space:]]*#.*$//' > "$before"

# A function without an options section gets one after its last row.
awk '{ print }
     $0 == "[bare.claude]" { in_sec = 1 }
     in_sec && $0 == "work=opus:max" { print ""; print "[bare.options]"; print "codex_service_tier=fast"; in_sec = 0 }' \
    "$before" > "$expected"
agents_set_service_tier fast bare
assert_registry_matches "$expected" || fail "function tier did not add its options row"
agents_resolve bare.work
[[ "$AGENT_SERVICE_TIER" == "fast" ]] || fail "function tier did not resolve"
agents_set_service_tier inherit bare
assert_registry_matches "$before" || fail "inherit did not clear the local tier row"

# An existing key is replaced in place; inherit keeps the section's other flags.
sed 's/^codex_service_tier=flex$/codex_service_tier=fast/' "$before" > "$expected"
agents_set_service_tier fast kept
assert_registry_matches "$expected" || fail "function tier changed rows other than its key"
sed '/^codex_service_tier=flex/d' "$before" > "$expected"
agents_set_service_tier inherit kept
assert_registry_matches "$expected" || fail "inherit removed more than the tier key"
[[ "$(_models_registry_get kept.options other_flag)" == "1" ]] || fail "inherit dropped another launch flag"

# A row key beats its function's key; inherit on the row falls back to it.
write_fixture "$TEST_DIR/tierset.conf"
awk '{ print } /^codex_service_tier=flex/ { print "codex_service_tier.check=default" }' "$before" > "$expected"
agents_set_service_tier default kept.check
assert_registry_matches "$expected" || fail "row tier was not written after the section's last key"
agents_resolve kept.check
[[ "$AGENT_SERVICE_TIER" == "default" ]] || fail "row tier did not beat the function's tier"
[[ "$(agents_turn_service_tier kept.check)" == "default" ]] || fail "turn tier missed the row override"
[[ "$(agents_turn_service_tier kept)" == "flex" ]] || fail "unknown task did not use the function tier"
printf 'service_tier = "fast"\n' > "$TEST_DIR/turn-codex-fast.toml"
[[ "$(CODEX_CONFIG_FILE="$TEST_DIR/turn-codex-fast.toml" agents_turn_service_tier bare.work)" == "default" ]] \
    || fail "empty turn tier inherited the Codex config"
agents_resolve kept.work
[[ "$AGENT_SERVICE_TIER" == "flex" ]] || fail "row tier leaked onto a sibling row"
function_list="$(agents_list_function kept)"
printf '%s\n' "$function_list" | grep -q '^task=kept.check family=codex agent=gpt-test effort=high active=yes tier=default$' \
    || fail "row tier was not shown on its row"
agents_set_service_tier inherit kept.check
assert_registry_matches "$before" || fail "row inherit did not restore the file"

# A function-level write clears the row keys beneath it.
agents_set_service_tier default kept.check
agents_set_service_tier fast kept
agents_resolve kept.check
[[ "$AGENT_SERVICE_TIER" == "fast" ]] || fail "function tier left a row key in charge"
if grep -q '^codex_service_tier.check=' <(models_registry_text); then fail "function tier did not clear the row key"; fi

# Every function at once: each function with a codex set, row keys cleared.
write_fixture "$TEST_DIR/tierset.conf"
agents_set_service_tier default kept.check
agents_set_service_tier fast
[[ "$AGENT_TIER_FUNCTIONS" == "kept bare resting" ]] || fail "every-function tier covered '$AGENT_TIER_FUNCTIONS'"
for fn in kept bare resting; do
    [[ "$(_models_registry_get "$fn.options" codex_service_tier)" == "fast" ]] || fail "every-function tier missed $fn"
done
if _models_config_has_section clauded.options; then fail "every-function tier wrote a function with no codex set"; fi
if grep -q '^codex_service_tier.check=' <(models_registry_text); then fail "every-function tier did not clear a row key"; fi

# A claude function keeps its tier dormant: stored, shown, never passed on.
agents_resolve resting.work
[[ "$AGENT_FAMILY" == "claude" && -z "$AGENT_SERVICE_TIER" ]] || fail "a claude function carried its dormant tier"
function_list="$(agents_list_function resting)"
printf '%s\n' "$function_list" | grep -q '^task=resting.work family=codex agent=gpt-test effort=high active=no tier=fast$' \
    || fail "dormant tier was not shown on the codex row"
sed '/^codex_service_tier=flex/d' "$before" > "$expected"
agents_set_service_tier inherit
assert_registry_matches "$expected" || fail "every-function inherit did not clear every key and emptied section"

# Rejections leave the file alone.
write_fixture "$TEST_DIR/tierset.conf"
assert_fails "unknown tier word" agents_set_service_tier fsat kept
assert_fails "tier for an unknown function" agents_set_service_tier fast absent
assert_fails "tier for a function with no codex set" agents_set_service_tier fast clauded
assert_fails "tier for an unknown row" agents_set_service_tier fast kept.absent
assert_fails "tier for a three-segment task" agents_set_service_tier fast kept.work.x
assert_fails "tier for an empty sub-task" agents_set_service_tier fast kept.
assert_registry_matches "$before" || fail "a rejected tier changed the registry"

# default_models.sh routes a tier word at each level and says whether it runs.
admin_first_line() {
    local output
    output="$(CODEX_CONFIG_FILE="$CODEX_CONFIG_FILE" \
        CODEX_MODELS_CACHE_FILE="$CODEX_MODELS_CACHE_FILE" \
        CODEX_CATALOG_SYNC_STATE_FILE="$CODEX_CATALOG_SYNC_STATE_FILE" \
        bash "$SCRIPT_DIR/default_models.sh" "$@")"
    printf '%s' "${output%%$'\n'*}"
}
[[ "$(admin_first_line bare fast)" == "# set [bare.options] codex_service_tier=fast — live" ]] \
    || fail "function tier message is wrong"
[[ "$(admin_first_line resting.work flex)" == "# set [resting.options] codex_service_tier.work=flex — dormant: resting.work runs on claude. Make it live with: default_models.sh resting codex" ]] \
    || fail "dormant row tier message is wrong"
[[ "$(admin_first_line kept.check inherit)" == "# cleared kept.check's own tier — it follows [kept.options] codex_service_tier: flex" ]] \
    || fail "row inherit message is wrong"
[[ "$(admin_first_line fast)" == "# set codex_service_tier=fast for every function — dormant for resting: they run on claude" ]] \
    || fail "every-function tier message is wrong"
[[ "$(admin_first_line inherit)" == "# cleared every function's codex tier — codex rows follow ~/.codex/config.toml, which sets no service_tier" ]] \
    || fail "every-function inherit message is wrong"
assert_registry_matches "$expected" || fail "default_models.sh inherit did not clear every key"

# `pace` takes the pacer's fresh decision, and default when it is stale or absent.
write_test_registry "$TEST_DIR/pace.conf" --replace-provided-sections \
    assignments/paced=codex \
    paced.codex/work=gpt-test:high \
    paced.options/codex_service_tier=pace \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,max
write_fixture "$TEST_DIR/pace.conf"
CODEX_PACER_TIER_FILE="$TEST_DIR/pacer-tier"
printf 'fast\n' > "$CODEX_PACER_TIER_FILE"
agents_resolve paced.work
[[ "$AGENT_SERVICE_TIER" == "fast" ]] || fail "pace did not take the pacer's fast"
[[ "$(agents_list_assignments paced)" == *"task=paced.work family=codex agent=gpt-test effort=high tier=pace(fast)"* ]] \
    || fail "pace did not show its current decision"
touch -t 202001010000 "$CODEX_PACER_TIER_FILE"
agents_resolve paced.work
[[ "$AGENT_SERVICE_TIER" == "default" ]] || fail "a stale pacer decision was trusted"
rm -f "$CODEX_PACER_TIER_FILE"
agents_resolve paced.work
[[ "$AGENT_SERVICE_TIER" == "default" ]] || fail "a missing pacer decision did not fall back to default"
agents_set_service_tier default paced
agents_set_service_tier pace paced
[[ "$(_models_registry_get paced.options codex_service_tier)" == "pace" ]] || fail "pace could not be set"

# Production has only a Claude set. Every-function switches keep it, while a
# direct switch of production must refuse before changing a byte.
write_test_registry "$TEST_DIR/production.conf" --replace-provided-sections \
    assignments/ordinary=claude \
    assignments/production=claude \
    assignments/codex_only=codex \
    ordinary.codex/work=gpt-old:high \
    ordinary.claude/work=opus:high \
    production.claude/director=opus:xhigh \
    codex_only.codex/work=gpt-old:high \
    codex.agents/gpt-old=low,medium,high \
    codex.agents/gpt-test=low,medium,high \
    claude.agents/opus=low,medium,high,xhigh \
    claude.agents/sonnet=low,medium,high,xhigh

admin() {
    CODEX_CONFIG_FILE="$CODEX_CONFIG_FILE" \
        CODEX_MODELS_CACHE_FILE="$CODEX_MODELS_CACHE_FILE" \
        CODEX_CATALOG_SYNC_STATE_FILE="$CODEX_CATALOG_SYNC_STATE_FILE" \
        bash "$SCRIPT_DIR/default_models.sh" "$@"
}

test_installed_default_models_output() (
    local baseline="$TEST_DIR/origin-main" current="$TEST_DIR/installed-current" baseline_revision
    local baseline_ref="${MODELS_TEST_BASELINE:-refs/remotes/origin/main}"
    local failure_bin="$TEST_DIR/failed-mktemp" scenario command_path config_file
    local expected_status command_args baseline_status current_status
    local process_probe="$TEST_DIR/registry-process-probe" checkout command unit_key
    local -a args=() baseline_paths=(scripts)
    CONF_DIR="$TEST_DIR/installed-format"
    unset MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_EDIT_BASE
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR
    mkdir -p "$baseline" "$current" "$CONF_DIR" "$failure_bin"
    git -C "$CONF_DIR" init -q --template=
    baseline_revision="$(git -C "$SCRIPT_DIR/../.." rev-parse --verify "$baseline_ref")" \
        || fail "could not resolve $baseline_ref for the installed-format comparison"
    while IFS= read -r config_file; do
        case "$config_file" in models.conf|cli.conf) continue ;; esac
        baseline_paths+=("config/$config_file")
    done < <(git -C "$SCRIPT_DIR/../.." ls-tree --name-only "$baseline_revision:config")
    git -C "$SCRIPT_DIR/../.." archive "$baseline_revision" "${baseline_paths[@]}" | tar -x -C "$baseline" \
        || fail "could not extract the baseline scripts and support files from $baseline_ref"
    cp "$TEST_DIR/production.conf" "$baseline/models.conf"
    write_test_registry "$baseline/models.conf" --update \
        --replace-section direct.codex --replace-section direct.claude \
        assignments/direct=codex assignments/cli=codex \
        direct.codex/test=gpt-old:high direct.claude/test=opus:high
    cat > "$baseline/cli.conf" <<'EOF'
# agent: codex
merge_branch.codex.model=gpt-old:high

# agent: claude
merge_branch.claude.model=opus:high
EOF
    cat > "$failure_bin/mktemp" <<'EOF'
#!/usr/bin/env bash
echo 'mktemp: fixture refused temporary file creation' >&2
exit 1
EOF
    chmod +x "$failure_bin/mktemp"
    cp "$baseline/models.conf" "$baseline/cli.conf" "$current/"

    mkdir -p "$process_probe"
    cat > "$process_probe/sitecustomize.py" <<'PYTHON'
import os
import sys

if os.path.basename(sys.argv[0]) == "models_registry.py":
    with open(os.environ["TEST_REGISTRY_PROCESSES"], "a", encoding="utf-8") as trace:
        print(sys.argv[1], file=trace)
PYTHON
    cp "$baseline/models.conf" "$baseline/cli.conf" "$CONF_DIR/"
    write_test_registry "$CONF_DIR/models.conf" --update role_service_tiers/worker=flex production.claude/director=opus:medium
    for command in default_models.sh agents_resolve_print agents_resolve profile-fresh profile-loaded profile-legacy-fallback; do
        for checkout in "$baseline" "$current"; do
            local agents_dir="$checkout/scripts/agents"
            unit_key=unit
            if [[ "$checkout" == "$current" ]]; then
                agents_dir="$SCRIPT_DIR"
                unit_key=unit.model
            fi
            : > "$checkout/processes"
            (
                export PYTHONPATH="$process_probe${PYTHONPATH:+:$PYTHONPATH}"
                export TEST_REGISTRY_PROCESSES="$checkout/processes" MODELS_CONFIG_TIER_ONLY=1
                case "$command" in
                    default_models.sh) bash "$agents_dir/default_models.sh" ;;
                    agents_resolve_print)
                        bash -c 'source "$1/models_config.sh"; agents_resolve_print direct.test' bash "$agents_dir"
                        ;;
                    agents_resolve)
                        bash -c 'source "$1/models_config.sh" && agents_resolve direct.test &&
                            printf "%s:%s:%s tier=%s\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT" "$AGENT_SERVICE_TIER"' \
                            bash "$agents_dir"
                        ;;
                    profile-fresh|profile-loaded|profile-legacy-fallback)
                        bash -c '
                            source "$1/models_config.sh" || exit 1
                            case "$2" in
                                profile-fresh) agents_resolve_profile "$3" || exit 1 ;;
                                profile-loaded) _models_registry_scope --launch agents_resolve_profile "$3" || exit 1 ;;
                                profile-legacy-fallback) agents_resolve_profile unit.example unit 1 || exit 1 ;;
                            esac
                            printf "%s:%s:%s\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT"
                        ' bash "$agents_dir" "$command" "$unit_key"
                        ;;
                esac
            ) > "$checkout/stdout" 2> "$checkout/stderr" || fail "$command failed on $checkout"
            grep -Fxq shell "$checkout/processes" || fail "$command did not record its registry process"
        done
        for config_file in stdout stderr processes; do
            cmp "$baseline/$config_file" "$current/$config_file" \
                || fail "$command changed installed $config_file"
        done
        if [[ "$command" == profile-* && "$(< "$current/stdout")" != claude:opus:medium ]]; then
            fail "$command did not resolve unit.model to claude:opus:medium"
        fi
    done

    cp "$CONF_DIR/models.conf" "$CONF_DIR/role-first.conf"
    write_test_registry "$CONF_DIR/role-first.conf" --update roles/worker.test.model=claude:opus:medium
    : > "$current/processes"
    (
        export PYTHONPATH="$process_probe${PYTHONPATH:+:$PYTHONPATH}"
        export TEST_REGISTRY_PROCESSES="$current/processes" MODELS_CONFIG_TIER_ONLY=1
        export MODELS_CONFIG_FILE="$CONF_DIR/role-first.conf"
        bash -c 'source "$1/models_config.sh" && agents_resolve direct.test &&
            printf "%s:%s:%s\n" "$AGENT_FAMILY" "$AGENT_MODEL" "$AGENT_EFFORT"' bash "$SCRIPT_DIR"
    ) > "$current/stdout" || fail "fresh role-first resolve failed"
    [[ "$(< "$current/stdout")" == claude:opus:medium ]] || fail "fresh resolve missed the role-first profile"
    printf '%s\n' shell | cmp - "$current/processes" || fail "fresh role-first resolve must start one shell helper"

    # The worker-tier fixture writes [role_service_tiers] worker.test by design.
    # Main writes [direct.options] codex_service_tier.test for that fixture.
    while IFS='|' read -r expected_status command_args scenario; do
        read -r -a args <<< "$command_args"
        command_path="$PATH"
        case "$scenario" in
            mktemp-failure) command_path="$failure_bin:$PATH" ;;
            unrelated-tier)
                for config_file in "$baseline/models.conf" "$current/models.conf"; do
                    write_test_registry "$config_file" --update --replace-section role_service_tiers \
                        role_service_tiers/designer=flex
                done
                ;;
            invalid-cli-family)
                for config_file in "$baseline/cli.conf" "$current/cli.conf"; do
                    printf '\nfamily=codex\nmerge_branch.family=invalid\n' >> "$config_file"
                done
                ;;
        esac
        cp "$baseline/models.conf" "$baseline/cli.conf" "$CONF_DIR/"
        baseline_status=0
        PATH="$command_path" MODELS_CONFIG_TIER_ONLY=1 XDG_STATE_HOME="$baseline/state" \
            bash "$baseline/scripts/agents/default_models.sh" \
            ${args[@]+"${args[@]}"} > "$baseline/stdout" 2> "$baseline/stderr" || baseline_status=$?
        cp "$CONF_DIR/models.conf" "$CONF_DIR/cli.conf" "$baseline/"

        cp "$current/models.conf" "$current/cli.conf" "$CONF_DIR/"
        current_status=0
        PATH="$command_path" MODELS_CONFIG_TIER_ONLY=1 XDG_STATE_HOME="$current/state" admin ${args[@]+"${args[@]}"} \
            > "$current/stdout" 2> "$current/stderr" || current_status=$?
        cp "$CONF_DIR/models.conf" "$CONF_DIR/cli.conf" "$current/"

        [[ "$baseline_status" == "$expected_status" && "$current_status" == "$expected_status" ]] \
            || fail "default_models.sh $command_args exit status: base=$baseline_status current=$current_status expected=$expected_status"
        for config_file in stdout stderr models.conf cli.conf; do
            cmp "$baseline/$config_file" "$current/$config_file" \
                || fail "default_models.sh $command_args changed installed $config_file"
        done
        case "$scenario" in
            mktemp-failure)
                [[ ! -s "$current/stdout" && "$(< "$current/stderr")" == 'mktemp: fixture refused temporary file creation' ]] \
                    || fail "the tier edit continued after mktemp failed"
                ;;
            unrelated-tier)
                grep -Fxq '[direct.options] codex_service_tier.test=fast' < <(registry_records < "$current/models.conf") \
                    || fail "an unrelated designer tier redirected the installed worker tier edit"
                if grep -q '^\[role_service_tiers\] worker\.test=' < <(registry_records < "$current/models.conf"); then
                    fail "the installed worker tier edit also wrote a role tier"
                fi
                ;;
            invalid-cli-family)
                grep -Fq 'ERROR: cli.merge_branch: no valid CLI family' "$current/stderr" \
                    || fail "CLI status omitted the invalid family error"
                grep -Eq '^task=cli\.merge_branch family=claude .* active=no tier=-' "$current/stdout" \
                    || fail "CLI status omitted the dormant Claude row"
                grep -Fxq '# current family: codex' "$current/stdout" || fail "CLI status omitted the default family"
                grep -q '^Usage: default_models.sh ' "$current/stdout" || fail "CLI status omitted usage"
                ;;
        esac
    done <<'EOF'
0|
0|skills
0|production
1|production codex
0|codex
0|gpt-test
0|ordinary claude
0|ordinary gpt-test
0|ordinary.work opus:xhigh
0|ordinary.work fast
0|ordinary.work inherit
0|ordinary flex
0|ordinary inherit
0|fast
0|inherit
0|direct gpt-test
0|direct.test gpt-test:medium
0|cli.merge_branch sonnet:medium
1|ordinary.work fast|mktemp-failure
0|direct.test fast|unrelated-tier
0|cli|invalid-cli-family
EOF
    grep -Fxq '[direct.codex] test=gpt-test:medium' < <(registry_records < "$current/models.conf") \
        || fail "installed worker edit missed its legacy pair"
    grep -Fxq 'merge_branch.claude.model=sonnet:medium' "$current/cli.conf" \
        || fail "installed CLI edit missed cli.conf"
    printf 'models_config installed output matches %s (%s)\n' "$baseline_ref" "$baseline_revision"
)

assert_production_refusal() {
    local output
    models_registry_text > "$TEST_DIR/production-before.conf"
    if output="$(admin "$@" 2>&1)"; then
        fail "production switch unexpectedly succeeded: $*"
    fi
    [[ "${output%%$'\n'*}" == "ERROR: 'production' runs only on claude: [production.claude] is its only set." ]] \
        || fail "production switch gave the wrong error: $output"
    assert_registry_matches "$TEST_DIR/production-before.conf" \
        || fail "rejected production switch changed the registry: $*"
}

write_fixture "$TEST_DIR/production.conf"
admin_output="$(admin codex)"
[[ "$admin_output" == *$'# switched every function to codex\n# kept production on claude: its only set'* ]] \
    || fail "family switch did not report kept production after switched line"
[[ "$admin_output" == *"# kept codex_only on codex: its only set"* ]] \
    || fail "family switch did not report kept Codex-only function"
[[ "$(_models_registry_get assignments ordinary)" == "codex" ]] || fail "family switch missed ordinary"
[[ "$(_models_registry_get assignments production)" == "claude" ]] || fail "family switch moved production"
[[ "$(_models_registry_get assignments codex_only)" == "codex" ]] || fail "family switch moved Codex-only function"
agents_resolve production.director
[[ "$AGENT_FAMILY" == "claude" && "$AGENT_MODEL" == "opus" && "$AGENT_EFFORT" == "xhigh" ]] \
    || fail "family switch changed production director"

write_fixture "$TEST_DIR/production.conf"
admin_output="$(admin gpt-test)"
[[ "$admin_output" == *$'# switched every function to gpt-test (codex), efforts kept\n# kept production on claude: its only set'* ]] \
    || fail "agent sweep did not report kept production after switched line"
[[ "$admin_output" == *"# kept codex_only on codex: its only set"* ]] \
    || fail "agent sweep did not report kept Codex-only function"
agents_resolve ordinary.work
[[ "$AGENT_FAMILY" == "codex" && "$AGENT_MODEL" == "gpt-test" && "$AGENT_EFFORT" == "high" ]] \
    || fail "agent sweep did not switch ordinary"
agents_resolve production.director
[[ "$AGENT_FAMILY" == "claude" && "$AGENT_MODEL" == "opus" && "$AGENT_EFFORT" == "xhigh" ]] \
    || fail "agent sweep changed production director"
agents_resolve codex_only.work
[[ "$AGENT_FAMILY" == "codex" && "$AGENT_MODEL" == "gpt-old" && "$AGENT_EFFORT" == "high" ]] \
    || fail "agent sweep changed Codex-only row"

write_fixture "$TEST_DIR/production.conf"
assert_production_refusal production codex
assert_production_refusal production gpt-test
assert_production_refusal production.director gpt-test:xhigh

admin_output="$(admin production.director sonnet:xhigh)"
[[ "$admin_output" == *"# updated [production.claude] production.director — live"* ]] \
    || fail "director row edit did not report a live Claude row"
agents_resolve production.director
[[ "$AGENT_FAMILY" == "claude" && "$AGENT_MODEL" == "sonnet" && "$AGENT_EFFORT" == "xhigh" ]] \
    || fail "director row edit did not resolve sonnet:xhigh"

test_registry_edit_refreshes_readers
test_changed_registry_file_refreshes_readers
test_resolve_reads_registry_once
test_installed_default_models_output
test_inherited_editor_writes_without_catalog_sync
test_spaced_keys_and_shell_quoting
test_editor_uses_matching_text_and_values_after_a_concurrent_edit

test_canonical_profiles() (
    CONF_DIR="$TEST_DIR/canonical"
    mkdir -p "$CONF_DIR"
    write_test_registry "$CONF_DIR/models.conf" --replace-section assignments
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
family=claude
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
    [[ "$output" == *'task=production.director family=claude agent=opus effort=high'* ]] \
        || fail "canonical unit default did not appear in function status"

    write_test_registry "$CONF_DIR/models.conf" --update --replace-section production.claude
    cp "$CONF_DIR/models.conf" "$CONF_DIR/before-production-refusal.conf"
    while read -r task model; do
        if output="$(admin "$task" "$model" 2>&1)"; then
            fail "a migrated production edit selected Codex: $task"
        fi
        [[ "$output" == 'ERROR: units and showrunners start only on Claude until the pilot ends' ]] \
            || fail "the migrated production edit gave the wrong error: $output"
    done <<'EOF'
production gpt-test
production.director gpt-test:medium
EOF
    cmp "$CONF_DIR/before-production-refusal.conf" "$CONF_DIR/models.conf" \
        || fail "the migrated production edit changed the registry"
)
test_canonical_profiles

test_default_models_role_writes() (
    local fixture_dir="$1" profiles_before output task expected stale_tier_base
    mkdir -p "$fixture_dir"
    unset MODELS_LAUNCH_CONFIGURATION MODELS_REGISTRY_EDIT_BASE
    write_test_registry "$fixture_dir/models.conf" --replace-provided-sections \
        assignments/production=claude assignments/direct=codex assignments/design_roles=codex \
        assignments/ordinary=codex \
        production.claude/director=opus:high production.claude/showrunner=opus:high \
        production.codex/director=gpt-old:medium \
        direct.claude/impl=opus:medium direct.claude/test=opus:high \
        direct.claude/fix=opus:max direct.claude/review=sonnet:high \
        direct.codex/impl=gpt-old:high direct.codex/test=gpt-old:medium \
        direct.codex/fix=gpt-old:high direct.codex/review=gpt-old:low \
        design_roles.claude/designer=sonnet:medium design_roles.claude/reviewer=opus:max \
        design_roles.codex/designer=gpt-old:low design_roles.codex/reviewer=gpt-old:high \
        ordinary.claude/work=opus:medium ordinary.codex/work=gpt-old:high \
        codex.agents/gpt-old=low,medium,high codex.agents/gpt-test=low,medium,high \
        claude.agents/opus=low,medium,high,max claude.agents/sonnet=low,medium,high,max \
        roles/unit.model=claude:opus:high roles/worker.implement.model=codex:gpt-test:medium \
        roles/worker.test.model=codex:gpt-test:high roles/worker.fix.model=codex:gpt-test:low \
        roles/worker.review.model=codex:gpt-test:high roles/designer.model=codex:gpt-test:high \
        roles/reviewer.model=codex:gpt-test:medium roles/worker.service_tier=flex roles/worker.review.service_tier=default \
        roles/unit.i1716-00e4a339-9-named.model=claude:sonnet:high

    check_write() {
        local receipt="$1" task="$2" expected="$3" tier="$4" output
        shift 4
        output="$(admin "$@")" || fail "write failed: $*"
        [[ "$output" == *"$receipt"* ]] || fail "wrong receipt for $*: $output"
        agents_resolve "$task"
        [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == "$expected" && "$AGENT_SERVICE_TIER" == "$tier" ]] \
            || fail "$* resolved $task to $AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT tier=$AGENT_SERVICE_TIER"
        [[ "$output" == *"task=$task family=$AGENT_FAMILY agent=$AGENT_MODEL effort=$AGENT_EFFORT"* ]] \
            || fail "status disagrees with $task after $*: $output"
    }

    cp "$fixture_dir/models.conf" "$fixture_dir/before-quota.conf"
    profiles_before="$(_models_config_section_values roles)"
    agents_set_all_assignments claude
    [[ "$(_models_registry_get assignments direct)" == claude ]] || fail "quota fallback missed the legacy assignment"
    [[ "$(_models_config_section_values roles)" == "$profiles_before" ]] || fail "quota fallback changed a role profile"
    agents_set_assignment direct codex
    [[ "$(_models_registry_get assignments direct)" == codex ]] || fail "quota restore missed the legacy assignment"
    [[ "$(_models_config_section_values roles)" == "$profiles_before" ]] || fail "quota restore changed a role profile"
    cp "$fixture_dir/before-quota.conf" "$fixture_dir/models.conf"

    check_write '# current family: codex' direct.impl codex:gpt-test:medium flex direct codex
    check_write 'task=production.director family=codex agent=gpt-old effort=medium active=yes' \
        production.director codex:gpt-old:medium '' production codex
    [[ "$(_models_registry_get roles unit.model)" == codex:gpt-old:medium \
        && "$(_models_registry_get assignments production)" == claude ]] \
        || fail "the scoped family switch must update the unit role and keep the production assignment"
    check_write '# current family: claude' production.director claude:opus:high '' production claude
    check_write $'# switched every function to codex\n# kept legacy production assignments on claude: its only set' \
        production.director codex:gpt-old:medium '' codex
    check_write '# switched every function to claude' production.director claude:opus:high '' claude
    while IFS=' ' read -r task expected; do
        agents_resolve "$task"
        [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == "$expected" ]] \
            || fail "the family sweep resolved $task to $AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT"
    done <<'EOF'
direct.impl claude:opus:medium
direct.test claude:opus:high
direct.fix claude:opus:max
direct.review claude:sonnet:high
design_roles.designer claude:sonnet:medium
design_roles.reviewer claude:opus:max
ordinary.work claude:opus:medium
EOF
    check_write $'# switched every function to gpt-test (codex), efforts kept\n# kept legacy production assignments on claude: its only set' \
        design_roles.reviewer codex:gpt-test:high '' gpt-test
    agents_resolve ordinary.work
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == codex:gpt-test:high ]] \
        || fail "the agent sweep missed the function without role defaults"
    check_write '# current family: claude' direct.test claude:opus:high '' direct claude
    [[ "$(_models_registry_get assignments direct)" == codex ]] || fail "the family switch changed a shadowed assignment"
    check_write '# switched direct to gpt-test (codex), efforts kept' direct.fix codex:gpt-test:high flex direct gpt-test
    check_write '# updated roles.worker.review.model' direct.review codex:gpt-test:medium default direct.review gpt-test:medium
    check_write '# updated roles.unit.model' production.director claude:sonnet:max '' production.director sonnet:max
    [[ "$(_models_registry_get production.claude director)" == opus:high ]] || fail "pair edit changed the shadowed family row"
    check_write '# set [roles] worker.review.service_tier=fast' direct.review codex:gpt-test:medium fast direct.review fast
    grep -Fxq '[roles] worker.review.service_tier=fast' < <(registry_records < "$fixture_dir/models.conf") \
        || fail "the tier edit did not save the role-first row"
    grep -Fxq '[roles] unit.model=claude:sonnet:max' < <(registry_records < "$fixture_dir/models.conf") \
        || fail "the model edit did not save the role-first row"
    check_write '# cleared [roles] worker.review.service_tier' direct.review codex:gpt-test:medium flex direct.review inherit
    check_write '# set codex_service_tier=default for direct' direct.review codex:gpt-test:medium default direct default
    check_write '# cleared Codex tiers for direct' direct.review codex:gpt-test:medium '' direct inherit
    agents_resolve_profile unit.i1716-00e4a339-9-named.model unit.model 1
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == claude:sonnet:high ]] || fail "a sweep changed the named unit"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section production.codex
    cp "$fixture_dir/models.conf" "$fixture_dir/before-kept-role.conf"
    check_write '# kept [roles] unit.model on claude: no codex pair for production.director' \
        production.director claude:sonnet:max '' production codex
    cmp "$fixture_dir/before-kept-role.conf" "$fixture_dir/models.conf" \
        || fail "the scoped switch changed the registry when it kept the unit"
    if output="$(admin direct.impl i1716-missing-model:high 2>&1)"; then
        fail "a role pair with an unknown model succeeded"
    fi
    [[ "$output" == 'ERROR: unknown or ambiguous model i1716-missing-model.' ]] \
        || fail "the unknown model must give one error: $output"
    if output="$(admin direct.impl sonnet:xhigh 2>&1)"; then
        fail "a cross-family pair with an unsupported effort succeeded"
    fi
    [[ "$output" == *"effort 'xhigh' is not allowed for agent 'sonnet'"* \
        && "$output" == *'[roles] worker.implement.model'*'default_models.sh direct.impl AGENT[:EFFORT]'* ]] \
        || fail "the rejected pair omitted the catalog error or deciding row: $output"
    cmp "$fixture_dir/before-kept-role.conf" "$fixture_dir/models.conf" || fail "the rejected pair changed the registry"
    check_write '# current family: claude' ordinary.work claude:opus:medium '' ordinary claude
    check_write '# kept [roles] unit.model on claude: no codex pair for production.director' \
        production.director claude:sonnet:max '' codex
    [[ "$(_models_registry_get roles unit.model)" == claude:sonnet:max ]] || fail "the family sweep changed the kept unit role"
    agents_resolve ordinary.work
    [[ "$AGENT_FAMILY" == codex ]] || fail "the kept unit role stopped the family sweep"
    check_write '# updated roles.unit.model' production.director codex:gpt-test:medium '' production.director gpt-test:medium
    output="$(admin production)"
    [[ "$output" == *'active family, even for a pinned function.'*'function refuses a pair from another family.'* ]] \
        || fail "pinned pair help did not cover both formats"

    write_test_registry "$fixture_dir/models.conf" --update \
        roles/unit.model=claude:sonnet:max roles/showrunner.model=claude:opus:high production.codex/director=gpt-old:medium
    cp "$fixture_dir/models.conf" "$fixture_dir/before-production-switch.conf"
    check_write '# kept [roles] showrunner.model on claude: no codex pair for production.showrunner' \
        production.director codex:gpt-old:medium '' production codex
    [[ "$(_models_registry_get roles showrunner.model)" == claude:opus:high ]] \
        || fail "the scoped switch changed the kept showrunner"
    cp "$fixture_dir/before-production-switch.conf" "$fixture_dir/models.conf"
    check_write '# kept [roles] showrunner.model on claude: no codex pair for production.showrunner' \
        production.director codex:gpt-old:medium '' codex
    [[ "$(_models_registry_get roles showrunner.model)" == claude:opus:high ]] \
        || fail "the full sweep changed the kept showrunner"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section direct.claude \
        assignments/direct.impl=codex roles/worker.implement.model=claude:sonnet:medium \
        direct.claude/test=opus:high direct.claude/fix=opus:max direct.claude/review=sonnet:high \
        direct.claude/extra=opus:high direct.codex/extra=gpt-old:medium
    check_write '# switched every function to claude' direct.impl claude:sonnet:medium '' claude
    [[ "$(_models_registry_get assignments direct.impl)" == codex ]] || fail "sweep changed the shadowed override"
    write_test_registry "$fixture_dir/models.conf" --update assignments/direct.impl=claude
    check_write '# switched direct to gpt-test (codex), efforts kept' direct.extra codex:gpt-test:medium '' direct gpt-test
    [[ "$(_models_registry_get direct.codex impl)" == gpt-old:high ]] || fail "scoped edit changed the shadowed pair"
    [[ "$(_models_registry_get assignments direct.impl)" == claude ]] || fail "scoped edit changed the shadowed override"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles \
        roles/worker.test.model=codex:gpt-old:medium roles/worker.service_tier=flex
    check_write '# set [roles] worker.test.service_tier=fast' direct.test codex:gpt-old:medium fast direct.test fast
    check_write '# cleared [roles] worker.test.service_tier' direct.test codex:gpt-old:medium flex direct.test inherit
    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles roles/worker.service_tier=flex
    check_write '# set [roles] worker.test.service_tier=fast' direct.test codex:gpt-old:medium fast direct.test fast
    [[ "$(_models_registry_get roles worker.test.service_tier)" == fast \
        && -z "$(_models_registry_get direct.options codex_service_tier.test)" ]] \
        || fail "the tier edit without a role profile chose the wrong row"
    output="$(PS4='+ ' bash -x "$SCRIPT_DIR/default_models.sh" direct.test inherit \
        2> "$fixture_dir/tier-edits.trace")" || fail "the tier clear without a role profile failed"
    [[ "$output" == *'# cleared [roles] worker.test.service_tier'* ]] || fail "wrong tier clear receipt: $output"
    [[ "$(awk '/^[+]+ _agents_role_tier_edits / { count++ } END { print count + 0 }' "$fixture_dir/tier-edits.trace")" == 1 ]] \
        || fail "the command must compute the role tier edits once"
    agents_resolve direct.test
    [[ "$AGENT_SERVICE_TIER" == flex && -z "$(_models_registry_get roles worker.test.service_tier)" ]] \
        || fail "the tier clear without a role profile must restore the worker tier"
    write_test_registry "$fixture_dir/models.conf" --update role_service_tiers/worker.test=fast
    check_write '# cleared [roles] worker.test.service_tier' direct.test codex:gpt-old:medium flex direct.test inherit
    if grep -q '^\[role_service_tiers\] worker\.test=' < <(registry_records < "$fixture_dir/models.conf"); then
        fail "the tier clear kept the 6a tier override"
    fi

    write_test_registry "$fixture_dir/models.conf" --update roles/worker.service_tier=fast roles/worker.test.service_tier=fast
    stale_tier_base="$("$SCRIPT_DIR/../lib/py" - "$fixture_dir/models.conf" <<'PYTHON'
from pathlib import Path
import sys

from scripts.lib.models_registry import RegistryEditBase

path = Path(sys.argv[1])
base = RegistryEditBase(path, path.read_text(), ())
print(base.environment({})["MODELS_REGISTRY_EDIT_BASE"])
PYTHON
    )"
    write_test_registry "$fixture_dir/models.conf" --update roles/worker.service_tier=flex roles/worker.test.service_tier=flex
    output="$(MODELS_REGISTRY_EDIT_BASE="$stale_tier_base" admin direct.test fast)" \
        || fail "the retry from a stale tier snapshot failed"
    [[ "${output%%$'\n'*}" == '# kept [roles] worker.test.service_tier=flex' \
        && "$output" == *'task=direct.test family=codex agent=gpt-old effort=medium active=yes tier=flex'* \
        && "$(_models_registry_get roles worker.test.service_tier)" == flex ]] \
        || fail "the tier retry reported a value other than the saved tier: $output"
    output="$(MODELS_REGISTRY_EDIT_BASE="$stale_tier_base" admin direct fast)" \
        || fail "the function-wide retry from a stale tier snapshot failed"
    [[ "${output%%$'\n'*}" == '# kept [roles] worker.service_tier=flex' \
        && "$output" != *'# set codex_service_tier=fast for direct'* \
        && "$output" == *'task=direct.test family=codex agent=gpt-old effort=medium active=yes tier=flex'* \
        && "$(_models_registry_get roles worker.service_tier)" == flex \
        && -z "$(_models_registry_get roles worker.test.service_tier)" ]] \
        || fail "the function-wide retry reported a value other than the saved tier: $output"
    cp "$fixture_dir/models.conf" "$fixture_dir/before-mixed-edit.conf"
    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles \
        roles/unit.model=claude:opus:high assignments/direct.impl=codex
    cp "$fixture_dir/models.conf" "$fixture_dir/before-mixed-tier.conf"
    check_write '# set [roles] worker.implement.service_tier=fast' direct.impl codex:gpt-old:high fast direct.impl fast
    diff -u <({ registry_records < "$fixture_dir/before-mixed-tier.conf"; echo '[roles] worker.implement.service_tier=fast'; } | LC_ALL=C sort) \
        <(registry_records < "$fixture_dir/models.conf") || fail "the mixed tier edit changed another row"
    cp "$fixture_dir/before-mixed-edit.conf" "$fixture_dir/models.conf"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles \
        --replace-section direct.codex --replace-section direct.claude --replace-section direct.options \
        roles/unit.model=claude:opus:high assignments/direct.impl=codex \
        codex.families/astra=gpt-6-astra codex.agents/gpt-6-astra=low,medium,high \
        direct.options/codex_service_tier=flex \
        direct.codex/impl=gpt-old:high direct.codex/test=gpt-old:medium \
        direct.codex/fix=gpt-old:high direct.codex/review=gpt-old:low
    cp "$fixture_dir/models.conf" "$fixture_dir/before-mixed-sweep.conf"
    (
        export MODELS_CONFIG_TIER_ONLY=1
        export CODEX_MODELS_CACHE_FILE="$fixture_dir/astra-cache.json"
        printf '%s\n' '{"models":[{"slug":"gpt-6-astra","visibility":"list"}]}' > "$CODEX_MODELS_CACHE_FILE"
        check_write '# switched direct to astra (codex), efforts kept' direct.impl codex:gpt-6-astra:high flex direct astra
    )
    diff -u <(
        {
            registry_records < "$fixture_dir/before-mixed-sweep.conf"
            printf '[roles] worker.%s.model=codex:astra:%s\n' implement high test medium fix high review low
        } | LC_ALL=C sort
    ) <(registry_records < "$fixture_dir/models.conf") || fail "the mixed model sweep changed another row"
    cp "$fixture_dir/before-mixed-edit.conf" "$fixture_dir/models.conf"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles role_service_tiers/worker=flex
    check_write '# updated [direct.claude] direct.test — dormant' direct.test codex:gpt-old:medium flex direct.test sonnet:high
    [[ "$(_models_registry_get direct.claude test)" == sonnet:high ]] || fail "pair edit missed the dormant family row"
    check_write '# set [role_service_tiers] worker.test=fast' direct.test codex:gpt-old:medium fast direct.test fast
    grep -Fxq '[role_service_tiers] worker.test=fast' < <(registry_records < "$fixture_dir/models.conf") \
        || fail "the tier-only registry missed the installed pass row"
    if _models_config_roles_configured; then fail "the installed editor added a roles section"; fi
    cp "$fixture_dir/before-mixed-edit.conf" "$fixture_dir/models.conf"
    check_write '# updated roles.worker.test.model' direct.test claude:sonnet:high '' direct.test sonnet:high
    grep -Fxq '[roles] worker.test.model=claude:sonnet:high' < <(registry_records < "$fixture_dir/models.conf") \
        || fail "the mixed registry missed the role-first model row"
    [[ "$(_models_registry_get direct.claude test)" == opus:high ]] || fail "the mixed edit changed the legacy model row"

    cp "$fixture_dir/models.conf" "$fixture_dir/before-role-only.conf"
    write_test_registry "$fixture_dir/models.conf" --update --replace-section assignments \
        --replace-section roles --replace-section role_service_tiers \
        roles/worker.test=codex:gpt-old:medium service_tiers/worker=flex
    output="$(admin direct)" || fail "could not display the role-only function"
    [[ "$output" == $'task=direct.test family=codex agent=gpt-old effort=medium active=yes tier=flex\n# current family: codex\n'* ]] \
        || fail "the role-only function omitted its active row or current family: $output"
    [[ "$(admin skills)" == direct ]] || fail "the skills list omitted the role-only function"

    cp "$fixture_dir/before-role-only.conf" "$fixture_dir/models.conf"
    write_test_registry "$fixture_dir/models.conf" --update --replace-section roles --replace-section assignments \
        assignments/direct.impl=claude direct.claude/impl=opus:medium \
        roles/worker.test.model=codex:gpt-old:medium roles/worker.service_tier=flex
    agents_resolve direct.impl
    [[ "$AGENT_FAMILY:$AGENT_MODEL:$AGENT_EFFORT" == claude:opus:medium ]] \
        || fail "the launch resolver missed the exact legacy assignment"
    output="$(admin direct)" || fail "could not display mixed role and assigned tasks"
    [[ "$output" == *'task=direct.impl family=claude agent=opus effort=medium active=yes'* \
        && "$output" == *'task=direct.test family=codex agent=gpt-old effort=medium active=yes'* \
        && "$output" == *'# current family: mixed (overrides: impl=claude)'* ]] \
        || fail "function status missed an active task or the mixed family: $output"

    write_test_registry "$fixture_dir/models.conf" --update --replace-section assignments \
        --replace-section roles --replace-section direct.codex --replace-section direct.claude \
        --replace-section direct.options --replace-section role_service_tiers --replace-section service_tiers \
        roles/worker=claude:opus:high \
        codex.families/astra=gpt-6-astra codex.agents/gpt-6-astra=low,medium,high
    output="$(admin direct)" || fail "could not display the inherited worker profile"
    for task in impl test fix review; do
        grep -Fxq "task=direct.$task family=claude agent=opus effort=high active=yes tier=- word=opus" <<< "$output" \
            || fail "the status omitted the inherited profile for direct.$task: $output"
        [[ "$(_agents_active_family direct "$task")" == claude ]] \
            || fail "the active family check missed the inherited profile for direct.$task"
    done
    grep -Fxq '# current family: claude' <<< "$output" || fail "the status missed the inherited family"

    cp "$fixture_dir/models.conf" "$fixture_dir/before-inherited-sweep.conf"
    (
        export MODELS_CONFIG_TIER_ONLY=1
        export CODEX_MODELS_CACHE_FILE="$fixture_dir/astra-cache.json"
        check_write '# switched direct to astra (codex), efforts kept' direct.impl codex:gpt-6-astra:high '' direct astra
    )
    diff -u <(
        registry_records < "$fixture_dir/before-inherited-sweep.conf" |
            sed 's/^\[roles\] worker=claude:opus:high$/[roles] worker=codex:astra:high, claude:opus:high/' |
            LC_ALL=C sort
    ) <(registry_records < "$fixture_dir/models.conf") || fail "the inherited model sweep changed another row"
)
role_fixture_dir="$TEST_DIR/i1716-00e4a339-9-role-writes"
CONF_DIR="$role_fixture_dir" test_default_models_role_writes "$role_fixture_dir"

write_test_registry "$CONF_DIR/models.conf" --update assignments/cli=codex
cat > "$CONF_DIR/cli.conf" <<'EOF'
# agent: codex
merge_branch.codex.model=gpt-test:high

# agent: claude
merge_branch.claude.model=sonnet:high
EOF
admin_output="$(admin cli)"
[[ "$admin_output" == *"task=cli.merge_branch family=codex agent=gpt-test effort=high active=yes"* ]] \
    || fail "CLI status did not read the active model from cli.conf"
[[ "$admin_output" == *"task=cli.merge_branch family=claude agent=sonnet effort=high active=no"* ]] \
    || fail "CLI status did not show the dormant model from cli.conf"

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
    admin direct claude > "$CONF_DIR/status"
    grep -Fx 'worker=claude:opus:high, codex:gpt-test:high' "$CONF_DIR/models.conf" \
        || fail "the family switch did not reorder the worker row"
    admin design_roles claude > "$CONF_DIR/status"
    grep -F '# kept [roles] designer on codex: no claude pair for design_roles.designer' "$CONF_DIR/status" \
        || fail "a role with one entry must keep its family when the switch names no model"
    admin design_roles.designer sonnet:high > "$CONF_DIR/status"
    grep -Fx 'designer=claude:sonnet:high, codex:gpt-test:medium' "$CONF_DIR/models.conf" \
        || fail "the named model switch did not retain the previous entry"
    if admin production.director gpt-test:high > "$CONF_DIR/status" 2>&1; then
        fail "the unit default changed during the Codex pilot"
    fi
    grep -Fxq 'unit=claude:opus:high' "$CONF_DIR/models.conf" || fail "the unit default changed"
    admin production.showrunner gpt-test:high > "$CONF_DIR/status"
    grep -Fxq 'showrunner=codex:gpt-test:high, claude:opus:high' "$CONF_DIR/models.conf" \
        || fail "the named model move did not add the showrunner's Codex entry"
    admin direct.test flex > "$CONF_DIR/status"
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
    cp "$CONF_DIR/models.conf" "$checkout/models-before-cli.conf"
    admin cli claude > "$checkout/status"
    grep -Fxq 'interactive.family=claude' "$CONF_DIR/cli.conf" || fail "the interactive tool kept Codex"
    grep -Fxq 'merge_branch.family=codex' "$CONF_DIR/cli.conf" || fail "the merge tool lost its configured family"
    grep -Fxq '# kept cli.merge_branch on codex: no claude pair for cli.merge_branch' "$checkout/status" \
        || fail "the family switch did not report the tool that kept Codex"
    cmp "$checkout/models-before-cli.conf" "$CONF_DIR/models.conf" || fail "the CLI edit changed the registry"
)
test_approved_role_writes

echo "models_config tests passed"

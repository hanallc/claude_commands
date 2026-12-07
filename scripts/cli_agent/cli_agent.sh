#!/usr/bin/env bash
# Resolves which agent (codex|claude) the ~/.zshrc CLI aliases — merge,
# code — should run, then runs it.
#
# Use one snapshot of models.conf and cli.conf for each command.
#
# Usage:
#   cli_agent.sh                    # no skill invocation -> launch agent's interactive REPL
#   cli_agent.sh <skill> [args...]  # run <skill> [args...] non-interactively via the configured agent
#   cli_agent.sh --status           # print the resolved CLI assignments and exit

set -euo pipefail

CLI_AGENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$CLI_AGENT_DIR/../agents/models_config.sh"

cli_agent_print_status() {
    export MODELS_LAUNCH_CONFIGURATION
    agents_resolve_print cli.merge_branch
    agents_resolve_print cli.interactive
}

# cli_agent_run <skill...> — no args launches the agent's interactive REPL;
# args are joined into one non-interactive skill invocation.
cli_agent_run() {
    local task invocation skill workers_home program
    local -a agent_args=()

    if [[ $# -eq 0 ]]; then
        task="cli.interactive"
        invocation=""
    else
        skill="$1"
        case "$skill" in
            merge_branch)
                task="cli.$skill"
                ;;
            *)
                echo "ERROR: unknown skill '$skill'. Known skills: merge_branch." >&2
                return 1
                ;;
        esac
        invocation="$*"
    fi

    export MODELS_LAUNCH_CONFIGURATION
    agents_resolve "$task" || return 1

    case "$AGENT_FAMILY" in
        codex)
            workers_home="$(agents_workers_home)" || return 1
            read -r -a agent_args <<< "$(agents_codex_args)"
            models_agent_environment
            program="$(_agents_program codex)" || return 1
            if [[ -n "$invocation" ]]; then
                agent_args+=("$invocation")
            fi
            exec "$CLI_AGENT_DIR/../lib/py" "$CLI_AGENT_DIR/../lib/nix_env.py" exec /usr/bin/env "CODEX_HOME=$workers_home" "$program" "${agent_args[@]}"
            ;;
        claude)
            source "$CLI_AGENT_DIR/../agents/claude_account.sh"
            claude_launch_environment workers || return 1
            AGENT_MODEL="$(_agents_model_slug claude "$AGENT_MODEL")" || return 1
            read -r -a agent_args <<< "$(agents_claude_args)"
            models_agent_environment
            program="$(_agents_program claude)" || return 1
            if [[ -z "$invocation" ]]; then
                exec "$CLI_AGENT_DIR/../lib/py" "$CLI_AGENT_DIR/../lib/nix_env.py" exec-claude "$program" "${agent_args[@]}"
            fi
            exec "$CLI_AGENT_DIR/../lib/py" "$CLI_AGENT_DIR/../lib/nix_env.py" exec-claude "$program" "${agent_args[@]}" -- "/$invocation"
            ;;
    esac
}

case "${1:-}" in
    --status)
        _models_registry_scope --launch cli_agent_print_status
        ;;
    --set)
        echo "ERROR: --set has been removed; use /default_models to edit CLI assignments." >&2
        exit 1
        ;;
    *)
        _models_registry_scope --launch cli_agent_run "$@"
        ;;
esac

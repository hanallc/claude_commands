# shellcheck shell=sh
# Append one config stem with shell builtins.
conf_record() {
    if [ -n "${CONF_READ_LOG:-}" ]; then
        printf '%s\n' "$1" >> "$CONF_READ_LOG"
        if [ "${2:-}" != deferred ]; then conf_record_unknown_input; fi
    fi
}

conf_record_unknown_input() {
    if [ -n "${CONF_INPUT_SCOPE:-}" ] && [ -n "${CONF_READ_LOG:-}" ]; then
        printf '%s\n' '@unknown' >> "$CONF_READ_LOG"
    fi
}

"""Start and stop the verify.sh helper in a bash harness as the verify.sh main flow does."""

import shlex
from pathlib import Path


def verify_helper_harness(verify: Path, *, exit_trap: str = "") -> str:
    """Return bash text that starts the helper and stops it at exit.

    The harness also holds the verify_helper function. The EXIT trap runs exit_trap, then closes the helper's
    pipes and removes its lock as the main flow does. The helper exits when its input pipe closes.
    """
    stop = f"{exit_trap}; verify_helper_harness_stop" if exit_trap else "verify_helper_harness_stop"
    return f"VERIFY_START_DIR={shlex.quote(str(verify.parent))}\n" + r'''verify_helper_harness_stop() {
    exec 70>&- 71<&-
    unset VERIFY_HELPER_INPUT VERIFY_HELPER_OUTPUT
    [[ -z "${VERIFY_HELPER_LOCK:-}" ]] || rm -f -- "$VERIFY_HELPER_LOCK"
}
verify_helper --start
''' + f"trap {shlex.quote(stop)} EXIT\n"

"""Check that Verify can save and resume a wait without compgen."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


VERIFY = Path(__file__).with_name("verify.sh")


class VerifyWaitStateTests(unittest.TestCase):
    def test_wait_resumes_without_compgen(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / "wait-state"
        script = shell_functions(VERIFY, "verify_wait_owner_start", "save_verify_wait_state", "continue_verify_wait") + r'''
set -euo pipefail
if type -t compgen >/dev/null; then enable -n compgen; fi

run() { [[ "$#" == 2 && "$1" == 'two words' && "$2" == '' ]]; }
verify_helper() { [[ "$1" == --start ]]; }
verify_exit() { :; }
finish() {
    [[ "$1" == 0 && "$VERIFY_RESUMED" == 1 && "$VERIFY_WAIT_KIND" == local-step ]]
    [[ "$A_EXPORTED" == 'exported value' && "${Z_MAP[key]}" == $'two\nlines' ]]
    [[ "${exit_diagnostics[0]}" == 'saved diagnostic' ]]
    [[ ! -v A_READONLY && ! -v fixture_lowercase && ! -v VERIFY_WAIT_GATE_WRITE ]]
    printf 'resumed\n'
}

export A_EXPORTED='exported value'
declare -A Z_MAP=([key]=$'two\nlines')
readonly A_READONLY=excluded
fixture_lowercase=excluded
VERIFY_WAIT_GATE_WRITE=excluded
exit_diagnostics=('saved diagnostic')
VERIFY_WAIT_OWNER_START=$(verify_wait_owner_start "$$")
VERIFY_WAIT_SECONDS=7 VERIFY_WAIT_STARTED=${BASH_MONOSECONDS:-$EPOCHSECONDS}
VERIFY_WAIT_KIND=local-step VERIFY_WAIT_HELPER_INPUT=''
VERIFY_WAIT_COMMAND=('two words' '')
VERIFY_STEP_CONTINUATION=finish
save_verify_wait_state "$1"
unset A_EXPORTED
export WAIT_RESUME=$1 WAIT_END=done
exec "$BASH" "$2"
'''
        result = subprocess.run(
            ["bash", "-c", script, "verify-wait-state-test", str(state), str(VERIFY)],
            env=verify_test_environment(), capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, "resumed\n")
        self.assertFalse(state.exists())


if __name__ == "__main__":
    _ = unittest.main()

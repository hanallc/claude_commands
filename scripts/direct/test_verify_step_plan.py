"""Check the step plans of Verify batches."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.lib import test_hang_guard
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_function, shell_functions


VERIFY_SOURCE = Path(__file__).with_name("verify.sh").read_text()
LINT_SOURCE = (Path(__file__).parents[1] / "lint/invoke.sh").read_text()


class VerifyStepPlanTests(unittest.TestCase):
    def test_batches_count_both_lint_steps_from_the_first_request(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder) / "verify.sh"
            shared = shell_functions(Path(__file__).with_name("verify.sh"), "verify_step_count")
            _ = child.write_text("\n".join((
                shared, shell_function(VERIFY_SOURCE, "run_step"),
                shell_function(LINT_SOURCE, "buildlog_step_compiles"),
                r'''
lint_config_enabled() { [[ "$1" == mend || "$1" == clippy ]]; }
step_writes_tree() { return 1; }
route_compiling_step() { printf '%s %s\n' "$2" "$BUILDLOG_STEP_PLAN"; }
BUILDLOG_FIRST_STEP_REQUEST=1
CMD=$1
VERIFY_STEP_COUNT=$(verify_step_count "$CMD")
if [[ "$CMD" == lint ]]; then
    (run_step cargo mend)
    (run_step cargo clippy)
    if [[ "${2:-}" == --repair ]]; then
        (VERIFY_PLAN_FOLLOWUP=1 run_step cargo clippy --fix)
        (run_step cargo clippy)
    fi
else
    run_step cargo "$CMD"
fi
''')))
            parent = "\n".join((
                shared, shell_function(VERIFY_SOURCE, "run_verify_verbs"),
                r'''
lint_config_enabled() { [[ "$1" == mend || "$1" == clippy ]]; }
finish_verify_verb_list() { rm -f -- "$VERIFY_PLAN_PROGRESS"; }
VERIFY_START_DIR=$1
VERIFY_SESSION_TEMP_REQUESTED=0
VERIFY_STEP_WORDS=()
VERIFY_STEP_LENGTHS=()
VERIFY_VERBS=()
if [[ "$2" == comma ]]; then
    VERIFY_VERBS=(lint test doc)
elif [[ "$2" == plus ]]; then
    VERIFY_STEP_WORDS=(check lint test)
    VERIFY_STEP_LENGTHS=(1 1 1)
else
    VERIFY_STEP_WORDS=(check lint --repair test)
    VERIFY_STEP_LENGTHS=(1 2 1)
fi
run_verify_verbs
'''))
            cases = {
                "plus": ["check 1/4", "mend 2/4", "clippy 3/4", "test 4/4"],
                "comma": ["mend 1/4", "clippy 2/4", "test 3/4", "doc 4/4"],
                "repair": ["check 1/4", "mend 2/4", "clippy 3/4", "clippy 4/6", "clippy 5/6", "test 6/6"],
            }
            for form, expected in cases.items():
                with self.subTest(form=form):
                    result = subprocess.run(["bash", "-c", parent, "verify-plan", folder, form],
                        env=verify_test_environment(), text=True, capture_output=True, check=False,
                        timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), expected)

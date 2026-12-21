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
ROUTING_FUNCTIONS = tuple(shell_function(VERIFY_SOURCE, name) for name in (
    "run_step", "route_compiling_step", "placement_once", "record_verify_step_plan",
))

REQUEST_FIXTURE = r'''
lint_config_enabled() { [[ "$1" == mend || "$1" == clippy ]]; }
step_writes_tree() { return 1; }
take_local_placement() { return 0; }
buildlog_begin() { return 0; }
verify_helper() {
    case "$2" in
        submitting-session|source-key) printf 'fixture\n' ;;
        place-step)
            while [[ "$1" != -- ]]; do shift; done
            printf '%s %s\n' "$3" "$BUILDLOG_STEP_PLAN"
            ;;
    esac
}
BUILDLOG_FIRST_STEP_REQUEST=1
BUILDLOG_CALL_ID=fixture
DOC_REPO_TOP=$PWD
'''


class VerifyStepPlanTests(unittest.TestCase):
    def test_batches_count_both_lint_steps_from_the_first_request(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder) / "verify.sh"
            shared = shell_functions(Path(__file__).with_name("verify.sh"), "verify_step_count")
            _ = child.write_text("\n".join((
                shared, *ROUTING_FUNCTIONS,
                shell_function(LINT_SOURCE, "buildlog_step_compiles"),
                REQUEST_FIXTURE,
                r'''
CMD=$1
VERIFY_STEP_COUNT=$(verify_step_count "$CMD")
if [[ "$CMD" == lint ]]; then
    (run_step cargo mend)
    (run_step cargo clippy)
    if [[ "${2:-}" == --repair ]]; then
        (VERIFY_PLAN_FOLLOWUP=1 run_step cargo clippy --fix)
        (run_step cargo clippy)
    elif [[ "${2:-}" == --reuse ]]; then
        (LINT_REPAIR_PENDING_GRANT=1 VERIFY_PLAN_FOLLOWUP=1 run_step cargo clippy --fix)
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
elif [[ "$2" == repair ]]; then
    VERIFY_STEP_WORDS=(check lint --repair test)
    VERIFY_STEP_LENGTHS=(1 2 1)
else
    VERIFY_STEP_WORDS=(check lint --reuse test)
    VERIFY_STEP_LENGTHS=(1 2 1)
fi
run_verify_verbs
'''))
            cases = {
                "plus": ["check 1/4", "mend 2/4", "clippy 3/4", "test 4/4"],
                "comma": ["mend 1/4", "clippy 2/4", "test 3/4", "doc 4/4"],
                "repair": ["check 1/4", "mend 2/4", "clippy 3/4", "clippy 4/6", "clippy 5/6", "test 6/6"],
                "reuse": ["check 1/4", "mend 2/4", "clippy 3/4", "clippy 4/5", "test 5/5"],
            }
            for form, expected in cases.items():
                with self.subTest(form=form):
                    result = subprocess.run(["bash", "-c", parent, "verify-plan", folder, form],
                        env=verify_test_environment(), text=True, capture_output=True, check=False,
                        timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), expected)

    def test_standalone_failing_judgment_reserves_room_for_a_repair(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            script = "\n".join((
                *ROUTING_FUNCTIONS,
                shell_function(VERIFY_SOURCE, "run_lint_judgment"),
                shell_function(LINT_SOURCE, "buildlog_step_compiles"),
                REQUEST_FIXTURE,
                r'''
start_tree_watch() { return 0; }
finish_tree_watch() { return 0; }
invoke_judging_clippy() {
    (run_step cargo clippy "$@")
    [[ $((judgments += 1)) == 2 ]]
}
first_judgment_permits_repair() { [[ "$1" == 1 ]]; }
_lint_config_raw() { printf '1\n'; }
lint_copy_begin() { return 0; }
lint_copy_return() { return 0; }
lint_fix_tree_key() { printf 'tree\n'; }
fmt_cargo() { return 0; }
invoke_clippy_fix() { (run_step cargo clippy --fix "$@"); }
lint_rewrite() { "$@"; }
CMD=lint
PKG=fixture
VERIFY_STEP_COUNT=1
HOLD_LINT=0
judgments=0
TMPDIR=$1
VERIFY_PLAN_PROGRESS="$TMPDIR/progress"
run_lint_judgment
'''))
            result = subprocess.run(["bash", "-c", script, "verify-plan", folder],
                env=verify_test_environment(), text=True, capture_output=True, check=False,
                timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["clippy 1/2", "clippy 2/3", "clippy 3/3"])

"""Check shell invocation output and failures of tee and lint configuration."""

from __future__ import annotations

from pathlib import Path
from shlex import quote
import subprocess
import tempfile
from typing import final
import unittest

from scripts.direct.verify_lint_scope_test_support import SCRIPTS, VERIFY
from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.lib.shell_test_support import shell_function
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


@final
class InvokeOutputTests(unittest.TestCase):
    def function_body(self, name: str) -> str:
        source = (SCRIPTS / "lint" / "invoke.sh").read_text(encoding="utf-8")
        return shell_function(source, name)

    def shell(self, script: str, root: Path) -> subprocess.CompletedProcess[str]:
        environment = {**verify_test_environment(), "HOME": str(root), "TMPDIR": str(root)}
        return subprocess.run(
            ["bash", "-c", script], cwd=root, env=environment,
            capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )

    def command_stubs(self) -> str:
        return r'''
set -euo pipefail
SANDBOX_SIGNATURE=not-a-sandbox-failure
buildlog_step_compiles() { return 1; }
buildlog_begin() { :; }
buildlog_check_nested_step() { :; }
buildlog_exec() { "$@"; }
buildlog_finish_memory() { :; }
buildlog_end() { :; }
sweep_after_step() { :; }
lint_run_folder() { LINT_RUN_DIR=$TMPDIR; }
'''

    def attempt_functions(self) -> str:
        return "\n".join(self.function_body(name) for name in (
            "with_gate_report", "buildlog_retry_unstarted_step", "without_progress_frames", "buildlog_exec_with_progress",
            "buildlog_prepare_step_attempt", "buildlog_admit_step_attempt", "buildlog_execute_step_attempt",
            "buildlog_save_step_attempt", "run_step_attempt", "run_once", "buildlog_resume_step_attempt"))

    def test_shell_libraries_use_no_named_descriptor_redirections(self) -> None:
        for path in (SCRIPTS / "lint" / "invoke.sh", VERIFY):
            with self.subTest(path=path):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"\{[A-Za-z_][A-Za-z_0-9]*\}[<>]")

    def test_ordinary_step_returns_command_status_when_tee_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bin"
            binary.mkdir()
            tee = binary / "tee"
            _ = tee.write_text("#!/bin/sh\ncat\nexit 7\n", encoding="utf-8")
            tee.chmod(0o755)
            for status in (0, 47):
                with self.subTest(status=status):
                    script = self.command_stubs() + self.attempt_functions()
                    script += f'\nexport PATH="$PWD/bin:$PATH"\nif run_once bash -c "exit {status}"; then result=0; else result=$?; fi\nexit "$result"\n'
                    result = self.shell(script, root)
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_attempt_resumes_after_each_wait_callback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "attempt.sh"
            _ = runner.write_text(self.command_stubs() + self.attempt_functions() + r'''
LINT_LEFT_QUEUE_STATUS=75
BUILDLOG_MEM_OUTCOME=Granted BUILDLOG_MEM_WAIT_S=7
buildlog_step_compiles() { return 0; }
buildlog_begin() { echo begin; }
buildlog_release_memory() { echo "release $1"; }
buildlog_exec() { printf 'run %s\n' "$*"; return 47; }
buildlog_end() { echo "end $1, waited $BUILDLOG_MEM_WAIT_S"; }
build_hold_check_local() {
    if [[ "$TARGET" == admission_hold && ! -f checked ]]; then
        touch checked
        return 10
    fi
}
resume_here() {
    [[ "$attempt_resume" == "$TARGET" && ! -f state ]] || return 0
    (umask 077; buildlog_save_step_attempt >state)
    export WAIT_RESUME=$PWD/state CALLBACK_PID=$$
    printf -v finish '%q %q' "$BASH" "$0"
    exec "$BASH" "$TEST_WAIT_SCRIPT" --interval "$TEST_INTERVAL" --step 'false' --finish "$finish"
}
build_hold_wait_local() { echo "hold $attempt_resume"; resume_here; }
buildlog_wait_for_memory() { echo memory; resume_here; }
buildlog_retry_unstarted_step() {
    echo "retry $attempt_status"
    if [[ "${TEST_RETRY:-0}" == 1 && ! -f state ]]; then BUILDLOG_RETRY_STEP=1; fi
    resume_here
}
if [[ -n "${CALLBACK_PID:-}" ]]; then
    [[ "$CALLBACK_PID" == "$$" && "$WAIT_END" == "step 1" ]] || exit 99
    buildlog_resume_step_attempt "$WAIT_RESUME" "${CALLBACK_STATUS:-0}" fake 'two words' ''
else
    run_once fake 'two words' ''
fi
''', encoding="utf-8")
            cases: tuple[tuple[str, int, list[str]], ...] = (
                ("initial_hold", 0, ["begin", "memory"]),
                ("initial_hold", 75, []),
                ("memory", 0, []),
                ("memory", 2, ["release 2"]),
                ("admission_hold", 0, ["memory"]),
                ("admission_hold", 75, []),
                ("retry", 0, ["end 47, waited 7"]),
                ("retry", 76, []),
            )
            wait_script = SCRIPTS / "lib" / "wait.sh"
            wait_settings = (f"export TEST_WAIT_SCRIPT={quote(str(wait_script))} "
                             + f"TEST_INTERVAL={TEST_HANG_GUARD_SECS}")
            for stage, callback_status, after_resume in cases:
                with self.subTest(stage=stage, callback_status=callback_status):
                    if (root / "state").exists():
                        (root / "state").unlink()
                    if (root / "checked").exists():
                        (root / "checked").unlink()
                    script = "\n".join((
                        wait_settings,
                        f"export TARGET={stage} CALLBACK_STATUS={callback_status}",
                        "exec bash attempt.sh",
                    ))
                    result = self.shell(script, root)
                    self.assertEqual(result.returncode, callback_status or 47, result.stdout + result.stderr)
                    expected = ["+ fake two words ", "hold initial_hold"]
                    if stage != "initial_hold":
                        expected += ["begin", "memory"]
                    if stage == "admission_hold":
                        expected += ["release 0", "hold admission_hold"]
                    if stage == "retry":
                        expected += ["run fake two words ", "retry 47"]
                    expected += after_resume
                    if not callback_status and stage != "retry":
                        expected += ["run fake two words ", "retry 47",
                                     f"end 47, waited {14 if stage == 'admission_hold' else 7}"]
                    self.assertEqual(result.stdout.splitlines(), expected)
                    self.assertTrue((root / "state").is_file())
                    self.assertEqual(list(root.glob("lint_invoke.*.log")), [])
            (root / "state").unlink()
            result = self.shell("\n".join((wait_settings, "export TARGET=retry TEST_RETRY=1",
                                          "exec bash attempt.sh")), root)
            self.assertEqual(result.returncode, 47, result.stdout + result.stderr)
            attempt = ["+ fake two words ", "hold initial_hold", "begin", "memory",
                       "run fake two words ", "retry 47"]
            self.assertEqual(result.stdout.splitlines(), attempt * 2 + ["end 47, waited 7"])
            self.assertEqual(list(root.glob("lint_invoke.*.log")), [])

    def test_clippy_fix_preserves_extra_lints_and_run_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = "set -euo pipefail\nCLIPPY_FIX_JOBS=8\n"
            script += self.function_body("invoke_clippy") + "\n"
            script += self.function_body("invoke_clippy_fix") + r'''
lint_config_enabled() { return 0; }
run() { printf '%s\n' "$@"; return 47; }
invoke_clippy_fix -p sample --lib -- -A clippy::type_complexity
'''
            result = self.shell(script, root)
            self.assertEqual(result.returncode, 47, result.stdout + result.stderr)
            self.assertEqual(result.stdout.splitlines(), [
                "env", "-u", "CARGO_MAKEFLAGS", "-u", "MAKEFLAGS", "-u", "MFLAGS",
                "cargo", "clippy", "--jobs", "8", "--fix", "--allow-dirty", "--allow-staged", "--allow-no-vcs",
                "-p", "sample", "--lib", "--", "-D", "warnings", "-A", "clippy::type_complexity",
            ])

    def test_clippy_fix_off_prints_skip_notice_without_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = "set -euo pipefail\n"
            script += self.function_body("invoke_clippy") + "\n"
            script += self.function_body("invoke_clippy_fix") + r'''
lint_config_enabled() { return 1; }
lint_config_skip_notice() { printf 'SKIPPED: %s\n' "$2"; }
run() { printf 'unexpected run\n'; return 99; }
invoke_clippy_fix --workspace --all-targets --all-features --keep-going
'''
            result = self.shell(script, root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.splitlines(), [
                "SKIPPED: cargo clippy --fix --allow-dirty --allow-staged --allow-no-vcs"
                + " --workspace --all-targets --all-features --keep-going",
            ])



if __name__ == "__main__":
    _ = unittest.main()

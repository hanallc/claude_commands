"""Check lease renewal, admission retry, and loaded lint input identity."""
from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import NamedTuple
import unittest
from unittest import mock

from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers, verify_test_environment

from scripts.direct import verify_lint_scope_test_support as lint_support
from scripts.direct.test_verify_lint_scope import assert_clippy_calls
from scripts.direct.verify_lint_cache_test_support import VerifyLintCacheFixture
from scripts.lib.shell_test_support import shell_functions
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct.verify_token_wait_test_support import VerifyTokenWaitFixture, BOARD, VERIFY
from scripts.direct.wait_for_test_state import wait_until

SCRIPTS = VERIFY.parent.parent


def token_renewal_functions() -> str:
    return shell_functions(VERIFY, "collect_child", "wait_for_token_renewal", "start_token_renewer", "stop_token_renewer")


def token_admission_functions() -> str:
    return shell_functions(VERIFY, "record_token_wait", "buildlog_wait_for_memory")



class StepMember(NamedTuple):
    pid: int


class LongStepOwnershipTests(VerifyTokenWaitFixture):
    def board(self, board: Path, *words: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(BOARD), words[0], str(board), *words[1:]],
                              env=self.environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

    def test_running_step_renews_past_its_original_hold_and_stops_on_release(self) -> None:
        _ = write_config_fixture(
            self.root / "direct.conf",
            "verify_token_hold_seconds=2\nverify_token_renew_seconds=1",
        )
        board = self.root / "board"
        process = self.start_owned_step(self.blocked_step_environment(board))
        lock = board / "locks" / "cargo.d"
        with ExitStack() as cleanup:
            try:
                self.wait_for_running(self.root / "step-waiting", process)
                step_group = self.owned_step_group(board)
                cleanup.enter_context(self.verified_step_cleanup(process.pid, step_group))
                self.started_groups.discard(process.pid)
                original_expiry = int((lock / "expires").read_text())
                # Observe renewal after the original lease expires.
                wait_until(
                    lambda: int((lock / "expires").read_text() or "0") > original_expiry + 2, lock, processes=(process,)
                )
                rival = self.board(board, "acquire", "second", "cargo", "--pid", str(os.getpid()))
                self.assertNotEqual(rival.returncode, 0, rival.stdout + rival.stderr)
                self.assertEqual((lock / "holder").read_text().strip(), "first")
            finally:
                (self.root / "release").touch()
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(process.returncode, 0, output + errors)
            self.assertFalse(lock.exists())
            # The exit status can arrive before the remaining group members stop.
            members = self.live_group_processes(process.pid) + self.live_group_processes(step_group)
            if members:
                wait_until(lambda: not (self.live_group_processes(process.pid) or self.live_group_processes(step_group)),
                           self.root, processes=[StepMember(pid) for pid in members])
            self.assert_no_step_survivors(process.pid, step_group)

    def test_expired_matching_live_step_keeps_ownership_but_dead_holder_is_freed(self) -> None:
        board = self.root / "board"
        process = self.start_owned_step({**self.environment, "UNIT_RUN_DIR": str(board),
                                    "UNIT_TEAM_ROLE": "first", "TEST_BLOCK": "1",
                                    })
        lock = board / "locks" / "cargo.d"
        try:
            self.wait_for_running(self.root / "running", process)
            _ = (lock / "expires").write_text("0")
            rival = self.board(board, "acquire", "second", "cargo", "--pid", str(os.getpid()))
            self.assertNotEqual(rival.returncode, 0, rival.stdout + rival.stderr)
            self.assertIsNone(process.poll())
            self.end_group(process.pid)
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            rival = self.board(board, "acquire", "second", "cargo", "--pid", str(os.getpid()))
            self.assertEqual(rival.returncode, 0, rival.stdout + rival.stderr)
        finally:
            (self.root / "release").touch()
            self.end_group(process.pid)
            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            _ = self.board(board, "release", "second", "cargo", "--pid", str(os.getpid()))

    def test_every_step_renews_before_launching_its_command(self) -> None:
        harness = self.root / "two-steps.sh"
        _ = harness.write_text("set -eu\n" + shell_functions(VERIFY, "renew_token")
                               + token_renewal_functions()
                               + shell_functions(VERIFY, "buildlog_exec") + r'''
BOARD_HELPER=$1 BOARD_DIR=$2 BOARD_SLOT=holder STEP_RECORD_SCRIPT="$TEST_STEP_SCRIPT"
source "${STEP_RECORD_SCRIPT%/*}/../lib/conf.sh"
TOKEN_HOLD_S="$(conf_value direct verify_token_hold_seconds)"
TOKEN_RENEW_S="$(conf_value direct verify_token_renew_seconds)"
TOKEN_HELD=1 PY=$3 STEP_OWNER_PY=""
HOLD_WAIT_DIR="$TEST_HOLD_DIR"
bash "$BOARD_HELPER" acquire "$BOARD_DIR" "$BOARD_SLOT" cargo --pid $$ --hold 30
buildlog_exec_unowned() {
    test "$(cat "$BOARD_DIR/locks/cargo.d/expires")" -gt 0 || return 99
    printf 'command started after renewal\n'
}
for step in first second; do
    printf 0 > "$BOARD_DIR/locks/cargo.d/expires"
    buildlog_exec true
done
test -z "${TOKEN_RENEWER_PID:-}"
bash "$BOARD_HELPER" release "$BOARD_DIR" "$BOARD_SLOT" cargo --pid $$
''')
        result = subprocess.run(["bash", str(harness), str(BOARD), str(self.root / "board"), sys.executable],
                                env={**self.environment, "TEST_STEP_SCRIPT": str(VERIFY.with_name("step_record.py")), "TEST_HOLD_DIR": str(self.root)}, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("command started after renewal"), 2)

    def memory_wait_process(self, *, lose_at_launch: bool = False, scoped_attempt: bool = False,
                            board_helper: Path = BOARD, noncompiling: bool = False) -> ManagedProcess[str]:
        # Use the real board and ownership guard with controlled admission replies.
        _ = write_config_fixture(self.root / "direct.conf", "verify_token_hold_seconds=2\nverify_token_renew_seconds=1")
        source = VERIFY.read_text()
        owner_start = source.index("STEP_OWNER_PY='\n")
        owner_end = source.index("\nrelease_token() {", owner_start)
        harness = self.root / "held-memory.sh"
        _ = harness.write_text('set -eu\nsource "$4"\n'
                               + source[owner_start:owner_end]
                               + shell_functions(VERIFY, "release_token")
                               + token_admission_functions() + r'''
BOARD_HELPER=$1 BOARD_DIR=$2 BOARD_SLOT=first
source "${STEP_RECORD_SCRIPT%/*}/../lib/conf.sh"
TOKEN_HOLD_S="$(conf_value direct verify_token_hold_seconds)"
TOKEN_RENEW_S="$(conf_value direct verify_token_renew_seconds)"
TOKEN_USED=1 TOKEN_HELD=0 TOKEN_WAIT_FILE="$TEST_ROOT/token-waits" TOKEN_WAITED=0 PY=$3
BUILDLOG_MEM_WAIT_S=0 BUILDLOG_MEM_WAIT_FROM=0 BUILDLOG_MEM_OUTCOME=Granted passes=0
HOLD_WAIT_DIR="$TEST_ROOT/hold"
mkdir -p "$HOLD_WAIT_DIR"
hold_first_sampler_tick() {
    mkdir "$TEST_ROOT/first-sampler" 2>/dev/null || return 1
    "$PY" -c '
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
temporary = root / "sampler-child.tmp"
temporary.write_text(str(os.getpid()))
temporary.replace(root / "sampler-child")
if sys.argv[2] == "fifo":
    with (root / "sampler-stop").open("rb") as stop:
        stop.read()
else:
    sys.stdin.buffer.read()
' "$TEST_ROOT" "$1" >/dev/null 2>&1
}
eval "$(declare -f buildlog_sample_anon | sed '1s/buildlog_sample_anon/sample_anon_actual/')"
buildlog_sample_anon() {
    # Main uses sleep. The fixed sampler uses the stop pipe.
    sleep() { hold_first_sampler_tick fifo || command sleep "$@"; }
    if declare -F buildlog_wait_sample_tick >/dev/null; then
        eval "$(declare -f buildlog_wait_sample_tick | sed '1s/buildlog_wait_sample_tick/sample_tick_actual/')"
        buildlog_wait_sample_tick() {
            if hold_first_sampler_tick pipe; then return 1; fi
            sample_tick_actual
        }
    fi
    sample_anon_actual "$@"
}
eval "$(declare -f buildlog_exec_unowned | sed '1s/buildlog_exec_unowned/buildlog_exec_actual/')"
buildlog_exec_unowned() {
    if [[ "$TEST_LOSE_AT_LAUNCH" == 1 && ! -f "$TEST_ROOT/lost-at-launch" ]]; then
        if [[ "$TEST_SCOPED_ATTEMPT" == 1 ]]; then
            "$PY" "$TEST_WAIT_HELPER" "$TEST_ROOT/sampler-child"
        fi
        : > "$TEST_ROOT/lost-at-launch"
        bash "$BOARD_HELPER" release "$BOARD_DIR" "$BOARD_SLOT" cargo --pid $$
    fi
    buildlog_exec_actual "$@"
}
step_state() { :; }
sync_token_state() { :; }
buildlog_token_wait() { buildlog_release_memory 0; }
token_acquired() { TOKEN_HELD=1; }
build_hold_wait_local() { :; }
build_hold_check_local() { :; }
buildlog_begin() {
    BUILDLOG_START="" BUILDLOG_PEAK="" BUILDLOG_MEM_MAX_PATH="" BUILDLOG_MEM_SAMPLING_CONTEXT=""
    if [[ "$TEST_SCOPED_ATTEMPT" == 1 ]]; then
        BUILDLOG_PEAK="$TEST_ROOT/attempt.$RANDOM.peak"
    fi
}
buildlog_end() {
    printf '%s\n' "$1" >> "$TEST_ROOT/recorded-statuses"
    [[ -z "$BUILDLOG_PEAK" ]] || rm -f "$BUILDLOG_PEAK"
}
# Run the real scope shell without requiring a user systemd manager.
systemd-run() {
    while [[ "$1" != -- ]]; do shift; done
    shift
    printf '%s\n' "$BUILDLOG_PEAK" >> "$TEST_ROOT/scoped-attempts"
    "$@"
}
sweep_after_step() { :; }
buildlog_release_memory() {
    rm -f "$TEST_ROOT/reservation"
    BUILDLOG_MEM_RESERVATION=""
}
# Use the real board for token ownership.
acquire_token() {
    TOKEN_WAITED=0
    [[ "$TOKEN_HELD" == 0 ]] || return 0
    : > "$TEST_ROOT/token-wait"
    bash "$BOARD_HELPER" acquire "$BOARD_DIR" "$BOARD_SLOT" cargo --pid $$ --hold "$TOKEN_HOLD_S" --wait 30
    TOKEN_HELD=1
    if [[ -f "$TEST_ROOT/acquisitions" ]]; then TOKEN_WAITED=7; fi
    printf 'acquired\n' >> "$TEST_ROOT/acquisitions"
    rm -f "$TEST_ROOT/token-wait"
}
buildlog_wait_for_memory_only() {
    passes=$(( passes + 1 ))
    if (( passes == 1 )); then
        : > "$TEST_ROOT/memory-wait"
        "$PY" "$TEST_WAIT_HELPER" "$TEST_RELEASE"
    fi
    BUILDLOG_MEM_RESERVATION="$TEST_ROOT/reservation"
    : > "$BUILDLOG_MEM_RESERVATION"
    printf '%s\n' "$TOKEN_HELD" >> "$TEST_ROOT/admission-holders"
}
trap 'stop_token_renewer; release_token; buildlog_release_memory; rm -rf "$HOLD_WAIT_DIR"' EXIT
if [[ "$TEST_NONCOMPILING" == 1 ]]; then
    buildlog_step_compiles() { return 1; }
    acquire_token
fi
run_once cargo check
release_token
''')
        # The fake cargo command uses the real launcher and ownership guard.
        environment = {**self.environment, "TEST_ROOT": str(self.root), "STEP_RECORD_SCRIPT": str(VERIFY.with_name("step_record.py")),
                       "TEST_LOSE_AT_LAUNCH": "1" if lose_at_launch else "0",
                       "TEST_SCOPED_ATTEMPT": "1" if scoped_attempt else "0",
                       "TEST_REAL_BOARD": str(BOARD), "TEST_NONCOMPILING": "1" if noncompiling else "0",
                       "TEST_BLOCK": "1", "TEST_RUNNING": str(self.root / "command-ran")}
        process = self.enterContext(launch(["bash", str(harness), str(board_helper), str(self.root / "board"), sys.executable,
                                    str(SCRIPTS / "lint" / "invoke.sh")],
                                   cwd=self.root, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        self.addCleanup(self.finish_memory_wait, process)
        return process

    def finish_memory_wait(self, process: ManagedProcess[str]) -> None:
        (self.root / "release").touch()
        if process.poll() is None:
            self.end_group(process.pid)
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def test_a_memory_wait_holds_no_token_and_the_step_takes_it_after_the_grant(self) -> None:
        process = self.memory_wait_process()
        lock = self.root / "board" / "locks" / "cargo.d"
        self.wait_for_running(self.root / "memory-wait", process)
        self.assertFalse(lock.exists(), "the memory wait holds the token")
        (self.root / "release").touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertTrue((self.root / "command-ran").exists())
        self.assertEqual((self.root / "admission-holders").read_text().splitlines(), ["0"])
        self.assertEqual((self.root / "acquisitions").read_text().splitlines(), ["acquired"])
        self.assertFalse(lock.exists())
        self.assertEqual(self.live_owned_processes(process), [])

    def test_a_grant_keeps_its_reservation_while_a_peer_holds_the_token(self) -> None:
        process = self.memory_wait_process()
        board = self.root / "board"
        self.wait_for_running(self.root / "memory-wait", process)
        rival = self.board(board, "acquire", "second", "cargo", "--pid", str(os.getpid()))
        self.assertEqual(rival.returncode, 0, rival.stdout + rival.stderr)
        try:
            (self.root / "release").touch()
            self.wait_for_running(self.root / "token-wait", process)
            self.assertTrue((self.root / "reservation").exists(), "the token wait gave up its grant")
            self.assertFalse((self.root / "command-ran").exists())
        finally:
            _ = self.board(board, "release", "second", "cargo", "--pid", str(os.getpid()))
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertTrue((self.root / "command-ran").exists())
        self.assertEqual((self.root / "admission-holders").read_text().splitlines(), ["0"])
        self.assertEqual((self.root / "recorded-statuses").read_text().splitlines(), ["0"])
        self.assertFalse((self.root / "reservation").exists())
        self.assertFalse((self.root / "hold").exists())
        self.assertEqual(self.live_owned_processes(process), [])

    def test_ownership_guard_refusal_readmits_before_running_and_records_only_the_step(self) -> None:
        os.mkfifo(self.root / "sampler-stop")
        process = self.memory_wait_process(lose_at_launch=True, scoped_attempt=True)
        self.wait_for_running(self.root / "memory-wait", process)
        (self.root / "release").touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertTrue((self.root / "command-ran").exists())
        self.assertEqual((self.root / "acquisitions").read_text().splitlines(), ["acquired", "acquired"])
        # Each memory wait runs without the token.
        self.assertEqual((self.root / "admission-holders").read_text().splitlines(), ["0", "0"])
        self.assertEqual((self.root / "recorded-statuses").read_text().splitlines(), ["0"])
        # The first take waits for no peer, so only the retry records a token wait.
        self.assertEqual((self.root / "token-waits").read_text().splitlines(), ["7"])
        self.assertFalse((self.root / "reservation").exists())
        self.assertFalse((self.root / "hold").exists())
        self.assertEqual(len((self.root / "scoped-attempts").read_text().splitlines()), 2)
        self.assertEqual(list(self.root.glob("attempt.*.peak")), [], "discarded scope kept its peak file")
        self.assertEqual(list(self.root.glob("attempt.*.peak.cgroup")), [])
        child = int((self.root / "sampler-child").read_text())
        self.assertEqual(self.live_group_processes(process.pid), [], f"sampler child PID {child}")

    def test_unstarted_noncompiling_step_reacquires_before_its_command(self) -> None:
        process = self.memory_wait_process(lose_at_launch=True, noncompiling=True)
        self.wait_for_running(self.root / "command-ran", process)
        (self.root / "release").touch()
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual((self.root / "acquisitions").read_text().splitlines(), ["acquired", "acquired"])
        self.assertEqual((self.root / "recorded-statuses").read_text().splitlines(), ["0"])
        self.assertFalse((self.root / "board/locks/cargo.d").exists())

    def test_renew_requires_the_matching_holder_pid(self) -> None:
        board = self.root / "board"
        answer = self.board(board, "acquire", "same", "cargo", "--pid", str(os.getpid()))
        self.assertEqual(answer.returncode, 0, answer.stderr)
        lock = board / "locks" / "cargo.d"
        _ = (lock / "expires").write_text("0")
        wrong = self.board(board, "renew", "same", "cargo", "--pid", str(os.getppid()), "--hold", "30")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertEqual((lock / "expires").read_text(), "0")
        _ = write_config_fixture(self.root / "direct.conf", "token_guard_attempts=2\ntoken_guard_delay_ms=1")
        with (board / "locks/cargo.guard").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            busy = self.board(board, "renew", "same", "cargo", "--pid", str(os.getpid()), "--hold", "30")
            self.assertEqual(busy.returncode, 2, busy.stdout + busy.stderr)
            self.assertEqual((lock / "expires").read_text(), "0")
        right = self.board(board, "renew", "same", "cargo", "--pid", str(os.getpid()), "--hold", "30")
        self.assertEqual(right.returncode, 0, right.stderr)
        self.assertGreater(int((lock / "expires").read_text()), 0)
        _ = self.board(board, "release", "same", "cargo", "--pid", str(os.getpid()))

    def assert_no_step_survivors(self, wrapper_pid: int, step_group: int) -> None:
        survivors = self.live_group_processes(wrapper_pid) + self.live_group_processes(step_group)
        self.assertEqual(survivors, [], f"Live PIDs in the fixture sessions: {survivors}")

    def test_survivor_check_detects_a_live_step_and_the_wrapper_end_ends_it(self) -> None:
        board = self.root / "board"
        with ExitStack() as cleanup:
            process = self.start_owned_step(self.blocked_step_environment(board))
            _ = cleanup.callback(process.communicate, timeout=TEST_HANG_GUARD_SECS)
            _ = cleanup.callback((self.root / "release").touch)
            self.wait_for_running(self.root / "step-waiting", process)
            step_group = self.owned_step_group(board)
            self.started_groups.add(step_group)
            with self.verified_step_cleanup(process.pid, step_group):
                step_members = self.live_group_processes(step_group)
                self.assertIn(int((self.root / "cargo-pid").read_text()), step_members)
                with self.assertRaisesRegex(AssertionError, "Live PIDs in the fixture sessions"):
                    self.assert_no_step_survivors(process.pid, step_group)
                # The step guardian ends the step when its owner in the wrapper group ends.
                self.end_group(process.pid)
                _ = process.wait(timeout=TEST_HANG_GUARD_SECS)
                wait_until(lambda: not self.live_group_processes(step_group), self.root,
                           processes=[StepMember(pid) for pid in step_members])
                self.assert_no_step_survivors(process.pid, step_group)


class LintInputIdentityTests(VerifyLintCacheFixture):
    def test_helper_replacement_keeps_size_and_mtime_but_runs_new_code(self) -> None:
        helper = self.root / "fixture_answer.py"
        cache = self.root.parent / "bytecode"
        # This test needs a child that writes compiled files.
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        self.environment["PYTHONPYCACHEPREFIX"] = str(cache)

        def answer() -> str:
            result = subprocess.run(
                [sys.executable, "-c", "import fixture_answer; print(fixture_answer.value)"],
                cwd=self.root, env=self.environment, text=True, capture_output=True, check=True,
                timeout=TEST_HANG_GUARD_SECS,
            )
            return result.stdout

        self.write_executable(helper, "value = 1\n")
        original = helper.stat()
        self.assertEqual(answer(), "1\n")
        self.assertTrue(any(cache.rglob("fixture_answer.*.pyc")))
        self.write_executable(helper, "value = 2\n")
        os.utime(helper, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(helper.stat().st_size, original.st_size)
        self.assertEqual(helper.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(answer(), "2\n")

    def private_scripts(self) -> tuple[Path, Path]:
        scripts = Path(self.environment["HOME"]) / ".claude" / "scripts"
        _ = copy_helpers(Path(self.environment["HOME"]), *VERIFY_HELPERS)
        return scripts / "direct" / "verify.sh", scripts / "lint" / "invoke.sh"

    def test_script_edits_during_lint_add_no_fix_pass_or_tree_change_notice(self) -> None:
        verify, invoke = self.private_scripts()
        _ = self.enable_cache()
        cargo = lint_support.CARGO_STUB.replace('if arguments[:1] == ["clippy"]:', '''if arguments[:1] == ["clippy"]:
    for path in (Path(os.environ["TEST_PRIVATE_VERIFY"]), Path(os.environ["TEST_PRIVATE_INVOKE"]),
                 Path(os.environ["CONF_DIR"]) / "lint.conf"):
        with path.open("a") as script:
            script.write("\\n# changed while clippy ran\\n")
if arguments[:1] == ["clippy"]:''')
        self.write_executable(self.root / "bin" / "cargo", cargo)
        self.environment.update(TEST_PRIVATE_VERIFY=str(verify), TEST_PRIVATE_INVOKE=str(invoke))
        with mock.patch.object(lint_support, "VERIFY", verify):
            result = self.verify("lint", "sample")
        assert_clippy_calls(self, fix_passes=0)
        self.assertNotIn("tree changed", result.stdout + result.stderr)

    def test_script_edit_during_fix_cannot_cache_a_pass_for_the_new_script(self) -> None:
        verify, invoke = self.private_scripts()
        cache = self.enable_cache()
        cargo = lint_support.CARGO_STUB.replace('if arguments[:1] == ["clippy"]:', '''if arguments[:1] == ["clippy"] and "--fix" in arguments:
    script = Path(os.environ["TEST_PRIVATE_INVOKE"])
    marker = script.with_suffix(".edited")
    if not marker.exists():
        with script.open("a") as output:
            output.write("\\n# updated once during the fix pass\\n")
        marker.touch()
if arguments[:1] == ["clippy"]:''')
        from scripts.direct.test_verify_lint_judgment import FIRST_JUDGMENT, LINT_FINDING
        self.write_executable(self.root / "bin" / "cargo", FIRST_JUDGMENT + cargo)
        self.environment.update({"TEST_CLIPPY_FIRST_STATUS": "101",
                                 "TEST_CLIPPY_FIRST_DIAGNOSTIC": LINT_FINDING})
        self.environment["TEST_PRIVATE_INVOKE"] = str(invoke)
        with mock.patch.object(lint_support, "VERIFY", verify):
            _ = self.verify("lint", "sample")
            assert_clippy_calls(self)
            self.assertEqual(list(cache.glob("*.pass")), [], "old loaded code certified the new script")
            _ = self.verify("lint", "sample")
            assert_clippy_calls(self)
            self.assertEqual(len(list(cache.glob("*.pass"))), 1)
            _ = self.verify("lint", "sample")
            self.assertEqual(self.calls("clippy"), [])


    def test_lost_token_status_is_not_cached_as_a_tree_lint_failure(self) -> None:
        cache = self.enable_cache()
        self.environment["TEST_CLIPPY_STATUS"] = "125"
        result = self.invoke_verify("lint", "sample", cwd=self.root)
        self.assertEqual(result.returncode, 125, result.stdout + result.stderr)
        self.assertEqual(list(cache.glob("*.fail")), [])
        self.environment["TEST_CLIPPY_STATUS"] = "0"
        _ = self.verify("lint", "sample")
        assert_clippy_calls(self, fix_passes=0)

    def test_a_lint_script_edit_invalidates_a_previously_reused_pass(self) -> None:
        verify, _ = self.private_scripts()
        _ = self.enable_cache()
        with mock.patch.object(lint_support, "VERIFY", verify):
            _ = self.verify("lint", "sample")
            _ = self.verify("lint", "sample")
            self.assertEqual(self.calls("clippy"), [])
            # LintKeyInputTests checks that the tree key reads each lint script. This complete run checks that
            # an edit to one of them changes the key and stops the reuse of the cached pass.
            with verify.open("a") as output:
                _ = output.write("\n# cache input changed\n")
            _ = self.verify("lint", "sample")
            assert_clippy_calls(self, fix_passes=0)


class LintKeyInputTests(unittest.TestCase):
    def test_the_lint_tree_key_reads_verify_invoke_prebuild_dev_shell_fix_return_and_the_lint_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "verify.sh"
            config = root / "lint.conf"
            _ = script.write_text(shell_functions(VERIFY, "lint_code_files", "tree_key") + "\n" + r'''
verify_helper() { printf '%s\0' "$@"; }
CMD=lint ARGS=(sample) FILTER_RUN=0 CACHE_DIR=cache VERIFY_USER_ENVIRONMENT=()
TREE_WATCH_SCRIPT=tree_watch.py FIX_RETURN_SCRIPT=fix_return.py
BUILD_HELPER_ROOT=$HOME/.claude/scripts
tree_key --with-tree-content
''')
            result = subprocess.run(["bash", "-e", str(script)], cwd=root, text=True, capture_output=True,
                                    env={**verify_test_environment(), "HOME": str(root), "CONF_DIR": str(config.parent)},
                                    timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        words = result.stdout.split("\0")[:-1]
        separator = words.index("--")
        self.assertEqual(words[:2], ["--stdin", "tree_watch.py"])
        self.assertEqual(words[separator - 6:separator],
                         [str(script), str(root / ".claude/scripts/lint/invoke.sh"),
                          str(root / ".claude/scripts/lint/prebuild.py"), str(root / ".claude/scripts/lib/dev_shell.py"),
                          "fix_return.py", str(config)])
        self.assertEqual(words[separator + 1:], ["lint"])

if __name__ == "__main__":
    _ = unittest.main()

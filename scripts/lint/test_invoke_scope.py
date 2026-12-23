#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Build-step admission and behavior inside each step's systemd scope."""

from __future__ import annotations

import errno
import os
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from dataclasses import dataclass
from typing import cast
from unittest.mock import patch
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.nix_env_test_support import NixFixture
from scripts.lint.memory_test_support import config_environment, memory_gate_shell_environment, write_config_fixture
from scripts.lib import test_hang_guard
from scripts.build_queue import step_unit

from scripts.buildlog.cgroup_test_support import write_cgroup
from scripts.buildlog.test_memory_window import write_lint_config


INVOKE = Path(__file__).with_name("invoke.sh")
LINT_CONFIG_READER = INVOKE.with_name("lint_config.sh")
OOM_SCORE_ADJ = "/proc/self/oom_score_adj"
UNIT_STEP_LIMIT_SECS = 30
COPY_LEASE_DESCRIPTOR_VARIABLES = (
    "COPIES_COMMAND_LEASE_FDS",
    "COPIES_MIRROR_LEASE_FDS",
    "DOC_COPY_LEASE_FD",
    "NUMBERED_COPY_LOCK_FD",
    "COPIES_STEP_SOURCE_LOCK_FD",
)


def invoke_test_environment() -> dict[str, str]:
    """Omit the parent reservation and lease numbers because the fixture opens its own descriptors."""
    return {name: value for name, value in memory_gate_shell_environment().items()
            if name not in COPY_LEASE_DESCRIPTOR_VARIABLES}


class VerifyTemporaryParentTests(NixFixture):
    def test_verify_creates_missing_tmpdir_before_environment_loading(self) -> None:
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "build_folders.conf",
            "patterns.legacy-stable={purpose}\n")
        _ = (self.work / "Cargo.toml").write_text("[workspace]\n")
        missing = self.root / "session with spaces" / "tmp"
        _ = self.envrc(self.work)
        self.env.update({"TMPDIR": str(missing), **interpreter_cache_environment(self.root / "cache")})
        self.script(self.bin / "direnv", '''import os, sys
from pathlib import Path
if sys.argv[1] == "allow":
    raise SystemExit(0)
Path(os.environ["TMPDIR"], "environment-probe").write_text("environment loaded")
print("environment probe complete", file=sys.stderr)
raise SystemExit(7)
''')
        verify = INVOKE.parent.parent / "direct/verify.sh"
        result = subprocess.run(["bash", str(verify), "check", "sample"], cwd=self.work,
                                env=self.env, text=True, capture_output=True,
                                timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((missing / "environment-probe").read_text(), "environment loaded")
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, f"nix_env: {self.work}: environment probe complete\n")


@dataclass(frozen=True)
class SamplerFiles:
    scope: Path
    scope_path: Path
    maximum: Path


def sampler_files(root: Path) -> SamplerFiles:
    scope = root / "scope"
    scope.mkdir()
    scope_path = root / "scope-path"
    _ = scope_path.write_text(str(scope) + "\n")
    return SamplerFiles(scope, scope_path, root / "step.max")


def sampler_command() -> str:
    """Read the actual sampler body once for deterministic shell fixtures."""
    body = INVOKE.read_text().split("buildlog_sample_anon() {", 1)[1].split("\n}\n", 1)[0]
    return "buildlog_sample_anon() {" + body + "\n}\n"


def configured_scope_command(root: Path, config: Path, *,
                             reader: Path = LINT_CONFIG_READER) -> str:
    result = BuildAdmissionTests(methodName="runTest").run_invoke(
        root, 'printf "%s" "$BUILDLOG_SCOPE_SH"', [], environment={
            "LINT_CONFIG_READER": str(reader),
            "CONF_DIR": str(config.parent),
        },
    )
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


def scope_command() -> str:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        return configured_scope_command(root, write_lint_config(root, 500))


def python_spy(root: Path) -> None:
    tool = root / ".claude/scripts/lib/py"
    tool.parent.mkdir(parents=True)
    _ = tool.write_text("\n".join([
        "#!/bin/sh", 'echo python >> "$HOME/python-called"', "exit 93", "",
    ]))
    tool.chmod(0o755)


def require_score_below_500(test: unittest.TestCase) -> None:
    if not Path(OOM_SCORE_ADJ).exists():
        test.skipTest(f"{OOM_SCORE_ADJ} is unavailable")
    if int(Path(OOM_SCORE_ADJ).read_text(encoding="utf-8")) >= 500:
        test.skipTest("this process already runs at oom_score_adj 500 or more, so a 500 in the step proves nothing")


def setUpModule() -> None:
    cache_home = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="invoke-cache-")))
    _ = cast(object, unittest.enterModuleContext(patch.dict(
        os.environ, interpreter_cache_environment(cache_home))))


class BuildOomScoreAdjReaderTests(unittest.TestCase):
    python_reader: list[str] = [
        str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", "from scripts.lib import conf; "
        + 'print(conf.read("lint").whole("build_oom_score_adj"))',
    ]

    def read_config(self, config: Path, command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, capture_output=True, text=True, check=False,
            env={**os.environ, "HOME": str(config.parent), "CONF_DIR": str(config.parent),
                 "PYTHONPATH": str(INVOKE.resolve().parents[1] / "lib/python_startup")},
            timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
        )

    def assert_readers(self, config: Path, expected: int, *, warns: bool, python: bool = False) -> None:
        readers = (
            ("shell", ["bash", "-c", 'set -euo pipefail; source "$1"; '
                       + 'lint_config_build_oom_score_adj adjustment; printf "%s\\n" "$adjustment"',
                       "config-reader-test", str(LINT_CONFIG_READER)]),
            *(((("python", self.python_reader),) if python else ())),
        )
        for reader, command in readers:
            with self.subTest(reader=reader):
                result = self.read_config(config, command)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, f"{expected}\n")
                if warns:
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertTrue(result.stderr.startswith(f"warning: {config}: build_oom_score_adj="))
                    self.assertIn("is invalid", result.stderr)
                    self.assertIn("expected integer -1000..1000", result.stderr)
                    self.assertTrue(result.stderr.endswith("using 500\n"))
                else:
                    self.assertEqual(result.stderr, "")

    def test_absent_file_uses_default_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assert_readers(Path(directory) / "lint.conf", 500, warns=False)

    def test_shell_reads_and_writes_the_selected_lint_file(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = root / "fixture/lint.conf"
        live = root / ".claude/config/lint.conf"
        _ = write_config_fixture(fixture, "mend=on\n")
        _ = write_config_fixture(live, "mend=off\n")
        command = (
            'source "$1"; lint_config_enabled mend; _lint_config_set mend off; '
            'unset CONF_DIR; if lint_config_enabled mend; then exit 1; fi; _lint_config_set mend on'
        )
        result = subprocess.run(["bash", "-euc", command, "lint-config-test", str(LINT_CONFIG_READER)],
                                env={**os.environ, "HOME": str(root), "CONF_DIR": str(fixture.parent),
                                     "LINT_CONFIG_FORCE": "0"},
                                capture_output=True, text=True, check=False, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("mend=off\n", fixture.read_text())
        self.assertIn("mend=on\n", live.read_text())

    def test_absent_key_uses_default_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = write_lint_config(Path(directory), 650, include_adjustment=False)
            reads = Path(directory) / "config-reads"
            _ = reads.write_text("")
            with patch.dict(os.environ, {"CONF_READ_LOG": str(reads)}):
                self.assert_readers(config, 500, warns=False)
            self.assertEqual(reads.read_text().splitlines(), [config.stem])

    def test_python_reader_recovers_committed_values_and_refuses_without_history(self) -> None:
        from scripts.lint.memory_test_support import commit_config_fixture

        for damage in ("missing file", "missing key", "bad encoding", "", "abc", "2000", "-1001"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as directory:
                config = write_lint_config(Path(directory), 650)
                _ = config.write_text("# whole: -1000..1000\nbuild_oom_score_adj=650\n")
                commit_config_fixture(config)
                if damage == "missing file":
                    config.unlink()
                elif damage == "missing key":
                    _ = config.write_text("other=1\n")
                elif damage == "bad encoding":
                    _ = config.write_bytes(b"\xff")
                else:
                    _ = config.write_text(f"# whole: -1000..1000\nbuild_oom_score_adj={damage}\n")
                result = self.read_config(config, self.python_reader)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "650\n")
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn(str(config), result.stderr)
                self.assertIn("build_oom_score_adj", result.stderr)
                # A fresh private folder has no revision to recover.
                empty = Path(directory) / "no-history/lint.conf"
                empty.parent.mkdir()
                _ = empty.write_text("# whole: -1000..1000\nbuild_oom_score_adj=bad\n")
                refused = self.read_config(empty, self.python_reader)
                # This folder is still under the fixture repo; the file itself has no history.
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Unusable", refused.stderr)

    def test_present_invalid_value_warns_once_and_uses_default(self) -> None:
        for value in ("", " # comment", "abc", "2000", "-1001"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                config = write_lint_config(Path(directory), value)
                self.assert_readers(config, 500, warns=True)

    def test_valid_override_is_silent(self) -> None:
        for value in (650, -1000, 0, 1000):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                config = write_lint_config(Path(directory), value)
                self.assert_readers(config, value, warns=False, python=True)


class BuildScopeTests(unittest.TestCase):
    def run_scope(
        self, step: list[str], command: str | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "peak"
            return subprocess.run(
                [
                    "/bin/sh",
                    "-c",
                    'exec 3>&2; exec /bin/sh -c "$@"',
                    "scope-test",
                    command if command is not None else scope_command(),
                    str(marker),
                    *step,
                ],
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )

    def test_step_has_oom_score_adj_500(self) -> None:
        require_score_below_500(self)
        result = self.run_scope(["sh", "-c", f"cat {OOM_SCORE_ADJ}"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "500\n")

    def test_child_of_step_inherits_oom_score_adj_500(self) -> None:
        require_score_below_500(self)
        result = self.run_scope(["sh", "-c", f"sh -c 'cat {OOM_SCORE_ADJ}'"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "500\n")

    def test_configured_kill_level_reaches_the_scope_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            score = root / "oom-score-adj"
            command = configured_scope_command(root, write_lint_config(root, 650))
            result = self.run_scope(
                ["sh", "-c", 'cat "$1"', "step", str(score)],
                command.replace(OOM_SCORE_ADJ, str(score)),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "650\n")
            self.assertEqual(score.read_text(), "650\n")

    def test_legacy_reader_keeps_scope_kill_level_and_step_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reader = root / "legacy-reader.sh"
            _ = reader.write_text("lint_config_enabled() { return 0; }\n"
                                  + "lint_config_skip_notice() { :; }\n", encoding="utf-8")
            score = root / "oom-score-adj"
            command = configured_scope_command(root, write_lint_config(root, 650), reader=reader)
            result = self.run_scope(["sh", "-c", "exit 7"],
                                    command.replace(OOM_SCORE_ADJ, str(score)))
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertEqual(score.read_text(), "500\n")
            self.assertEqual(result.stderr, "")

    def test_step_exit_status_passes_through(self) -> None:
        result = self.run_scope(["sh", "-c", "exit 7"])
        self.assertEqual(result.returncode, 7)

    def test_scope_copies_counters_without_python_and_keeps_status_when_io_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = root / "scope"
            write_cgroup(scope, with_io=False)
            python_spy(root)
            command = scope_command().replace(
                '"/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)"', f'"{scope}"')
            result = self.run_scope(["/bin/sh", "-c", "exit 7"], command,
                                    {**os.environ, "HOME": str(root)})
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertFalse((root / "python-called").exists())
            self.assertFalse((scope / "io.stat").exists())

    def test_scope_writes_cgroup_sidecar_before_step(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = root / "fake-cgroup"
            scope.mkdir()
            _ = (scope / "memory.peak").write_text("123\n")
            _ = (scope / "memory.pressure").write_text("some avg10=0 total=0\n")
            marker = root / "peak"
            command = scope_command().replace(
                '"/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)"', f'"{scope}"'
            )
            result = subprocess.run(
                ["/bin/sh", "-c", 'exec 3>&2; exec /bin/sh -c "$@"',
                 "scope-test", command, str(marker), "sh", "-c",
                 'test -f "$1.cgroup" && cat "$1.cgroup" && printf "%s\\n" "$BUILDLOG_STEP_SCOPE"', "step", str(marker)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # The step names its scope, so a compiler that sccache runs is charged to it.
            self.assertEqual(result.stdout.splitlines(), [str(scope), str(scope)])
            self.assertEqual((root / "peak.cgroup").read_text().strip(), str(scope))

    def test_failed_score_write_is_silent_and_step_runs_under_exported_errexit(self) -> None:
        readonly_score = Path("/proc/self/status")
        if not readonly_score.exists():
            self.skipTest(f"{readonly_score} is unavailable")
        command = scope_command()
        self.assertIn(OOM_SCORE_ADJ, command)
        result = self.run_scope(
            ["sh", "-c", "printf 'ran\\n'"],
            command.replace(OOM_SCORE_ADJ, str(readonly_score)),
            {**os.environ, "SHELLOPTS": "errexit"},
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "ran\n")
        self.assertEqual(result.stderr, "")

    def test_sampler_records_near_peak_use_with_rate_limit_and_atomic_replace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = sampler_files(root)
            scope, sidecar, maximum = files.scope, files.scope_path, files.maximum
            near_peak = root / "step.wave"
            _ = near_peak.write_text("900\n")
            program = sampler_command() + '''
times=(1000 1059 1060 1120 1121 1122 1182 1183)
values=(100 50 50 49 50 200 99 100)
index=0
date() { printf "%s\\n" "${times[index]}"; }
buildlog_wait_sample_tick() {
    printf "%s:%s\\n" "$(cat "$maximum_path")" "$(cat "$near_peak_path")"
    index=$((index + 1))
    (( index < ${#times[@]} )) || exit 0
    printf "anon %s\\nshmem 0\\n" "${values[index]}" > "$scope_path/memory.stat"
}
maximum_path=$2
near_peak_path=${2%.max}.wave
scope_path=$3
printf "anon %s\\nshmem 0\\n" "${values[index]}" > "$scope_path/memory.stat"
buildlog_sample_anon "$1" "$2" "$$"
'''
            with near_peak.open() as old_snapshot:
                result = subprocess.run(["bash", "-c", program, "sampler-test", str(sidecar),
                                         str(maximum), str(scope)], capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    "100:100 1000", "100:100 1000", "100:100 1060", "100:100 1060", "100:100 1121",
                    "200:200 1122", "200:200 1122", "200:200 1183"])
                self.assertEqual(old_snapshot.read(), "900\n")

    def test_sampler_keeps_new_peak_when_wave_publish_and_cleanup_fail(self) -> None:
        for fail_first_peak in (False, True):
            with self.subTest(fail_first_peak=fail_first_peak), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                files = sampler_files(root)
                scope, sidecar, maximum = files.scope, files.scope_path, files.maximum
                _ = maximum.write_text("100\n")
                _ = maximum.with_suffix(".wave").write_text("100 1\n")
                program = "set -e\n" + sampler_command() + r'''
values=(100 200 200 0)
index=0
date() { if (( index == 0 )); then printf '1\n'; else printf '3000\n'; fi; }
mv() {
    if [[ "$3" == *.wave && "$index" != 0 ]]; then return 1; fi
    if [[ "$3" == *.max && "$index" == 1 && "$fail_first_peak" == 1 ]]; then return 1; fi
    command mv "$@"
    if [[ "$index" == 2 ]]; then
        printf 'between:%s:%s\n' "$(cat "$maximum_path")" "$(cat "${maximum_path%.max}.wave")"
    fi
}
rm() { return 1; }
buildlog_wait_sample_tick() {
    printf '%s\n' "$(cat "$maximum_path")"
    index=$((index + 1))
    (( index < ${#values[@]} )) || exit 0
    printf 'anon %s\nshmem 0\n' "${values[index]}" > "$scope_path/memory.stat"
}
maximum_path=$2
scope_path=$3
fail_first_peak=$4
if [[ "$fail_first_peak" == 0 ]]; then values=(100 200 0); fi
printf 'anon 100\nshmem 0\n' > "$scope_path/memory.stat"
buildlog_sample_anon "$1" "$2" "$$"
'''
                result = subprocess.run(["bash", "-c", program, "sampler-test", str(sidecar),
                                         str(maximum), str(scope), str(int(fail_first_peak))],
                                        capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = (["100", "100", "between:200:100 1", "200", "200"] if fail_first_peak
                            else ["100", "200", "200"])
                self.assertEqual(result.stdout.splitlines(), expected)
                self.assertEqual(maximum.read_text(), "200\n")
                self.assertEqual(maximum.with_suffix(".wave").read_text(), "100 1\n")

    def test_sampler_exits_when_its_parent_shell_dies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shell: subprocess.Popen[str] = subprocess.Popen(
                ["bash", "-c", 'source "$1"; ' +
                 'coproc { buildlog_sample_anon "$2" "$3" "$4"; } >/dev/null; printf "%s\\n" "$!"; wait',
                 "sampler-test", str(INVOKE), str(root / "scope.cgroup"), str(root / "maximum"), str(os.getpid())],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                env={**invoke_test_environment(),
                     "BUILD_HOLD_DIR": str(root / "holders"),
                     "BUILD_HOLD_RELEASE_DIR": str(root / "release"),
                     "STAFF_FILE": str(root / "staff.json"),
                     "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
                     "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
                     "MAC_TEST_STATE_DIR": str(root / "mac-state"), "HOME": directory, "LINT_CONFIG_READER": str(root / "missing-config")},
            )
            sampler_pid = 0
            try:
                assert shell.stdout is not None
                sampler_pid = int(cast(str, shell.stdout.readline()).strip())
                os.kill(shell.pid, signal.SIGKILL)
                _ = shell.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
                while time.monotonic() < deadline and self.process_running(sampler_pid):
                    time.sleep(0.05)
                self.assertFalse(self.process_running(sampler_pid), "sampler survived its parent shell")
            finally:
                if shell.poll() is None:
                    shell.kill()
                    _ = shell.wait(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                if sampler_pid and self.process_running(sampler_pid):
                    with suppress(ProcessLookupError):
                        os.kill(sampler_pid, signal.SIGKILL)
                if shell.stdout is not None:
                    shell.stdout.close()

    @staticmethod
    def process_running(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:
            # The parent's wait shows a reaped process as X before its /proc entry goes (L2912).
            return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] not in ("Z", "X")
        except (FileNotFoundError, ProcessLookupError):
            # With procfs, a missing stat file means that the process was reaped after the signal check.
            return not Path("/proc/self/stat").exists()

    def test_unreserved_scoped_step_removes_cgroup_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = root / "fake-cgroup"
            scope.mkdir()
            _ = (scope / "memory.peak").write_text("123\n")
            _ = (scope / "memory.pressure").write_text("some avg10=0 total=0\n")
            command = scope_command().replace(
                '"/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)"', f'"{scope}"'
            )
            shell = (
                'source "$1"; BUILDLOG_SCOPE_SH=$2; '
                'buildlog_begin() { BUILDLOG_PEAK="$TMPDIR/buildlog.test.peak"; BUILDLOG_START=""; }; '
                'sweep_after_step() { :; }; '
                'systemd-run() { while [[ "$1" != -- ]]; do shift; done; shift; "$@"; }; '
                'run_once sh -c \'test -f "$1.cgroup"\' step "$TMPDIR/buildlog.test.peak" "$TMPDIR/sweep.py"'
            )
            result = subprocess.run(
                ["bash", "-c", shell, "sidecar-test", str(INVOKE), command],
                capture_output=True, text=True, check=False,
                env={**invoke_test_environment(),
                     "BUILD_HOLD_DIR": str(root / "holders"),
                     "BUILD_HOLD_RELEASE_DIR": str(root / "release"),
                     "STAFF_FILE": str(root / "staff.json"),
                     "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
                     "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
                     "MAC_TEST_STATE_DIR": str(root / "mac-state"), "HOME": directory, "TMPDIR": directory,
                     "LINT_CONFIG_READER": str(root / "missing-config")},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(list(root.glob("*.peak.cgroup")), [])


    def test_a_step_with_a_unit_runs_as_that_transient_unit(self) -> None:
        # List 2681: the queue reads the status of a lint step from this unit, not from the caller.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shell = (
                'BUILDLOG_UNIT_SH=wrapper; BUILDLOG_PEAK="$TMPDIR/step.peak"; '
                'BUILDLOG_STEP_UNIT=build-step-fixture.service; export STEP_FIXTURE_VALUE=imported; '
                # The bash of nix develop has no compgen; an exported function is no variable.
                'enable -n compgen; step_fixture_function() { :; }; export -f step_fixture_function; '
                'systemd-run() { printf "%s\\n" "$@" > "$TMPDIR/unit-argv"; '
                'while [[ "$1" != -- ]]; do shift; done; shift 5; : > "$BUILDLOG_PEAK"; "$@" || true; return 1; }; '
                'systemctl() { printf "%s\\n" "$*" > "$TMPDIR/systemctl-argv"; printf "ExecMainCode=1\\nExecMainStatus=7\\n"; }; '
                'buildlog_exec sh -c \'exit 7\''
            )
            result = BuildAdmissionTests(methodName="runTest").run_invoke(root, shell, [])
            self.assertEqual(result.returncode, 7, "the step status comes from the unit, not from systemd-run: "
                             + result.stdout + result.stderr)
            self.assertEqual((root / "systemctl-argv").read_text(),
                             "--user show -p ExecMainCode -p ExecMainStatus -- build-step-fixture.service\n")
            argv = (root / "unit-argv").read_text().splitlines()
            options, command = argv[:argv.index("--")], argv[argv.index("--") + 1:]
            for option in ("--user", "--pipe", "--wait", "--unit=build-step-fixture.service",
                           'ExecStopPost=/bin/sh -c "exit 1"'):
                self.assertIn(option, options)
            self.assertNotIn("RemainAfterExit=yes", options, "an active ended unit keeps systemd-run --wait waiting")
            imports = {options[index + 1] for index, option in enumerate(options) if option == "-E"}
            self.assertNotIn("compgen", result.stderr)
            self.assertLessEqual({"STEP_FIXTURE_VALUE", "PATH"}, imports, "the unit takes the caller's environment")
            self.assertFalse([name for name in imports if name.startswith("BASH_FUNC_")], imports)
            self.assertEqual(command, ["/bin/sh", "-c", "wrapper", str(root / "step.peak"), "sh", "-c", "exit 7"])

    @unittest.skipUnless(Path(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent"), "systemd/private").is_socket()
                         and shutil.which("systemd-run") and shutil.which("busctl"), "needs a systemd user manager")
    def test_a_lint_step_unit_returns_after_its_step_exits_and_keeps_its_status(self) -> None:
        # builds 12-12 line stop: with RemainAfterExit=yes a step that exited 0 kept systemd-run --wait waiting.
        # The last step proves that an exported value reaches the unit from a bash with no compgen.
        imported = ("sh", "-c", 'test "$STEP_FIXTURE_VALUE" = imported || exit 9')
        for step, status in ((("true",), 0), (("sh", "-c", "exit 7"), 7), (imported, 0)):
            unit = f"build-step-test-{uuid.uuid4().hex}.service"
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                shell = (f'enable -n compgen; export STEP_FIXTURE_VALUE=imported; '
                         f'BUILDLOG_PEAK="$TMPDIR/step.peak"; BUILDLOG_STEP_UNIT={unit}; '
                         f'buildlog_exec_unit {shlex.join(step)} && echo "status=0" || echo "status=$?"')
                try:
                    started = time.monotonic()
                    result = BuildAdmissionTests(methodName="runTest").run_invoke(
                        Path(directory), shell, [], environment={"DETACHED_RUN_SLICE": "build-step-test.slice"})
                    self.assertLess(time.monotonic() - started, UNIT_STEP_LIMIT_SECS)
                    self.assertIn(f"status={status}", result.stdout, result.stdout + result.stderr)
                    reading = step_unit.read(unit)
                    self.assertIsInstance(reading, step_unit.UnitExit, "the queue reads the ended unit")
                    self.assertEqual(cast(step_unit.UnitExit, reading).status, status)
                    self.assertTrue(step_unit.ran_command(cast(step_unit.UnitExit, reading), step))
                finally:
                    step_unit.remove(unit)


@dataclass(frozen=True)
class SweepRun:
    events: str
    journal: str


SWEEP_EVENTS = "started\nfinished\n"
JOURNAL_WRITER = """#!/bin/sh
printf '%s\\n' "$*" > "$SWEEP_TEST_JOURNAL.part"
cat >> "$SWEEP_TEST_JOURNAL.part"
mv "$SWEEP_TEST_JOURNAL.part" "$SWEEP_TEST_JOURNAL"
"""
# A systemd-cat that cannot reach the journal: it closes its input and fails.
JOURNAL_REFUSED = """#!/bin/sh
exec 0<&-
: > "$SWEEP_TEST_JOURNAL.closed"
exit 1
"""
SWEEP_STAND_IN = ('invoke_sweep() { printf "started\\n" >&"$SWEEP_TEST_FD"; read -r _ < "$SWEEP_TEST_RELEASE"; '
                  'printf "lint sweep: the floor took 1.0 GiB from /t/target\\n"; '
                  'printf "finished\\n" >&"$SWEEP_TEST_FD"; }')


class SweepStartupTests(unittest.TestCase):
    def test_background_sweep_closes_planning_and_validation_leases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            (runtime / "lint-sweep").mkdir(parents=True)
            configuration = config_environment(root / "config")
            ready = root / "ready"
            os.mkfifo(ready)
            read_fd = os.open(ready, os.O_RDWR)
            self.addCleanup(os.close, read_fd)
            command = """
source "$1"
planning_fd=$2
validation_fd=$3
[[ /dev/fd/$planning_fd -ef planning && /dev/fd/$validation_fd -ef validation ]] || exit 3
NUMBERED_COPY_LOCK_FD=$validation_fd
invoke_sweep() {
    if [[ /dev/fd/$planning_fd -ef planning || /dev/fd/$validation_fd -ef validation ]]; then
        printf 'inherited\n' > ready
    else
        printf 'closed\n' > ready
    fi
}
sweep_after_step test-step
"""
            with ((root / "planning").open("w") as planning, (root / "validation").open("w") as validation,
                  patch.dict(os.environ, {**invoke_test_environment(), **configuration, "HOME": directory, "TMPDIR": directory,
                                         "XDG_RUNTIME_DIR": str(runtime), "BUILD_HOLD_DIR": str(root / "hold"),
                                         "LINT_INVOKE_SOURCED": "", "LINT_SKIP_SWEEP": ""}, clear=True)):
                leases = (planning.fileno(), validation.fileno())
                environment = {**os.environ, "COPIES_COMMAND_LEASE_FDS": ",".join(map(str, leases))}
                result = subprocess.run(("bash", "-c", command, "sweep-test", str(INVOKE), *map(str, leases)),
                                        cwd=root, capture_output=True, text=True, check=False,
                                        pass_fds=leases, env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            readable, _, _ = select.select([read_fd], [], [], test_hang_guard.TEST_HANG_GUARD_SECS)
            self.assertTrue(readable, "the sweep did not report its descriptors")
            self.assertEqual(os.read(read_fd, 4096), b"closed\n")

    def sweep_run(self, switch: str, systemd_cat: str = JOURNAL_WRITER, *,
                  stale_lease_variables: tuple[str, ...] = ()) -> SweepRun:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "bin"
            tools.mkdir()
            journal = root / "journal.txt"
            tool = tools / "systemd-cat"
            _ = tool.write_text(systemd_cat)
            tool.chmod(0o755)
            release = root / "release"
            os.mkfifo(release)
            configuration = root / "config"
            environment = config_environment(configuration)
            _ = write_config_fixture(configuration / "build_folders.conf", "patterns.legacy-stable={purpose}\n")
            reader, writer = os.pipe()
            with patch.dict(os.environ, dict.fromkeys(stale_lease_variables, str(writer))):
                caller_environment = invoke_test_environment()
            process = subprocess.Popen(
                ["bash", "-c", 'source "$1"; exec 74>&2; VERIFY_EXIT_STDERR_FD=74; '
                 + SWEEP_STAND_IN + "; sweep_after_step test-step", "sweep-test", str(INVOKE)],
                cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                pass_fds=(writer,),
                env={**caller_environment, **environment, "HOME": directory, "TMPDIR": directory,
                     "BUILD_HOLD_DIR": str(root / "holders"),
                     "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                     "XDG_RUNTIME_DIR": str(root / "runtime"), "LINT_INVOKE_SOURCED": "",
                     "LINT_CONFIG_READER": str(root / "missing-config"), "LINT_SKIP_SWEEP": switch,
                     "SWEEP_TEST_FD": str(writer), "SWEEP_TEST_RELEASE": str(release),
                     "SWEEP_TEST_JOURNAL": str(journal)},
            )
            os.close(writer)
            release_writer: int | None = None
            try:
                # The step returns and its output closes while the sweep still waits.
                output, errors = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                self.assertEqual(process.returncode, 0, output + errors)
                self.assertFalse(journal.exists(), "the sweep ended before its release")
                deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
                if systemd_cat == JOURNAL_REFUSED and switch != "1":
                    closed = Path(f"{journal}.closed")
                    while not closed.exists():
                        self.assertLess(time.monotonic(), deadline, "systemd-cat stand-in did not start")
                        time.sleep(0.01)
                # A read-write open does not wait for the reader; the line waits in the FIFO.
                release_writer = os.open(release, os.O_RDWR)
                _ = os.write(release_writer, b"go\n")
                events = self.read_until_closed(reader, deadline)
                if switch == "1":
                    self.assertFalse((root / "runtime" / "lint-sweep").exists())
                # systemd-cat inherits the events pipe, so it has ended with the pipe.
                return SweepRun(events.decode(), journal.read_text() if journal.exists() else "")
            finally:
                if release_writer is not None:
                    os.close(release_writer)
                if process.poll() is None:
                    process.kill()
                    _ = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
                os.close(reader)

    def read_until_closed(self, reader: int, deadline: float) -> bytes:
        """Read the pipe until every writer closes it, or fail at the deadline."""
        data = b""
        while True:
            ready, _, _ = select.select([reader], [], [], max(0, deadline - time.monotonic()))
            self.assertTrue(ready, "the sweep still holds its pipe")
            chunk = os.read(reader, 4096)
            if not chunk:
                return data
            data += chunk

    def forced_sweep_launches(self, state: str) -> str:
        """Run a forced step, as verify.sh doc runs it, and return the commands its sweep starts.

        The step carries the force both exported and as a call prefix, so the sweep sees both layers.
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            (runtime / "lint-sweep").mkdir(parents=True)
            tools = root / "bin"
            tools.mkdir()
            tool = tools / "systemd-cat"
            _ = tool.write_text("#!/bin/sh\nexec cat >/dev/null\n")
            tool.chmod(0o755)
            lint_config = root / "config/lint.conf"
            _ = write_config_fixture(lint_config, f"sweep={state}\n")
            reader, writer = os.pipe()
            try:
                command = ('source "$1"; run_once() { printf "%s\\n" "${2##*/}" >&"$SWEEP_TEST_FD"; }; '
                           "LINT_CONFIG_FORCE=1 sweep_after_step test-step")
                result = subprocess.run(
                    ("bash", "-c", command, "sweep-test", str(INVOKE)), cwd=root, capture_output=True,
                    text=True, check=False, pass_fds=(writer,), timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
                    env={**invoke_test_environment(), **config_environment(root / "config"), "HOME": directory,
                         "TMPDIR": directory, "XDG_RUNTIME_DIR": str(runtime), "BUILD_HOLD_DIR": str(root / "hold"),
                         "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "LINT_INVOKE_SOURCED": "",
                         "LINT_SKIP_SWEEP": "", "LINT_CONFIG_FORCE": "1",
                         "SWEEP_TEST_FD": str(writer)})
                os.close(writer)
                writer = -1
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                deadline = time.monotonic() + test_hang_guard.TEST_HANG_GUARD_SECS
                return self.read_until_closed(reader, deadline).decode()
            finally:
                if writer >= 0:
                    os.close(writer)
                os.close(reader)

    def test_forced_step_starts_no_sweep_when_sweep_is_off(self) -> None:
        self.assertEqual(self.forced_sweep_launches("off"), "")

    def test_forced_step_starts_the_sweep_when_sweep_is_on(self) -> None:
        self.assertEqual(self.forced_sweep_launches("on"), "sweep.py\n")

    def test_offload_switch_starts_no_detached_sweep(self) -> None:
        self.assertEqual(self.sweep_run("1"), SweepRun("", ""))

    def assert_sweep_runs(self, switch: str, check: Callable[[SweepRun], None],
                          systemd_cat: str = JOURNAL_WRITER) -> None:
        check(self.sweep_run(switch, systemd_cat))
        for variable in COPY_LEASE_DESCRIPTOR_VARIABLES:
            with self.subTest(stale_lease_variable=variable):
                run = self.sweep_run(switch, systemd_cat, stale_lease_variables=(variable,))
                check(run)

    def test_without_offload_switch_the_detached_sweep_still_starts(self) -> None:
        self.assert_sweep_runs("", lambda run: self.assertEqual(run.events, SWEEP_EVENTS))

    def test_switch_set_to_zero_keeps_detached_sweep_enabled(self) -> None:
        self.assert_sweep_runs("0", lambda run: self.assertEqual(run.events, SWEEP_EVENTS))

    def test_detached_sweep_lines_reach_the_journal(self) -> None:
        journal = "-t lint-sweep\nlint sweep: the floor took 1.0 GiB from /t/target\n"
        self.assert_sweep_runs("", lambda run: self.assertEqual(run, SweepRun(SWEEP_EVENTS, journal)))

    def test_sweep_finishes_when_the_journal_refuses_its_lines(self) -> None:
        self.assert_sweep_runs("", lambda run: self.assertEqual(run, SweepRun(SWEEP_EVENTS, "")), JOURNAL_REFUSED)


class BuildAdmissionTests(unittest.TestCase):
    def clippy_capture(self, root: Path, command: str, config_text: str, *,
                       pool: str = "cargo-pool") -> subprocess.CompletedProcess[str]:
        cargo = root / "cargo"
        _ = cargo.write_text('''#!/bin/sh
printf '%s\\n' "$@" > "$TMPDIR/cargo-argv"
printf '%s\\n' "${CARGO_MAKEFLAGS-absent}" "${MAKEFLAGS-absent}" "${MFLAGS-absent}" > "$TMPDIR/cargo-pool"
printf '%s' "${MOLD_JOBS-absent}" > "$TMPDIR/mold-jobs"
''')
        cargo.chmod(0o755)
        config = root / "lint.conf"
        _ = config.write_text("clippy=on\ndoc=on\n[clippy]\n" + config_text)
        shell = '''
buildlog_step_compiles() { return 1; }
buildlog_begin() { BUILDLOG_START="" BUILDLOG_PEAK=""; }
buildlog_exec() { "$@"; }
buildlog_end() { shift 3; printf '%s\\n' "$@" > "$TMPDIR/recorded-argv"; }
sweep_after_step() { :; }
"$@" --workspace --all-targets --all-features --keep-going -- -W clippy::pedantic
'''
        return self.run_invoke(root, shell, [command], environment={
            "PATH": str(root) + os.pathsep + os.environ["PATH"],
            "LINT_CONFIG_READER": str(LINT_CONFIG_READER), "CONF_DIR": str(config.parent),
            "LINT_INVOKE_SOURCED": "", "BUILDLOG_MEM_RESERVATION": "",
            "CARGO_MAKEFLAGS": pool, "MOLD_JOBS": "4", "MAKEFLAGS": "make-pool", "MFLAGS": "m-pool",
        })

    def test_only_a_run_in_a_shared_pool_links_one_program_at_a_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pool, jobs in (("--jobserver-auth=fifo:" + str(root / "pool"), "1"), ("--jobserver-auth=3,4", "absent")):
                with self.subTest(pool=pool):
                    # A child process reads the value, as mold does.
                    result = self.run_invoke(root, "\"$BASH\" -c 'printf %s \"${MOLD_JOBS-absent}\"'", [], environment={
                        "LINT_CONFIG_READER": str(LINT_CONFIG_READER), "LINT_INVOKE_SOURCED": "",
                        "CARGO_MAKEFLAGS": pool})
                    self.assertEqual((result.returncode, result.stdout), (0, jobs), result.stderr)

    def test_clippy_fix_uses_configured_jobs_and_plain_clippy_keeps_the_pool(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scope = ["--workspace", "--all-targets", "--all-features", "--keep-going"]
            lints = ["--", "-D", "warnings", "-W", "clippy::pedantic"]
            for jobs in (3, 5):
                with self.subTest(jobs=jobs):
                    result = self.clippy_capture(root, "invoke_clippy_fix", f"clippy_fix_jobs={jobs}\n")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stderr, "")
                    arguments = (root / "cargo-argv").read_text().splitlines()
                    jobs_index = arguments.index("--jobs")
                    self.assertEqual(arguments[jobs_index + 1], str(jobs))
                    del arguments[jobs_index:jobs_index + 2]
                    self.assertEqual(arguments, ["clippy", "--fix", "--allow-dirty",
                                                 "--allow-staged", "--allow-no-vcs", *scope, *lints])
                    self.assertEqual((root / "cargo-pool").read_text().splitlines(), ["absent"] * 3)
                    self.assertIn("--fix", (root / "recorded-argv").read_text().splitlines())
            plain = self.clippy_capture(root, "invoke_clippy", "clippy_fix_jobs=5\n")
            self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
            self.assertEqual(plain.stderr, "")
            self.assertEqual((root / "cargo-argv").read_text().splitlines(), ["clippy", *scope, *lints])
            self.assertEqual((root / "cargo-pool").read_text().splitlines(),
                             ["cargo-pool", "make-pool", "m-pool"])
            for command, verb in (("invoke_clippy_fix", "clippy"), ("invoke_doc", "doc")):
                with self.subTest(command=command):
                    result = self.clippy_capture(root, command, "", pool=f"--jobserver-auth=fifo:{root}/pool")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual((root / "cargo-argv").read_text().splitlines()[0], verb)
                    self.assertEqual((root / "cargo-pool").read_text().splitlines(), ["absent"] * 3)
                    self.assertEqual((root / "mold-jobs").read_text(), "1")

    def test_clippy_fix_warns_once_for_invalid_jobs_and_uses_eight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.clippy_capture(root, "invoke_clippy_fix", "clippy_fix_jobs=bad\n")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn("clippy_fix_jobs=bad", result.stderr)
            self.assertIn("using 8", result.stderr)
            arguments = (root / "cargo-argv").read_text().splitlines()
            self.assertEqual(arguments[arguments.index("--jobs") + 1], "8")
            self.assertEqual((root / "cargo-pool").read_text().splitlines(), ["absent"] * 3)

    def test_clippy_fix_uses_eight_jobs_when_the_key_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.clippy_capture(root, "invoke_clippy_fix", "")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stderr, "")
            arguments = (root / "cargo-argv").read_text().splitlines()
            self.assertEqual(arguments[arguments.index("--jobs") + 1], "8")
            self.assertEqual((root / "cargo-pool").read_text().splitlines(), ["absent"] * 3)

    def run_invoke(
        self, root: Path, shell: str, arguments: list[str], *,
        environment: dict[str, str] | None = None, cwd: Path | None = None,
        terminal: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command = ["bash", "-c", 'set -euo pipefail; source "$1"; shift; ' + shell,
                   "admission-test", str(INVOKE), *arguments]
        isolated = {**invoke_test_environment(),
                 "HOME": str(root), "TMPDIR": str(root),
                 "BUILDLOG_DIR": str(root / "buildlog"),
                 "BUILD_HOLD_DIR": str(root / "holders"),
                 "BUILD_HOLD_RELEASE_DIR": str(root / "release"),
                 "STAFF_FILE": str(root / "staff.json"),
                 "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
                 "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
                 "MAC_TEST_STATE_DIR": str(root / "mac-state"),
                 "LINT_CONFIG_READER": str(root / "missing-config")}
        isolated.update(environment or {})
        if not terminal:
            return subprocess.run(command, capture_output=True, text=True, check=False,
                                  env=isolated, cwd=cwd, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        reader, writer = os.openpty()
        try:
            try:
                result = subprocess.run(command, stdout=writer, stderr=subprocess.PIPE,
                                        text=True, check=False, env=isolated, cwd=cwd,
                                        timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
            finally:
                os.close(writer)
            chunks: list[bytes] = []
            while True:
                try:
                    chunk = os.read(reader, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                chunks.append(chunk)
            return subprocess.CompletedProcess(command, result.returncode,
                                               b"".join(chunks).decode(), result.stderr)
        finally:
            os.close(reader)

    def test_terminal_and_tee_runs_capture_scope_after_command_before_release(self) -> None:
        shell = r'''
events="$TMPDIR/events"
buildlog_step_compiles() { return 1; }
buildlog_begin() {
    BUILDLOG_START="" BUILDLOG_PEAK="$TMPDIR/peak" BUILDLOG_MEM_RESERVATION=""
    printf '%s\n' "$TMPDIR/scope" > "$BUILDLOG_PEAK.cgroup"
}
buildlog_exec() {
    /bin/sh -c "$SCOPE_TEST_COMMAND" "$BUILDLOG_PEAK" sh -c \
        'echo command >> "$TMPDIR/events"; printf "usage_usec 99\n" > "$TMPDIR/scope/cpu.stat"; exit 7' 3>&2
}
buildlog_release_memory() {
    test "$(cat "$BUILDLOG_PEAK.cpu.stat")" = "usage_usec 99" || return 91
    test ! -s "$BUILDLOG_PEAK.io.stat" || return 92
    echo capture >> "$events"
    echo release >> "$events"
    rm -rf "$TMPDIR/scope"
}
buildlog_end() { echo "record $1" >> "$events"; }
sweep_after_step() { :; }
run_once fixture-step
'''
        for terminal in (False, True):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scope").mkdir()
                python_spy(root)
                translated = scope_command().replace(
                    '\"/sys/fs/cgroup$(sed -n "s/^0:://p" /proc/self/cgroup)\"', f'"{root / "scope"}"')
                result = self.run_invoke(root, shell, [], terminal=terminal,
                                         environment={"SCOPE_TEST_COMMAND": translated})
                self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
                self.assertEqual((root / "events").read_text().splitlines(),
                                 ["command", "capture", "release", "record 7"])
                self.assertFalse((root / "peak.cgroup").exists())
                self.assertFalse((root / "python-called").exists())
                self.assertEqual((root / "peak.cpu.stat").read_text(), "usage_usec 99\n")
                self.assertEqual((root / "peak.io.stat").read_text(), "")

    def test_linux_target_runs_without_natedev_admission_or_hold(self) -> None:
        shell = r'''
buildlog_begin() { BUILDLOG_START="" BUILDLOG_MEM_RESERVATION=""; }
buildlog_exec() { "$@"; }
buildlog_end() { :; }
sweep_after_step() { :; }
cargo() { printf 'target command ran\n'; }
buildlog_memory_python() { echo unexpected-admission >&2; return 93; }
run_once cargo check --workspace
'''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            holders = root / "holders"
            holders.mkdir()
            _ = (holders / "holder.json").write_text('{"holder":"natedev-owner"}')
            reader = root / "lint_config.sh"
            _ = reader.write_text("lint_config_enabled() { return 0; }\n")
            result = self.run_invoke(root, shell, [], environment={
                "LINT_CONFIG_READER": str(reader),
                "BUILDLOG_CALLER": "verify-linux", "BUILDLOG_CALL_ID": "remote-step",
                "BUILD_TARGETS_SCRIPT": "/nonexistent/build_targets.py", "OSTYPE": "linux-gnu",
            })
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("target command ran\n", result.stdout)
            self.assertEqual(result.stderr, "")
            self.assertFalse((root / "buildlog").exists())

    def test_taplo_does_not_compile_and_existing_command_classification_is_preserved(self) -> None:
        cases = [
            (["taplo", "fmt", "--check"], 1),
            (["cargo", "clippy", "--workspace", "--all-targets", "--all-features"], 0),
            (["env", "RUSTC_WRAPPER=", "cargo", "mend", "--workspace"], 0),
            (["cargo", "+nightly", "fmt", "--all", "--check"], 1),
            (["python3", "/tmp/sweep.py", "--check"], 1),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for arguments, expected_status in cases:
                with self.subTest(arguments=arguments):
                    result = self.run_invoke(Path(directory), 'buildlog_step_compiles "$@"', arguments)
                    self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)

    def test_taplo_skips_build_hold_and_memory_admission_but_records_its_status(self) -> None:
        shell = r'''
events="$TMPDIR/events"
build_hold_wait_local() { echo hold >> "$events"; }
buildlog_wait_for_memory() {
    echo memory >> "$events"
    BUILDLOG_MEM_WAIT_S=0 BUILDLOG_MEM_OUTCOME=Granted
}
build_hold_check_local() { return 0; }
buildlog_begin() {
    printf 'begin %s\n' "$*" >> "$events"
    BUILDLOG_START="" BUILDLOG_PEAK="" BUILDLOG_MEM_RESERVATION=""
    BUILDLOG_MEM_WAIT_S=0
}
buildlog_end() {
    local recorded_status=$1
    shift 3
    printf 'end %s %s\n' "$recorded_status" "$*" >> "$events"
}
buildlog_release_memory() { :; }
sweep_after_step() { :; }
step_status=$1
taplo() { printf 'checked Cargo.toml\n'; return "$step_status"; }
run_once taplo fmt --check
'''
        for status in (0, 1):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = self.run_invoke(root, shell, [str(status)])
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn("checked Cargo.toml", result.stdout)
                self.assertEqual(
                    (root / "events").read_text().splitlines(),
                    ["begin taplo fmt --check", f"end {status} taplo fmt --check"],
                )


if __name__ == "__main__":
    _ = unittest.main()

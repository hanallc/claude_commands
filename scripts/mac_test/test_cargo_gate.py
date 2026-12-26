"""Exercise the Mac gate with local programs and placement checks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import cast
from unittest import mock

from scripts.lib import process_supervisor
from scripts.lib.helper_tree_test_support import copy_helpers
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.shell_test_support import fixture_zsh_environment

from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


GATE = Path(__file__).with_name("cargo_gate") / "bin"
PROGRAM = '''import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ["GATE_TEST_ROOT"])
records = root / ".local/state/mac-gate/records"
with (root / "runs").open("a") as stream:
    stream.write(json.dumps({"argv":sys.argv[1:], "path":os.environ["PATH"],
        "record":os.environ.get("MAC_GATE_RECORD"), "report":os.environ.get("MAC_GATE_REPORT"),
        "records":[path.read_text() for path in records.iterdir()]}) + "\\n")
if sys.argv[1:2] == ["metadata"]:
    print('{"packages": [], "target_directory": "/target"}')
if sys.argv[1:] == ["child"]:
    raise SystemExit(subprocess.call([os.environ["GATE_TEST_BIN"] + "/rustc", "quoted value"]))
raise SystemExit(int(os.environ.get("REAL_STATUS", "0")))
'''
CHECK = '''import os, sys, time
from pathlib import Path
root = Path(os.environ["GATE_TEST_ROOT"])
saved = root / "mode"
mode = saved.read_text().strip() if saved.exists() else os.environ.get("CHECK_MODE", "current")
with (root / "checks").open("a") as stream:
    stream.write(mode + "\\n")
if mode.startswith("status-"):
    print("ssh: connect to host natedev port 22: Operation timed out", file=sys.stderr)
    raise SystemExit(int(mode.removeprefix("status-")))
if mode == "slow":
    time.sleep(10)
if mode == "race":
    for answer in (root / ".local/state/mac-gate").glob("answer-*"):
        if not answer.name.endswith((".timeout", ".errors")):
            answer.with_name(answer.name + ".timeout").write_text("timeout")
if mode == "broken":
    print("not a tab record")
elif mode in ("unreachable", "service-refusal", "silent-failure"):
    if mode == "unreachable":
        print("\\t".join(("unreachable", "-", "-", "-", "-", "-")))
        print("admission service unavailable: no socket", file=sys.stderr)
    elif mode == "service-refusal":
        print("admission service unavailable: invalid placement status answer", file=sys.stderr)
    raise SystemExit(2)
else:
    state, target, reason, status = {
        "closed": ("closed", "mac", "placement episode/attempt closed", 1),
        "unknown": ("unknown", "mac", "placement not found", 1),
        "linux": ("closed", "linux", "target is linux", 1),
        "second": ("current", "second", "", 0),
        "guest": ("current", "guest", "", 0),
    }.get(mode, ("current", "mac", "", 0))
    print("\\t".join((state, target, "fixture", "fixture", "claim", reason)))
    raise SystemExit(status)
'''
SCRIPTS = Path(__file__).resolve().parents[1]
# A real lint step without the queue. set_check names the answer of each later placement check.
STEP = f'''set -euo pipefail
set_check() {{
    printf '%s\\n' "$1" > "$GATE_TEST_ROOT/mode"
    rm -f "$GATE_TEST_ROOT"/.local/state/mac-gate/checks/*.live
}}
export -f set_check
source {shlex.quote(str(SCRIPTS / "lint/invoke.sh"))}
build_hold_wait_local() {{ return 0; }}
buildlog_admit_step_attempt() {{ set_check "$STEP_CHECK"; }}
buildlog_finish_memory() {{ set_check "$LOG_CHECK"; }}
'''


class CargoGateTests(unittest.TestCase):
    def fixture(self, root: Path) -> dict[str, str]:
        real = root / "real"
        fake = root / "fake"
        real.mkdir()
        fake.mkdir()
        for name in ("mkdir", "mv", "rm"):
            executable = shutil.which(name)
            assert executable is not None
            (fake / name).symlink_to(executable)
        for name in ("cargo", "rustc", "cargo-nextest"):
            program = real / name
            _ = program.write_text(f"#!{sys.executable}\n" + PROGRAM)
            program.chmod(0o755)
        check = root / "check.py"
        _ = check.write_text(CHECK)
        parser = fake / "python3"
        _ = parser.write_text("#!/bin/zsh -f\nprint parser >> \"$GATE_TEST_ROOT/parsers\"\nexec "
                              + shlex.quote(sys.executable) + ' "$@"\n')
        parser.chmod(0o755)
        ps = fake / "ps"
        _ = ps.write_text('#!/bin/zsh -f\nprint -r -- \"$*\" >> \"$GATE_TEST_ROOT/ps-calls\"\nif [[ ${@[-1]} == lstart= ]]; then\n'
                          + ' kill -0 "$2" 2>/dev/null || exit 1\n print "Mon Nov  9 12:00:00 2026"\nelse\n /bin/ps "$@"\nfi\n')
        ps.chmod(0o755)
        _ = write_config_fixture(root / "config/mac_gate.conf",
            "placement_check_command=" + shlex.join([sys.executable, str(check)])
            + "\nplacement_check_timeout_seconds=1\nplacement_recheck_seconds=15\nrefusal_exit_code=125\n")
        _ = (root / "config/build_targets.conf").write_text("platform.second=macos\nplatform.guest=linux\n")
        ssh = fake / "ssh"
        _ = ssh.write_text(f"#!{sys.executable}\n" + "import json, os, sys\nfrom pathlib import Path\n"
            + "root = Path(os.environ['GATE_TEST_ROOT'])\n"
            + "(root / 'ssh-arguments').write_text(json.dumps(sys.argv[1:]))\n"
            + "remote_at = sys.argv.index('natedev') + 1\n"
            + "os.execv(sys.executable, [sys.executable, str(root / 'check.py'), *sys.argv[remote_at+1:]])\n")
        ssh.chmod(0o755)
        environment = {key: value for key, value in os.environ.items()
                       if key not in ("CLAUDECODE", "CODEX_HOME", "SSH_CONNECTION", "SSH_CLIENT", "MAC_PLACEMENT", "MAC_GATE_RECORD")}
        environment.update(config_environment(root / "config"))
        environment.update(fixture_zsh_environment())
        environment.update(HOME=str(root), GATE_TEST_ROOT=str(root), GATE_TEST_BIN=str(GATE),
            PATH=os.pathsep.join((str(GATE), str(fake), str(real), "/usr/bin", "/bin")))
        return environment

    def run_gate(self, environment: dict[str, str], *arguments: str, name: str = "cargo") -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(GATE / name), *arguments], env=environment, capture_output=True, text=True,
                              timeout=TEST_HANG_GUARD_SECS)

    def test_gate_keeps_fixture_path_without_caller_zsh_markers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(os.environ):
            _ = os.environ.pop("__NIXOS_SET_ENVIRONMENT_DONE", None)
            _ = os.environ.pop("__ETC_ZSHENV_SOURCED", None)
            root = Path(temporary)
            environment = self.fixture(root)
            command = subprocess.run(["/bin/zsh", "-c", "command -v cargo"], env=environment,
                                     capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(command.stdout.strip(), str(GATE / "cargo"), command.stderr)
            result = self.run_gate(environment, "--version")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "runs").is_file())

    def test_copied_gate_links_find_the_copied_configuration_reader(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = self.fixture(root)
            copied = copy_helpers(root, "scripts/mac_test")
            gate_bin = copied / "mac_test/cargo_gate/bin"
            _ = write_config_fixture(root / "config/mac_gate.conf", "refusal_exit_code=83\n")
            environment.update(CLAUDECODE="1", GATE_TEST_BIN=str(gate_bin),
                               PATH=os.pathsep.join((str(gate_bin), str(root / "fake"), str(root / "real"),
                                                    "/usr/bin", "/bin")))
            self.assertFalse((copied / "mac_test/test_cargo_gate.py").exists())
            for name in ("cargo", "cargo-nextest", "rustc"):
                with self.subTest(program=name):
                    command = gate_bin / name
                    self.assertTrue(command.is_symlink())
                    self.assertEqual(os.readlink(command), "../gate.zsh")
                    self.assertTrue(command.resolve().is_relative_to(root))
                    result = subprocess.run([str(command)], env=environment, capture_output=True, text=True,
                                            timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(result.returncode, 83, result.stdout + result.stderr)
                    self.assertIn("mac cargo gate refused: no placement", result.stderr)

    def test_terminal_and_placed_calls_keep_arguments_status_and_root_records(self) -> None:
        for placement, readable in ((False, True), (False, False), (True, True)):
            for name in ("cargo", "rustc", "cargo-nextest"):
                with self.subTest(placement=placement, readable=readable, name=name), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    environment = self.fixture(root)
                    environment["REAL_STATUS"] = "23"
                    if placement:
                        _ = write_config_fixture(root / "config/mac_gate.conf",
                            "placement_check_command=ssh -o BatchMode=yes -o ConnectTimeout=6 natedev "
                            + "'~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py placement-status'\n"
                            + "placement_check_timeout_seconds=1\n")
                        environment.update(SSH_CONNECTION="fake", MAC_PLACEMENT="episode/attempt")
                    if not readable:
                        (root / "config/mac_gate.conf").unlink()
                    result = self.run_gate(environment, "quoted value", "", name=name)
                    self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
                    rows = [cast(dict[str, object], json.loads(line)) for line in (root / "runs").read_text().splitlines()]
                    self.assertEqual(rows[0]["argv"], ["quoted value", ""])
                    self.assertNotIn(str(GATE), str(rows[0]["path"]).split(os.pathsep))
                    self.assertIn(str(root / "real"), str(rows[0]["path"]).split(os.pathsep))
                    records = cast(list[str], rows[0]["records"])
                    self.assertEqual(len(records), 1)
                    pid, stamp, label = records[0].strip().split("\t")
                    self.assertEqual(pid, rows[0]["record"])
                    self.assertEqual(stamp, "Mon Nov 9 12:00:00 2026")
                    self.assertEqual(label, "placement episode/attempt" if placement else "user")
                    self.assertEqual((root / "checks").exists(), placement)
                    if not placement:
                        self.assertEqual(len((root / "ps-calls").read_text().splitlines()), 1)
                        self.assertFalse((root / ".local/state/mac-gate/checks").exists())
                    if placement:
                        ssh_arguments = cast(list[str], json.loads((root / "ssh-arguments").read_text()))
                        self.assertEqual(ssh_arguments[ssh_arguments.index("natedev") + 1],
                            "~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py placement-status")
                    self.assertEqual(next((root / ".local/state/mac-gate/records").iterdir()).stat().st_mode & 0o777, 0o600)

    def test_agent_markers_and_failed_checks_refuse_without_starting_a_program(self) -> None:
        route = "; run it through mac_queue_run.py"
        cases = [(marker, "", "current", "no placement" + route)
                 for marker in ("CLAUDECODE", "CODEX_HOME", "SSH_CONNECTION", "SSH_CLIENT")]
        # A failed check names its own cause: a timeout only when the timer ended it.
        cases += [("SSH_CONNECTION", "episode/attempt", mode, reason) for mode, reason in (
            ("closed", "placement episode/attempt closed" + route), ("linux", "target is linux" + route),
            ("slow", "no answer in 1s"), ("broken", "invalid placement answer"),
            ("unknown", "placement not found" + route),
            ("unreachable", "placement check failed with status 2: admission service unavailable: no socket"),
            ("service-refusal", "placement check failed with status 2: "
             + "admission service unavailable: invalid placement status answer"),
            ("silent-failure", "placement check failed with status 2"))]
        cases += [("SSH_CONNECTION", value, "current", "no placement" + route) for value in
                  ("episode/a;touch injected", "e$(id)/a", "episode/a/b", "episode/a b")]
        for marker, placement, mode, reason in cases:
            with self.subTest(marker=marker, mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**self.fixture(root), marker: "1", "MAC_PLACEMENT": placement, "CHECK_MODE": mode}
                result = self.run_gate(environment)
                self.assertEqual(result.returncode, 125, result.stdout + result.stderr)
                self.assertEqual(result.stderr, f"mac cargo gate refused: {reason}\n")
                self.assertFalse((root / "runs").exists())
                if reason == "no placement":
                    self.assertFalse((root / "checks").exists())
                self.assertEqual(list((root / ".local/state/mac-gate").glob("answer-*")), [])

    def check_gate_report(self, mode: str, status: int, answer: str, *, earlier: str = "ready",
                          placement: str = "episode/attempt") -> None:
        with self.subTest(mode=mode, earlier=earlier), tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "attempt.gate"
            if earlier:
                _ = report.write_text(earlier + "\n")
            environment = {**self.fixture(root), "SSH_CONNECTION": "1", "MAC_PLACEMENT": placement,
                           "CHECK_MODE": mode, "MAC_GATE_REPORT": str(report)}
            result = process_supervisor.run([str(GATE / "cargo")], env=environment, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, status, result.stdout + result.stderr)
            self.assertEqual(report.read_text(), answer + "\n")
            self.assertEqual((root / "runs").exists(), status == 0)
            if status == 0:
                row = cast(dict[str, object], json.loads((root / "runs").read_text()))
                self.assertIsNone(row["report"])

    def test_a_check_without_an_answer_reports_the_lost_link(self) -> None:
        self.check_gate_report("slow", 125, "link_failed")
        self.check_gate_report("unreachable", 125, "link_failed")
        self.check_gate_report("status-255", 125, "link_failed")
        self.check_gate_report("unreachable", 125, "link_failed", earlier="link_failed")

    def test_another_failure_of_the_check_is_a_refusal(self) -> None:
        # Status 2 without the `unreachable` record means a refusal or wrong arguments.
        for mode in ("service-refusal", "silent-failure", "status-2", "status-3", "status-127"):
            self.check_gate_report(mode, 125, "refused")

    def test_a_refusal_about_the_placement_reports_no_lost_link(self) -> None:
        self.check_gate_report("current", 125, "refused", placement="")
        for mode in ("closed", "unknown", "linux", "broken"):
            self.check_gate_report(mode, 125, "refused", earlier="link_failed")

    def test_a_started_program_changes_the_answer_of_a_later_call(self) -> None:
        for earlier in ("ready", "started", "passed", "link_failed", "link_failed_after_start"):
            self.check_gate_report("current", 0, "started", earlier=earlier)
        for earlier in ("passed", "link_failed_after_start"):
            self.check_gate_report("unreachable", 125, "link_failed_after_start", earlier=earlier)

    def test_an_earlier_call_without_a_known_success_prevents_a_repeat(self) -> None:
        for earlier in ("started", "failed", "refused", ""):
            self.check_gate_report("unreachable", 125, "refused", earlier=earlier)
        for earlier in ("failed", "refused"):
            self.check_gate_report("current", 0, earlier, earlier=earlier)

    def test_a_failed_write_of_the_start_prevents_a_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "attempt.gate"
            _ = report.write_text("ready\n")
            report.chmod(0o400)
            environment = {**self.fixture(root), "SSH_CONNECTION": "1", "MAC_PLACEMENT": "episode/attempt",
                           "MAC_GATE_REPORT": str(report)}
            started = self.run_gate(environment)
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertTrue((root / "runs").exists())
            self.assertFalse(report.exists())
            next((root / ".local/state/mac-gate/checks").glob("*.live")).unlink()
            refused = self.run_gate({**environment, "CHECK_MODE": "unreachable"})
            self.assertEqual(refused.returncode, 125, refused.stderr)
            self.assertEqual(report.read_text(), "refused\n")

    def check_step(self, script: str, status: int, answer: str, programs: list[str], *, step_check: str = "current",
                   log_check: str = "current", real_status: int = 0, build_log: bool = False) -> str:
        """Run a lint step through the gate. Return its output."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "attempt.gate"
            environment = self.fixture(root)
            environment.update(interpreter_cache_environment(root / "cache"))
            environment.update(SSH_CONNECTION="1", MAC_PLACEMENT="episode/attempt", MAC_GATE_REPORT=str(report),
                STEP_CHECK=step_check, LOG_CHECK=log_check, REAL_STATUS=str(real_status), LINT_SKIP_SWEEP="1",
                BUILDLOG_OFF=str(int(not build_log)), BUILDLOG_SYNC="1", BUILDLOG_SCOPE="0",
                BUILDLOG_DIR=str(root / "buildlog"), TMPDIR=str(root),
                PATH=os.pathsep.join((environment["PATH"], os.environ["PATH"])))
            _ = environment.pop("LINT_INVOKE_SOURCED", None)
            result = subprocess.run(["bash", "-c", STEP + script], cwd=root, env=environment,
                                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, status, output)
            self.assertEqual(report.read_text(), answer + "\n", output)
            rows = ([cast(dict[str, object], json.loads(line)) for line in (root / "runs").read_text().splitlines()]
                    if (root / "runs").exists() else [])
            calls = [" ".join(cast(list[str], row["argv"])) for row in rows]
            if build_log:
                # The build log reads the metadata and the compiler version. Its last call comes after the step.
                calls = [call for call in calls if not call.startswith(("metadata", "-V"))]
                self.assertEqual((root / "checks").read_text().splitlines()[-1], log_check, output)
            self.assertEqual(calls, programs, output)
            return result.stdout

    def test_the_build_log_keeps_a_real_failure_when_its_own_link_fails(self) -> None:
        _ = self.check_step("run cargo check", 101, "failed", ["check"], real_status=101,
                            log_check="unreachable", build_log=True)

    def test_the_build_log_keeps_a_lost_link_when_its_own_link_works(self) -> None:
        _ = self.check_step("run cargo check", 125, "link_failed", [], step_check="unreachable", build_log=True)

    def test_a_lost_link_after_a_passed_command_gives_the_step_back(self) -> None:
        _ = self.check_step("run cargo build; with_gate_report cargo metadata", 125, "link_failed_after_start",
                            ["build"], log_check="unreachable")

    def test_a_lost_link_after_a_failed_command_stays_a_failure(self) -> None:
        _ = self.check_step("run cargo build || with_gate_report cargo metadata", 125, "refused",
                            ["build"], log_check="unreachable", real_status=101)

    def test_a_lost_link_after_a_command_with_an_unknown_end_stays_a_failure(self) -> None:
        _ = self.check_step("run bash -c 'cargo build; set_check unreachable; cargo check'", 125, "refused", ["build"])

    def test_a_failed_scope_check_is_a_failed_command(self) -> None:
        scope = shlex.join([str(SCRIPTS / "lib/py"), str(SCRIPTS / "lint/scope.py")])
        # The metadata of the fixture has no package, so only the fallback after a failure prints flags.
        for real_status, status, answer, flags in ((0, 0, "passed", ""), (101, 1, "failed", "--workspace\n")):
            with self.subTest(real_status=real_status):
                output = self.check_step("with_gate_report " + scope, status, answer,
                                         ["metadata --no-deps --format-version 1"], real_status=real_status)
                self.assertEqual(output, flags)

    def test_a_second_mac_starts_the_program_and_a_linux_target_does_not(self) -> None:
        for mode, status in (("second", 0), ("guest", 125)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = {**self.fixture(root), "SSH_CONNECTION": "1", "MAC_PLACEMENT": "episode/attempt",
                               "CHECK_MODE": mode}
                result = self.run_gate(environment)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual((root / "runs").exists(), status == 0)

    def test_cached_calls_start_no_parser_and_expired_calls_check_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**self.fixture(root), "CODEX_HOME": "fake", "MAC_PLACEMENT": "episode/attempt", "CHECK_MODE": "race"}
            state = root / ".local/state/mac-gate"
            state.mkdir(parents=True)
            stale = state / "answer-stale.timeout"
            _ = stale.write_text("timeout")
            os.utime(stale, (0, 0))
            for index in range(3):
                if index == 2:
                    cache = next((root / ".local/state/mac-gate/checks").glob("*.live"))
                    _ = cache.write_text("0\tepisode/attempt\n")
                result = self.run_gate(environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = 1 if index < 2 else 2
                self.assertEqual(len((root / "checks").read_text().splitlines()), expected)
                self.assertFalse((root / "parsers").exists())
                self.assertEqual(list(state.glob("answer-*")), [])

    def test_child_uses_the_recorded_ancestor_without_another_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = {**self.fixture(root), "CLAUDECODE": "1", "MAC_PLACEMENT": "episode/attempt"}
            result = self.run_gate(environment, "child")
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [cast(dict[str, object], json.loads(line)) for line in (root / "runs").read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["record"], rows[1]["record"])
            self.assertEqual(len(cast(list[str], rows[1]["records"])), 1)

    def test_missing_program_reports_the_name_without_recursion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment = self.fixture(root)
            (root / "real/cargo").unlink()
            result = self.run_gate(environment)
            self.assertEqual(result.returncode, 127)
            self.assertEqual(result.stderr, "mac cargo gate: real cargo not found on PATH\n")


if __name__ == "__main__":
    _ = unittest.main()

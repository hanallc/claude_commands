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

from scripts.lib.helper_tree_test_support import copy_helpers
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
        "record":os.environ.get("MAC_GATE_RECORD"),
        "records":[path.read_text() for path in records.iterdir()]}) + "\\n")
if sys.argv[1:] == ["child"]:
    raise SystemExit(subprocess.call([os.environ["GATE_TEST_BIN"] + "/rustc", "quoted value"]))
raise SystemExit(int(os.environ.get("REAL_STATUS", "0")))
'''
CHECK = '''import os, sys, time
from pathlib import Path
root = Path(os.environ["GATE_TEST_ROOT"])
with (root / "checks").open("a") as stream:
    stream.write("check\\n")
mode = os.environ.get("CHECK_MODE", "current")
if mode == "slow":
    time.sleep(10)
if mode == "race":
    for answer in (root / ".local/state/mac-gate").glob("answer-*"):
        if not answer.name.endswith((".timeout", ".errors")):
            answer.with_name(answer.name + ".timeout").write_text("timeout")
if mode == "broken":
    print("not a tab record")
elif mode == "ssh-failure":
    print("ssh: Could not resolve hostname queue-fixture", file=sys.stderr)
    raise SystemExit(255)
elif mode in ("unreachable", "silent-failure"):
    if mode == "unreachable":
        print("memory admission check failed (no socket); step refused", file=sys.stderr)
        print("admission service unavailable: no socket", file=sys.stderr)
    raise SystemExit(2)
else:
    state, target, reason, status = {
        "closed": ("closed", "mac", "placement episode/attempt closed", 1),
        "unknown": ("unknown", "mac", "placement not found", 1),
        "linux": ("closed", "linux", "target is linux", 1),
    }.get(mode, ("current", "mac", "", 0))
    print("\\t".join((state, target, "fixture", "fixture", "claim", reason)))
    raise SystemExit(status)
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
        environment.update(HOME=str(root), GATE_TEST_ROOT=str(root), GATE_TEST_BIN=str(GATE), CLAUDE_PYTHON=sys.executable,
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
        cases = [(marker, "", "current", 125, "mac cargo gate refused: no placement" + route)
                 for marker in ("CLAUDECODE", "CODEX_HOME", "SSH_CONNECTION", "SSH_CLIENT")]
        # A failed check names its own cause: a timeout only when the timer ended it.
        cases += [("SSH_CONNECTION", "episode/attempt", mode, 125, f"mac cargo gate refused: {reason}") for mode, reason in (
            ("closed", "placement episode/attempt closed" + route), ("linux", "target is linux" + route),
            ("slow", "no answer in 1s"), ("broken", "invalid placement answer"),
            ("unknown", "placement not found" + route),
            ("unreachable", "placement check failed with status 2: admission service unavailable: no socket"),
            ("silent-failure", "placement check failed with status 2"))]
        cases += [("SSH_CONNECTION", value, "current", 125, "mac cargo gate refused: no placement" + route) for value in
                  ("episode/a;touch injected", "e$(id)/a", "episode/a/b", "episode/a b")]
        cases.append(("SSH_CONNECTION", "episode/attempt", "ssh-failure", 75,
                      "mac cargo gate: cannot reach queue-fixture (ssh status 255): "
                      + "ssh: Could not resolve hostname queue-fixture"))
        configured_cases = [(125, *case) for case in cases]
        configured_cases += [(75, "SSH_CONNECTION", "episode/attempt", mode, status, message)
                             for mode, status, message in (
                                 ("closed", 2, "mac cargo gate refused: placement episode/attempt closed" + route),
                                 ("broken", 2, "mac cargo gate refused: invalid placement answer"),
                                 ("slow", 2, "mac cargo gate refused: no answer in 1s"),
                             )]
        for refusal_code, marker, placement, mode, status, message in configured_cases:
            with (self.subTest(marker=marker, mode=mode, refusal_code=refusal_code),
                  tempfile.TemporaryDirectory() as temporary):
                root = Path(temporary)
                environment = {**self.fixture(root), marker: "1", "MAC_PLACEMENT": placement, "CHECK_MODE": mode}
                if mode == "ssh-failure":
                    _ = (root / "config/machines.conf").write_text(
                        "aliases=queue-fixture\nqueue-fixture.platform=linux\nqueue-fixture.hosts=queue-fixture\n")
                if refusal_code != 125:
                    settings = root / "config/mac_gate.conf"
                    _ = settings.write_text(settings.read_text().replace("refusal_exit_code=125", "refusal_exit_code=75"))
                result = self.run_gate(environment)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(result.stderr, message + "\n")
                self.assertFalse((root / "runs").exists())
                if message == "mac cargo gate refused: no placement":
                    self.assertFalse((root / "checks").exists())
                self.assertEqual(list((root / ".local/state/mac-gate").glob("answer-*")), [])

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

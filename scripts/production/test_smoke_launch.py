"""Smoke builds and launches use the checkout's Nix shell."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.git_test_support import commit_repository


COMMAND = Path(__file__).with_name("smoke_launch.sh")


class SmokeLaunchTests(unittest.TestCase):
    def test_both_cargo_calls_use_the_checkout_from_an_external_caller(self) -> None:
        self.assert_checkout_shell(relative=False)

    def test_relative_checkout_uses_absolute_paths_for_both_cargo_calls(self) -> None:
        self.assert_checkout_shell(relative=True)

    def assert_checkout_shell(self, *, relative: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="smoke-launch-") as temporary:
            root = Path(temporary).resolve()
            checkout = root / "checkout with spaces"
            caller = root / "caller"
            programs = root / "programs"
            shell_programs = root / "shell programs"
            home = root / "home"
            for directory in (checkout, caller, programs, shell_programs, home):
                directory.mkdir()
            for name in ("bash", "git", "jq", "dirname", "date", "tee", "mktemp", "mkdir", "rm", "sleep"):
                executable = shutil.which(name)
                if executable is None:
                    self.fail(f"The fixture needs {name}")
                (programs / name).symlink_to(executable)

            records = root / "commands.tsv"
            target = root / "target folder"
            launch = root / "launch.txt"
            shutdown = root / "shutdown"
            os.mkfifo(shutdown)
            environment = {
                "PATH": str(programs),
                "HOME": str(home),
                **interpreter_cache_environment(root / "cache"),
                "USER_ZONE": "UTC",
                "GIT_CONFIG_NOSYSTEM": "1",
                "TMPDIR": str(root),
                "HANA_TEST_PURPOSE": "smoke fixture",
                "SMOKE_TEST_SHELL": str(shell_programs),
                "SMOKE_TEST_RECORDS": str(records),
                "SMOKE_TEST_TARGET": str(target),
                "SMOKE_TEST_LAUNCH": str(launch),
                "SMOKE_TEST_SHUTDOWN": str(shutdown),
            }

            def run(arguments: list[str], folder: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(arguments, cwd=folder, env=environment, text=True,
                                      capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)

            initialized = run(["git", "init", "--template=", str(checkout)], caller)
            self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
            _ = (checkout / ".envrc").write_text("use flake\n")
            head = commit_repository(checkout, "Seed the smoke checkout", env=environment)

            commands = {
                "uname": '''case "$1" in
    -n) printf 'smoke-fixture\n' ;;
    -s) printf 'uname\t%s\t%s\n' "$PWD" "$*" >> "$SMOKE_TEST_RECORDS"; printf 'Linux\n' ;;
esac
''',
                "direnv": '''printf 'direnv\t%s\t%s\n' "$PWD" "$*" >> "$SMOKE_TEST_RECORDS"
[[ "$*" == 'export json' ]] || exit 2
printf '{"IN_NIX_SHELL":"impure","PATH":"%s:%s"}\n' "$SMOKE_TEST_SHELL" "$PATH"
''',
                # The fixture never connects to a port.
                "curl": '''case "$*" in
    *rpc.discover*) [[ -s "$SMOKE_TEST_LAUNCH" ]] ;;
    *brp_extras/shutdown*) printf 'shutdown\n' > "$SMOKE_TEST_SHUTDOWN" ;;
    *) exit 2 ;;
esac
''',
            }
            for name, body in commands.items():
                write_executable(programs / name, "#!/usr/bin/env bash\nset -euo pipefail\n" + body)

            write_executable(shell_programs / "cargo", '''#!/usr/bin/env bash
set -euo pipefail
[[ "$NIX_ENV_ENVRC" == "$PWD/.envrc" ]]
printf 'cargo\t%s\t%s\n' "$PWD" "$*" >> "$SMOKE_TEST_RECORDS"
case "$1" in
    build) exit 0 ;;
    metadata) printf '{"target_directory":"%s"}\n' "$SMOKE_TEST_TARGET" ;;
    *) exit 2 ;;
esac
''')

            write_executable(programs / "setsid", f"#!{sys.executable}\n" + '''import os
import sys

os.setsid()
with open(os.environ["SMOKE_TEST_RECORDS"], "a") as records:
    records.write(f"setsid\\t{os.getcwd()}\\t{os.getpid()}\\n")
os.execv(sys.argv[1], sys.argv[1:])
''')
            binary = target / "debug" / "hana"
            binary.parent.mkdir(parents=True)
            write_executable(binary, f"#!{sys.executable}\n" + '''import os
from pathlib import Path

Path(os.environ["SMOKE_TEST_LAUNCH"]).write_text("\\n".join((
    os.getcwd(), os.environ["NIX_ENV_ENVRC"], os.environ["BRP_EXTRAS_PORT"],
    os.environ["BEVY_ASSET_ROOT"], str(os.getpid()), str(os.getpgrp()),
)))
with open(os.environ["SMOKE_TEST_SHUTDOWN"]) as source:
    raise SystemExit(0 if source.readline() == "shutdown\\n" else 2)
''')

            log = root / "smoke.log"
            argument = str(Path("..") / checkout.name) if relative else str(checkout)
            result = run(["bash", str(COMMAND), argument, head, str(log), "18489"], caller)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr + log.read_text())
            self.assertIn(f"SMOKE PASSED: {head}", log.read_text())
            calls = [line.split("\t", 2) for line in records.read_text().splitlines()]
            cargo = [call for call in calls if call[0] == "cargo"]
            self.assertEqual(cargo, [
                ["cargo", str(checkout),
                 f"build --manifest-path {checkout}/Cargo.toml -p hana --bin hana"],
                ["cargo", str(checkout),
                 f"metadata --no-deps --format-version 1 --manifest-path {checkout}/Cargo.toml"],
            ])
            self.assertEqual([call[1:] for call in calls if call[0] == "direnv"],
                             [[str(checkout), "export json"]] * 3)
            self.assertEqual([call[1] for call in calls if call[0] == "uname"], [str(caller)])
            [[session_folder, session_pid]] = [call[1:] for call in calls if call[0] == "setsid"]
            self.assertEqual(session_folder, str(checkout))
            self.assertEqual(launch.read_text().splitlines(), [
                str(checkout), str(checkout / ".envrc"), "18489",
                str(checkout / "crates" / "hana"), session_pid, session_pid,
            ])


def write_executable(path: Path, text: str) -> None:
    _ = path.write_text(text)
    path.chmod(0o755)


if __name__ == "__main__":
    _ = unittest.main()

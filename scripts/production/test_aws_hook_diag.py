"""Scratch diagnostic, not for merge: the lifecycle child with and without the startup hook."""
import os
import socket
import subprocess
import sys
import unittest

from scripts.production import test_production_lifecycle as lifecycle


class AwsHookDiagnostic(unittest.TestCase):
    def test_report(self) -> None:
        lifecycle.LifecycleTests.setUpClass()
        self.addCleanup(lifecycle.LifecycleTests.doClassCleanups)
        case = lifecycle.LifecycleTests("test_in_process_cli_matches_process_output_and_status")
        case.setUp()
        lines: list[str] = []
        try:
            base = dict(case.env)
            lines.append(f"host {socket.gethostname()} uid {os.getuid()} python {sys.executable}")
            variants = {
                "hook": base,
                "nohook": {key: value for key, value in base.items() if key != "PYTHONPATH"},
                "hook_nocache": {**base, "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1"},
                "hook_buffered": {key: value for key, value in base.items() if key != "PYTHONUNBUFFERED"},
            }
            for name, environment in variants.items():
                case.env = environment
                result = case.run_lifecycle_process("load", "--no-ci", "--resume")
                lines.append(f"===== {name} status {result.returncode}\n--- stdout\n{result.stdout}--- stderr\n{result.stderr}")
            case.env = base
            direct = case.run_lifecycle("load", "--no-ci", "--resume")
            lines.append(f"===== in-process status {direct.returncode}\n--- stdout\n{direct.stdout}--- stderr\n{direct.stderr}")
            probe = ("import os, sys\nprint('path', sys.path)\n"
                     "print('site', getattr(sys.modules.get('sitecustomize'), '__file__', None))\n"
                     "print('checkout', getattr(sys.modules.get('_devtools_checkout'), '__path__', None))\n"
                     "print('PYTHONPATH', os.environ.get('PYTHONPATH'))\nprint('cwd', os.getcwd())\n")
            for name in ("hook", "nohook"):
                result = subprocess.run([sys.executable, "-c", probe], env=variants[name], cwd=case.checkout,
                                        capture_output=True, text=True, check=False)
                lines.append(f"===== probe {name}\n{result.stdout}{result.stderr}")
            root = f"/var/tmp/dataclass-code-{os.getuid()}"
            if os.path.lexists(root):
                status = os.lstat(root)
                lines.append(f"cache root {root} {oct(status.st_mode)} owner {status.st_uid}")
            else:
                lines.append(f"cache root {root} missing")
            lines.extend(f"env {key}={base[key][:200]}" for key in sorted(base))
            # Only startup-related names; no other outer variable is read.
            lines.extend(f"outer env {key}={os.environ[key][:200]}" for key in sorted(os.environ)
                         if key.startswith(("PYTHON", "CLAUDE_DATACLASS", "CLAUDE_DISABLE")) or key in ("HOME", "TMPDIR", "USER"))
        finally:
            case.doCleanups()
        self.fail("\n".join(lines))


if __name__ == "__main__":
    _ = unittest.main()

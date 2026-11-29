"""Diagnose why the startup hook line changes the lifecycle CLI child on one machine."""
import os
import socket
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.production import test_production_lifecycle as lifecycle

case = lifecycle.LifecycleTests("test_in_process_cli_matches_process_output_and_status")
case.setUp()
try:
    base = dict(case.env)
    print("host", socket.gethostname(), "uid", os.getuid(), "python", sys.executable, flush=True)
    variants = {
        "hook": base,
        "nohook": {key: value for key, value in base.items() if key != "PYTHONPATH"},
        "hook_nocache": {**base, "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1"},
    }
    for name, environment in variants.items():
        case.env = environment
        result = case.run_lifecycle_process("load", "--no-ci", "--resume")
        print(f"===== {name} status {result.returncode}\n--- stdout\n{result.stdout}--- stderr\n{result.stderr}", flush=True)
    case.env = base
    direct = case.run_lifecycle("load", "--no-ci", "--resume")
    print(f"===== in-process status {direct.returncode}\n--- stdout\n{direct.stdout}--- stderr\n{direct.stderr}", flush=True)
    probe = ("import os, sys\nprint('path', sys.path)\nprint('site', getattr(sys.modules.get('sitecustomize'), '__file__', None))\n"
             "print('PYTHONPATH', os.environ.get('PYTHONPATH'))\nprint('cwd', os.getcwd())\n")
    for name in ("hook", "nohook"):
        result = subprocess.run([sys.executable, "-c", probe], env=variants[name], cwd=case.checkout,
                                capture_output=True, text=True, check=False)
        print(f"===== probe {name}\n{result.stdout}{result.stderr}", flush=True)
    root = f"/var/tmp/dataclass-code-{os.getuid()}"
    if os.path.lexists(root):
        status = os.lstat(root)
        print("cache root", root, oct(status.st_mode), "owner", status.st_uid, flush=True)
    else:
        print("cache root", root, "missing", flush=True)
    for key in sorted(base):
        print("env", key, "=", base[key][:200], flush=True)
finally:
    case.doCleanups()

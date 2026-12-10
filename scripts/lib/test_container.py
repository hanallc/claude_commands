"""Prepare the mount namespace for a natedev test module."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from pwd import getpwuid
import os
import shutil
import subprocess
import sys
from typing import final
import unittest

from scripts.lib import build_folders, conf, git_files, process_supervisor
from scripts.lib.python_startup import runtime_test_proof


def _git_mounts(checkout: Path, installed: Path, run_folder: Path) -> list[str]:
    """Keep a private Git directory for a copy linked to the installed repository."""
    link = checkout / ".git"
    if not link.is_file():
        return []
    source = git_files.at(checkout)
    if not source.common_dir.is_relative_to(installed):
        return []
    snapshot = run_folder.parent / "container-git"
    pointer = snapshot / "checkout"
    if not pointer.exists():
        snapshot.mkdir(mode=0o700)
        git_dir = snapshot / "git"
        timeout = build_folders.repository_git_timeout()
        _ = subprocess.run(["git", "clone", "--quiet", "--mirror", "--local", "--no-hardlinks", "--dissociate",
                            "--", str(checkout), str(git_dir)], check=True, stdin=subprocess.DEVNULL, timeout=timeout)
        _ = subprocess.run(["git", "--git-dir", str(git_dir), "config", "core.bare", "false"],
                           check=True, stdin=subprocess.DEVNULL, timeout=timeout)
        _ = shutil.copyfile(source.git_dir / "HEAD", git_dir / "HEAD")
        _ = shutil.copyfile(source.git_dir / "index", git_dir / "index")
        for path in source.git_dir.glob("sharedindex.*"):
            _ = shutil.copyfile(path, git_dir / path.name)
        _ = pointer.write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    return ["--ro-bind", str(pointer), str(link),
            "--ro-bind", str(pointer), str(installed / ".git"),
            "--ro-bind", str(snapshot), str(snapshot)]


def wrap(argv: Sequence[str], run_folder: Path, *, checkout: Path, ready_fd: int | None = None) -> list[str]:
    """Mount the run checkout and private state at the account's home paths."""
    executable = runtime_test_proof.resolve_bwrap()
    if executable is None:
        raise ValueError("A test container requires bwrap")
    home = Path(getpwuid(os.getuid()).pw_dir)
    installed = home / ".claude"
    live_state = home / ".local" / "state"
    if checkout.resolve().is_relative_to(installed.resolve()):
        raise ValueError("A test container requires a copy of the installed checkout")
    state = run_folder / "state"
    state.mkdir(mode=0o700)
    ready = ["--info-fd", str(ready_fd)] if ready_fd is not None else []
    return [
        executable, "--die-with-parent", "--bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc",
        "--bind", str(state), str(live_state), "--ro-bind", str(checkout), str(installed),
        *_git_mounts(checkout, installed, run_folder), *ready, "--", *argv,
    ]


@final
class StateFolderCanary(unittest.TestCase):
    def test_state_is_private_and_writable(self) -> None:
        attempt = os.environ.get(build_folders.GATE_MODULE_TEMP_DIR)
        if not attempt or sys.platform != "linux" or conf.local_host_key_name() != "natedev":
            self.skipTest("requires a natedev gate module")
        home = Path.home()
        state = home / ".local" / "state"
        private_state = Path(attempt) / "state"
        self.assertTrue(state.samefile(private_state))
        checkout = home / ".claude"
        self.assertTrue(checkout.samefile(Path(__file__).resolve().parents[2]))
        self.assertTrue(os.statvfs(checkout).f_flag & os.ST_RDONLY)
        witness = "test-container-canary"
        _ = (state / witness).write_text("private state\n", encoding="utf-8")
        self.assertEqual((private_state / witness).read_text(encoding="utf-8"), "private state\n")

    def test_gate_parent_through_bwrap(self) -> None:
        executable = runtime_test_proof.resolve_bwrap()
        if sys.platform != "linux" or conf.local_host_key_name() != "natedev" or executable is None:
            self.skipTest("requires bwrap on natedev")
        checkout = Path(__file__).resolve().parents[2]
        probe = """
import os
import sys
sys.path.insert(0, sys.argv[1])
from scripts.lib.python_startup.runtime_test_proof import UnverifiedGateParent, gate_parent
gate = os.environ["GATE_PARENT_PID"]
for claimed_pid in (gate, str(os.getpid())):
    os.environ["GATE_PARENT_PID"] = claimed_pid
    parent = gate_parent()
    if isinstance(parent, UnverifiedGateParent):
        print("refused")
    else:
        print("verified" if parent.pid == gate else parent.pid)
"""
        fixture = """
import os
from pathlib import Path
import sys
import tempfile
from scripts.production import gate

checkout = Path.cwd()
with tempfile.TemporaryDirectory() as directory:
    log = Path(directory) / "output.log"
    command = [sys.executable, "-I", "-S", "-c", sys.argv[1], str(checkout)]
    job = gate.start_gate_job("lib", checkout / "scripts/lib/test_container.py", command,
                              checkout, dict(os.environ), log, container=True)
    try:
        status = job.process.wait(timeout=20)
    finally:
        gate.kill_job_group(job)
        job.output.close()
    print(log.read_text(encoding="utf-8"), end="")
    raise SystemExit(status)
"""
        command = [str(checkout / "scripts/lib/py"), "-c", fixture, probe]
        result = process_supervisor.run(command, cwd=checkout, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stdout.splitlines(), ["verified", "refused"])

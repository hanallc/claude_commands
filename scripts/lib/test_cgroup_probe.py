"""Report the cgroup permissions and scope cleanup of the AWS gate account."""

from __future__ import annotations

from contextlib import ExitStack
from errno import ENODEV, ENOENT
import json
import os
from pathlib import Path
from pwd import getpwuid
from secrets import token_hex
import select
import subprocess
import sys
import time
import unittest

from scripts.lib.python_startup.runtime_test_proof import process_cgroup


# Both processes keep their PIDs when they start sleep. Only the grandchild changes session.
_START = """
import os, subprocess
child = subprocess.Popen(["sleep", "300"], start_new_session=True)
os.write(1, f"{os.getpid()} {child.pid}".encode())
os.execlp("sleep", "sleep", "300")
"""


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError as error:
        return str(error)


def describe(group: Path) -> dict[str, object]:
    return {
        "path": str(group),
        "controllers": read(group / "cgroup.controllers"),
        "subtree_control": read(group / "cgroup.subtree_control"),
        "subtree_control_writable": os.access(group / "cgroup.subtree_control", os.W_OK),
        "procs_writable": os.access(group / "cgroup.procs", os.W_OK),
        "kill_exists": (group / "cgroup.kill").exists(),
    }


def systemctl(*args: str) -> dict[str, object]:
    try:
        result = subprocess.run(["systemctl", *args], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, errors="replace", timeout=3)
        return {"exit": result.returncode, "stdout": result.stdout.strip(), "stderr": result.stderr.strip()}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": str(error)}


def population(group: Path, deadline: float) -> str:
    try:
        with (group / "cgroup.events").open("rb", buffering=0) as events:
            changes = select.poll()
            changes.register(events, select.POLLPRI)
            while True:
                _ = events.seek(0)
                lines = events.read().decode().splitlines()
                value = next((line for line in lines if line.startswith("populated ")), "missing populated")
                remaining = deadline - time.monotonic()
                if value != "populated 1" or remaining <= 0 or not changes.poll(int(remaining * 1000)):
                    return value
    except OSError as error:
        return "scope removed" if error.errno in (ENOENT, ENODEV) else str(error)


def probe_scope(mount: Path, facts: dict[str, object]) -> None:
    unit = f"cgprobe-{token_hex(12)}.scope"
    facts["unit"] = unit
    facts["confirmed"] = False
    command = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
               "--", sys.executable, "-IS", "-c", _START]
    with ExitStack() as cleanup:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert process.stdout is not None and process.stderr is not None
        _ = cleanup.enter_context(process.stdout)
        _ = cleanup.enter_context(process.stderr)
        handles: dict[str, int] = {}
        try:
            if not select.select([process.stdout], [], [], 5)[0]:
                raise TimeoutError("scope startup timed out")
            child, detached = map(int, os.read(process.stdout.fileno(), 128).split())
            for role, pid in (("child", child), ("grandchild", detached)):
                handles[role] = os.pidfd_open(pid)
                _ = cleanup.callback(os.close, handles[role])
                group = process_cgroup(pid)
                facts[role] = {"pid": pid, "session": os.getsid(pid), "cgroup": group}
                if not group.startswith("/") or Path(group).name != unit or ".." in Path(group).parts:
                    raise ValueError(f"unexpected {role} cgroup {group!r}")
            child_group = process_cgroup(child)
            if child_group != process_cgroup(detached) or os.getsid(detached) != detached:
                raise ValueError("the detached process did not start a new session in the child scope")
            scope = mount / child_group.lstrip("/")
            facts["scope"] = describe(scope)
            facts["before"] = read(scope / "cgroup.events")
        finally:
            facts["kill"] = systemctl("--user", "kill", "--signal=KILL", "--kill-whom=all", unit)
            facts["stop"] = systemctl("--user", "stop", unit)
            deadline = time.monotonic() + 10
            try:
                facts["launcher_exit"] = process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                facts["launcher_forced_exit"] = process.wait(timeout=2)
            os.set_blocking(process.stderr.fileno(), False)
            facts["launcher_stderr"] = (process.stderr.read(2048) or b"").decode(errors="replace").strip()
            for role, descriptor in handles.items():
                facts[role + "_exited"] = bool(select.select([descriptor], [], [], max(0, deadline - time.monotonic()))[0])
        facts["after"] = population(scope, deadline)
        facts["child_gone"] = not Path(f"/proc/{child}").exists()
        facts["grandchild_gone"] = not Path(f"/proc/{detached}").exists()
        facts["confirmed"] = (facts["after"] in ("populated 0", "scope removed")
                              and all(facts[key] for key in ("child_exited", "grandchild_exited",
                                                             "child_gone", "grandchild_gone")))


class CgroupProbeTests(unittest.TestCase):
    def test_guest_scope(self) -> None:
        if (sys.platform != "linux" or getpwuid(os.getuid()).pw_name != "gate-trial"
                or "GATE_CONTROLLER_INPUTS" not in os.environ):
            self.skipTest("Only the AWS gate guest can run this probe")
        facts: dict[str, object] = {
            "uid": os.getuid(), "gid": os.getgid(),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR"),
            "DBUS_SESSION_BUS_ADDRESS": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
            "self_cgroup": read(Path("/proc/self/cgroup")),
            "delegation": systemctl("show", f"user@{os.getuid()}.service", "-p", "Delegate", "-p", "DelegateControllers"),
            "manager": systemctl("--user", "is-system-running"),
        }
        try:
            mounts = [line for line in Path("/proc/self/mountinfo").read_text().splitlines() if " - cgroup2 " in line]
            facts["mounts"] = mounts
            mount = Path(mounts[0].split()[4])
            own = mount / process_cgroup(os.getpid()).lstrip("/")
            facts["own"] = describe(own)
            facts["parent"] = describe(own.parent if own != mount else mount)
            probe_scope(mount, facts)
        except Exception as error:
            facts["error"] = repr(error)
        # The whole-machine gate prints the captured output only for a failed module.
        self.fail("CGPROBE " + json.dumps(facts, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    _ = unittest.main()

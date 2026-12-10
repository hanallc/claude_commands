"""Check the process proof of a gate parent or direct test deadline."""
from __future__ import annotations

import os
import stat
import sys
from contextlib import ExitStack
from types import ModuleType

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import BinaryIO

DIRECT_TEST_UNIT_PREFIX = "claude-direct-test-"
_GATE_ANCESTOR_LIMIT = 32
_GATE_ENVIRONMENT_LIMIT = 64 * 1024
SYSTEMD_SERVICE = "org.freedesktop.systemd1"
_SYSTEMD_INFINITE_RUNTIME = (1 << 64) - 1
GATE_PARENT_SOURCE_FD = "DEVTOOLS_GATE_PARENT_SOURCE_FD"
GATE_BWRAP_PROOF_FD = "DEVTOOLS_GATE_BWRAP_PROOF_FD"
_BWRAP_PROOF_SECONDS = 10


def checkout_root(start: str) -> str:
    """Find the checkout that contains a script or working directory."""
    folder = os.path.realpath(start)
    while folder:
        if os.path.isfile(os.path.join(folder, "scripts/lib/py")):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return ""


class UnverifiedGateParent:
    """The process has no verified or trusted gate parent."""


class TrustedGateParent:
    """The platform trusts the gate parent from the environment."""

    def __init__(self, pid: str) -> None:
        self.pid: str = pid


class VerifiedGateParentWithoutDescriptor:
    """The process verified the gate parent and holds no source descriptor."""

    def __init__(self, pid: str) -> None:
        self.pid: str = pid


class VerifiedGateParentWithDescriptor:
    """The process verified the gate parent and holds its source descriptor."""

    def __init__(self, pid: str, descriptor: int, bwrap_proof: int | None = None) -> None:
        self.pid: str = pid
        self.descriptor: int = descriptor
        self.bwrap_proof: int | None = bwrap_proof


type GateParent = (UnverifiedGateParent | TrustedGateParent
                   | VerifiedGateParentWithoutDescriptor | VerifiedGateParentWithDescriptor)


def _gate_source_descriptor(raw: str) -> int:
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 10 else -1


def _source_stat(path: str) -> os.stat_result:
    target = os.readlink(path)
    if not target.endswith("/scripts/production/gate.py") or not checkout_root(os.path.dirname(target)):
        raise ValueError("the descriptor does not name a gate source file")
    return os.stat(path)


def _gate_source_stat(parent: str, descriptor: int) -> os.stat_result:
    return _source_stat(f"/proc/{parent}/fd/{descriptor}")


def _gate_source_identity(parent: str) -> VerifiedGateParentWithDescriptor | UnverifiedGateParent:
    """Check that the gate passed an open descriptor for its source file."""
    descriptor = _gate_source_descriptor(os.environ.get(GATE_PARENT_SOURCE_FD, ""))
    if descriptor < 3:
        return UnverifiedGateParent()
    try:
        opened = os.fstat(descriptor)
        if stat.S_ISREG(opened.st_mode) and os.path.samestat(_gate_source_stat(parent, descriptor), opened):
            return VerifiedGateParentWithDescriptor(parent, descriptor)
    except (OSError, ValueError):
        pass
    return UnverifiedGateParent()


def _gate_command(pid: str) -> bool:
    """Recognize an installed gate that starts a module from a newer checkout."""
    import re
    from pathlib import Path
    from pwd import getpwuid

    proc = Path("/proc", pid)
    try:
        if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)?)?", (proc / "exe").readlink().name) is None:
            return False
        command = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        arguments = iter(os.fsdecode(item) for item in command[1:])
        cwd = (proc / "cwd").resolve(strict=True)
        for item in arguments:
            if item in ("-P", "-B", "-u"):
                continue
            if item == "-m":
                item = next(arguments, "").replace(".", "/") + ".py"
            elif item.startswith("-"):
                return False
            entry = (cwd / item).resolve(strict=True)
            installed = Path(getpwuid(os.getuid()).pw_dir, ".claude").resolve()
            roots = (Path(__file__).resolve().parents[3], installed)
            return (entry.name in {"gate.py", "merge_checkpoint.py"}
                    and any(entry.parent == root / "scripts/production" for root in roots))
    except (KeyError, OSError, ValueError):
        pass
    return False


def resolve_bwrap() -> str | None:
    """Resolve the executable used for gate test containers."""
    from shutil import which

    path = which("bwrap")
    return os.path.realpath(path) if path else None


def _parent_and_session(pid: int) -> tuple[int, int]:
    with open(f"/proc/{pid}/stat", "rb") as source:
        fields = source.read().rpartition(b") ")[2].split()
    return int(fields[1]), int(fields[3])


def _bwrap_proof(pid: int, executable: os.stat_result, source: os.stat_result) -> bytes:
    return f"{pid} {executable.st_dev} {executable.st_ino} {source.st_dev} {source.st_ino}".encode("ascii")


class BwrapLaunchProof:
    """Verify the executable from the gate's namespace."""

    def __init__(self, cleanup: ExitStack) -> None:
        import socket

        gate, module = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._gate: socket.socket = cleanup.enter_context(gate)
        self._module: socket.socket = cleanup.enter_context(module)
        reader, writer = os.pipe()
        self._ready: BinaryIO = cleanup.enter_context(os.fdopen(reader, "rb", buffering=0))
        self._ready_writer: BinaryIO = cleanup.enter_context(os.fdopen(writer, "wb", buffering=0))
        self.module_fd: int = module.fileno()
        self.ready_fd: int = writer

    def confirm(self, pid: int, executable: str, descriptor: int) -> None:
        import select

        self._module.close()
        self._ready_writer.close()
        readable, _, _ = select.select([self._ready], [], [], _BWRAP_PROOF_SECONDS)
        if not readable:
            raise TimeoutError("bwrap did not report that it started")
        if not self._ready.read(4096):
            raise ValueError("bwrap did not start")
        running = os.stat(f"/proc/{pid}/exe")
        if not os.path.samestat(running, os.stat(executable)):
            raise ValueError("The test container has a different executable")
        source = _gate_source_stat(str(os.getpid()), descriptor)
        _ = self._gate.send(_bwrap_proof(pid, running, source))


def _bwrap_gate_identity(pid: int, gate: str) -> GateParent:
    import select
    import socket
    import struct

    try:
        parent, session = _parent_and_session(pid)
        executable = resolve_bwrap()
        proof = _gate_source_descriptor(os.environ.get(GATE_BWRAP_PROOF_FD, ""))
        descriptor = _gate_source_descriptor(os.environ.get(GATE_PARENT_SOURCE_FD, ""))
        if str(parent) != gate or session != pid or executable is None or min(proof, descriptor) < 3:
            return UnverifiedGateParent()
        source = _source_stat(f"/proc/self/fd/{descriptor}")
        if not stat.S_ISREG(source.st_mode):
            return UnverifiedGateParent()
        expected = _bwrap_proof(pid, os.stat(executable), source)
        with socket.socket(fileno=os.dup(proof)) as channel:
            credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            sender, _, _ = struct.unpack("3i", credentials)
            if sender != parent:
                return UnverifiedGateParent()
            readable, _, _ = select.select([channel], [], [], _BWRAP_PROOF_SECONDS)
            if readable and channel.recv(len(expected) + 1, socket.MSG_PEEK) == expected:
                return VerifiedGateParentWithDescriptor(gate, descriptor, proof)
    except (OSError, IndexError, ValueError):
        pass
    return UnverifiedGateParent()


def _gate_identity() -> GateParent:
    parent = os.environ.get("GATE_PARENT_PID", "")
    if not parent:
        return UnverifiedGateParent()
    if sys.platform != "linux":
        return TrustedGateParent(parent)
    caller = os.getppid()
    if parent != str(caller):
        return _bwrap_gate_identity(caller, parent)
    identity = _gate_source_identity(parent)
    if isinstance(identity, UnverifiedGateParent) and _gate_command(parent):
        return VerifiedGateParentWithoutDescriptor(parent)
    return identity


def _remember_gate(parent: str) -> bool:
    state = sys.modules.setdefault("_devtools_checkout", ModuleType("_devtools_checkout"))
    if "test_gate_pidfd" not in state.__dict__:
        try:
            state.__dict__["test_gate_pidfd"] = os.pidfd_open(int(parent))
        except ProcessLookupError:
            return False
    return True


def gate_parent(consume: bool = False) -> GateParent:
    """Identify the gate parent and manage the source descriptor."""
    identity = _gate_identity()
    accepted = (isinstance(identity, TrustedGateParent)
                or (not isinstance(identity, UnverifiedGateParent) and _remember_gate(identity.pid)))
    if consume or not accepted:
        _ = os.environ.pop("GATE_PARENT_PID", None)
        _ = os.environ.pop(GATE_PARENT_SOURCE_FD, None)
        _ = os.environ.pop(GATE_BWRAP_PROOF_FD, None)
        if isinstance(identity, VerifiedGateParentWithDescriptor):
            os.close(identity.descriptor)
            if identity.bwrap_proof is not None:
                os.close(identity.bwrap_proof)
            identity = VerifiedGateParentWithoutDescriptor(identity.pid)
    elif isinstance(identity, VerifiedGateParentWithDescriptor):
        os.set_inheritable(identity.descriptor, False)
        if identity.bwrap_proof is not None:
            os.set_inheritable(identity.bwrap_proof, False)
    return identity if accepted else UnverifiedGateParent()


def _verified_gate() -> bool:
    """Check for a trusted parent or a parent proof that can pass through a fork."""
    import select

    state = sys.modules.get("_devtools_checkout")
    running_gate: object = state.__dict__.get("test_gate_pidfd") if state is not None else None
    if isinstance(running_gate, int):
        readable, _, _ = select.select([running_gate], [], [], 0)
        if readable:
            return False
        if "GATE_PARENT_PID" in os.environ:
            _ = gate_parent()
        return True
    return not isinstance(gate_parent(), UnverifiedGateParent)


def _launching_gate(parent: str, descriptor: int) -> bool:
    if descriptor >= 3:
        try:
            if stat.S_ISREG(_gate_source_stat(parent, descriptor).st_mode):
                return True
        except (OSError, ValueError):
            pass
    return _gate_command(parent)


def _descends_from_gate_module() -> bool:
    """Use the module's exec environment when a descendant replaces its environment."""
    pid = os.getppid()
    for _ in range(_GATE_ANCESTOR_LIMIT):
        if pid <= 1:
            break
        try:
            parent, session = _parent_and_session(pid)
        except (OSError, IndexError, ValueError):
            return False
        # The gate starts each module in a new session.
        if pid == session:
            try:
                with open(f"/proc/{pid}/environ", "rb") as source:
                    contents = source.read(_GATE_ENVIRONMENT_LIMIT)
                environment = dict(item.split(b"=", 1) for item in contents.split(b"\0")[:-1] if b"=" in item)
                parent_text = str(parent)
                expected = environment.get(b"GATE_PARENT_PID", b"")
                if expected == parent_text.encode():
                    raw = environment.get(os.fsencode(GATE_PARENT_SOURCE_FD), b"")
                    if _launching_gate(parent_text, _gate_source_descriptor(os.fsdecode(raw))):
                        return True
            except OSError:
                pass
        pid = parent
    return False


def _has_linux_test_scope() -> bool:
    if _descends_from_gate_module():
        return True
    try:
        unit = direct_test_unit(process_cgroup(os.getpid()))
        return bool(unit) and _direct_test_scope_enforces_deadline(unit)
    except OSError:
        return False


def within_test_limit() -> bool:
    """Identify a gate or a direct test scope that enforces a deadline."""
    return _verified_gate() or (sys.platform == "linux" and _has_linux_test_scope())


def process_cgroup(pid: int) -> str:
    with open(f"/proc/{pid}/cgroup", encoding="utf-8") as rows:
        return next((row[3:].strip() for row in rows if row.startswith("0::")), "")


def direct_test_unit(cgroup: str) -> str:
    import re

    unit = os.path.basename(cgroup)
    return unit if re.fullmatch(DIRECT_TEST_UNIT_PREFIX + r"[0-9a-f]{32}\.scope", unit) else ""


def _direct_test_scope_enforces_deadline(unit: str) -> bool:
    """Read the scope deadline and its termination signal from systemd."""
    import re
    import signal
    import subprocess

    path = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    result = subprocess.run(["busctl", "--user", "--timeout=5s", "get-property", SYSTEMD_SERVICE, path,
                             SYSTEMD_SERVICE + ".Scope", "RuntimeMaxUSec", "KillSignal"],
                            capture_output=True, text=True, check=False)
    limits = re.fullmatch(r"t ([0-9]+)\ni ([0-9]+)\n", result.stdout)
    return (result.returncode == 0 and limits is not None
            and 0 < int(limits[1]) < _SYSTEMD_INFINITE_RUNTIME and int(limits[2]) == signal.SIGKILL.value)

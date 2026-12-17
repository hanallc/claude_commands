"""Start a queued program in a private test scope."""
import os
from collections.abc import Sequence
from pathlib import Path
import secrets
import subprocess
import sys
from typing import final
from unittest import mock

from scripts.lib import atomic_file, process_stop
from scripts.build_queue import program_start
from scripts.build_queue.admission_wire import Owner


KERNEL_CGROUP_ROOT = Path("/sys/fs/cgroup")


def scope_from_membership(membership: str) -> Path:
    path = next(line[3:] for line in membership.splitlines() if line.startswith("0::"))
    return process_stop.CGROUP_ROOT / path.lstrip("/")


@final
class FixtureChildPidPipe:
    """Report a started child PID to the test through a private pipe."""

    def __init__(self) -> None:
        self.reader, self.writer = os.pipe()

    def publish(self, child: subprocess.Popen[bytes]) -> None:
        _ = os.write(self.writer, str(child.pid).encode())

    def receive(self) -> int:
        pid = int(os.read(self.reader, 64))
        if pid <= 0:
            raise AssertionError("the fixture did not report a positive child PID")
        return pid


@final
class PrivateScopeGuard:
    """Check that cleanup uses the scope created by the fixture."""

    def __init__(self, root: Path, private_slice: str) -> None:
        self.root = root
        self.private_slice = private_slice
        self.runner_scope = scope_from_membership(Path("/proc/self/cgroup").read_text())
        self.scope_markers: dict[str, Path] = {}
        self.write_text = Path.write_text

    def new_scope(self) -> tuple[str, Path]:
        unit = f"{self.private_slice.removesuffix('.slice')}_{secrets.token_hex(8)}.scope"
        marker = self.root / unit
        self.scope_markers[unit] = marker
        return unit, marker

    def expected_identity(self, scope: Path) -> tuple[int, int]:
        marker = self.scope_markers.get(scope.name)
        if (marker is None or not scope.is_relative_to(process_stop.CGROUP_ROOT)
                or scope.parent.name != self.private_slice or self.runner_scope.is_relative_to(scope)):
            raise AssertionError(f"cleanup requested a scope outside the fixture: {scope}")
        path, device, inode = marker.read_text().splitlines()
        if str(scope) != path:
            raise AssertionError(f"cleanup requested {scope}, but the fixture created {path}")
        return int(device), int(inode)

    def check_identity(self, scope: Path, status: os.stat_result, expected: tuple[int, int]) -> None:
        if (status.st_dev, status.st_ino) != expected:
            raise AssertionError(f"the fixture scope changed identity: {scope}")

    def owned_unit(self, scope: Path) -> str:
        """Return the name of the fixture unit at this path."""
        expected = self.expected_identity(scope)
        self.check_identity(scope, scope.stat(), expected)
        return scope.name

    def guarded_write(self, path: Path, data: str, encoding: str | None = None, errors: str | None = None,
                      newline: str | None = None) -> int:
        requested = Path(os.path.abspath(path))
        resolved = path.resolve()
        roots = (KERNEL_CGROUP_ROOT, process_stop.CGROUP_ROOT)
        if not any(candidate.is_relative_to(root) for candidate in (requested, resolved) for root in roots):
            return self.write_text(path, data, encoding=encoding, errors=errors, newline=newline)
        if requested != resolved:
            raise AssertionError(f"cleanup requested a cgroup alias: {path}")
        scope = resolved.parent
        expected = self.expected_identity(scope)
        directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.check_identity(scope, os.fstat(directory), expected)
            descriptor = os.open(resolved.name, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(descriptor, "w", encoding=encoding, errors=errors, newline=newline) as output:
                return output.write(data)
        finally:
            os.close(directory)


def private_scope_start() -> None:
    """Use the real startup rule with a private kernel path at its input boundary. The published sidecar, the
    exported step scope and the program record get the actual path back."""
    private_slice, unit, marker, *startup_argv = sys.argv[1:]
    if startup_argv[:1] != ["--scope-start"]:
        raise AssertionError("the private scope wrapper received another action")
    cgroup_path = Path("/proc/self/cgroup")
    actual = cgroup_path.read_text()
    scope = scope_from_membership(actual)
    if scope.name != unit or scope.parent.name != private_slice or scope.resolve(strict=True) != scope:
        raise AssertionError("the program did not enter the scope created for the fixture")
    status = scope.stat()
    _ = Path(marker).write_text(f"{scope}\n{status.st_dev}\n{status.st_ino}\n")
    read_text = Path.read_text
    publish = atomic_file.atomic_sample
    start_program = program_start.program_start

    def actual_path(value: str) -> str:
        return value.replace("/sys/fs/cgroup/builds.slice/", "/sys/fs/cgroup/", 1)

    def kernel_path(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == cgroup_path:
            return actual.replace("0::/", "0::/builds.slice/")
        return read_text(path, encoding=encoding, errors=errors)

    def publish_actual_path(path: Path, value: str) -> None:
        publish(path, actual_path(value))

    def start_in_actual_scope(record: Path, holder: Owner, argv: Sequence[str], *, scope: str = "") -> None:
        if program_start.STEP_SCOPE_ENV in os.environ:
            os.environ[program_start.STEP_SCOPE_ENV] = actual_path(os.environ[program_start.STEP_SCOPE_ENV])
        start_program(record, holder, argv, scope=actual_path(scope))

    with mock.patch.object(Path, "read_text", new=kernel_path), \
         mock.patch.object(atomic_file, "atomic_sample", side_effect=publish_actual_path), \
         mock.patch.object(program_start, "program_start", side_effect=start_in_actual_scope):
        raise SystemExit(program_start.main(startup_argv))

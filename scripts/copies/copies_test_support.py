"""Share private copy settings and remote removal fixtures."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
import unittest

from scripts.build_queue import admission_client, admission_protocol as wire
from scripts.copies import copies
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lint import memory_test_support


# copies.py run and a first step export these to their command. The fixture has its own runs.
CALLER_RUN_VARIABLES = (
    "BUILDLOG_GATE_TARGETS", "BUILDLOG_PREPARED_COPY", "COPIES_COMMAND_LEASE_FDS", "BUILDLOG_RUN",
    "BUILDLOG_FIRST_STEP_ASSIGNMENT", "BUILDLOG_FIRST_STEP_ROUTE", "BUILDLOG_FIRST_STEP_SINCE",
    "BUILDLOG_PLACEMENT_FILE", "BUILDLOG_PLACEMENT_EPISODE", "BUILDLOG_PLACEMENT_SIDECAR",
)


class AdmissionWaitReached(RuntimeError):
    """Stop a private caller after its first admission wait."""


@contextmanager
def stop_before_copy(test: unittest.TestCase, copy_root: Path) -> Generator[None]:
    """Check the real copy state when the private service makes the caller wait."""
    def observe(reply: wire.Wait) -> None:
        test.assertGreater(reply.snapshot.peak.bytes, 0)
        test.assertFalse(copy_root.exists(), f"the waiting caller created a copy: {copy_root}")
        test.assertEqual(list(copy_root.glob("*.lease.json")), [])
        raise AdmissionWaitReached("the private admission wait has no copy")

    with mock.patch.object(admission_client.WaitOutput, "__call__", new=staticmethod(observe)):
        yield


def copies_environment(root: Path, *, repository: str = "fixture") -> dict[str, str]:
    # Keep the keyword for callers that still pass it.
    del repository
    private = private_copy_config(root)
    configuration = Path(private.environment["COPIES_CONFIG"])
    _ = memory_test_support.write_config_fixture(configuration,
        "git_timeout_seconds=10\nguard_timeout_seconds=10\n")
    return {
        **private.environment,
        "HOME": str(root), "COPIES_CONFIG": str(configuration),
        "SCRATCH_ROOT": str(root / "scratch"), "SCRATCH_COPIES_ROOT": str(root / "copies"),
        "SCRATCH_HOLDS": str(root / "holds.json"),
    }


@contextmanager
def fake_remote_removal(mirrors: Sequence[copies.RemoteMirror]) -> Generator[mock.MagicMock]:
    for mirror in mirrors:
        copies.register_remote(mirror)
        with copies.remote_lease(mirror):
            pass

    def remove_record(mirror: copies.RemoteMirror) -> None:
        copies.remote_record_path(mirror).unlink()

    with mock.patch.object(copies, "remove_remote_mirror", side_effect=remove_record) as remove:
        yield remove


def mirror_arguments(mirror: copies.RemoteMirror, action: str) -> copies.CopyArguments:
    args = copies.CopyArguments()
    args.path, args.host, args.action = mirror.path, mirror.host, action
    args.owner, args.repository, args.session = mirror.owner, mirror.repository.name, mirror.session
    args.command = ["true"]
    return args


def publish_mirror(mirror: copies.RemoteMirror) -> int:
    copies.register_remote(mirror)
    return copies.mirror_run(mirror_arguments(mirror, "mirror-receive"))

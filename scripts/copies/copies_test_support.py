"""Share private copy settings and remote removal fixtures."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
import shutil
from unittest import mock
import unittest

from scripts.copies import remote_copy_records
from scripts.build_targets.target_config import lane_key
from scripts.copies import copies
from scripts.lib import build_folders, conf, folder_publication
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lint import memory_test_support


# Remove the caller's placement from fixtures that use a private queue.
CALLER_RUN_VARIABLES = (
    *copies.CALLER_ROUTE_VARIABLES, "COPIES_COMMAND_LEASE_FDS", "BUILDLOG_RUN", "GATE_GUEST_PARENT_PID",
)


def copy_fixture_snapshot(source: Path, destination: Path, *, symlinks: bool = True,
                          omit_root: tuple[str, ...] = ()) -> None:
    """Copy a fixture without its publication locks or records."""
    source_path = str(source)

    def ignore(folder: str, names: list[str]) -> set[str]:
        excluded = {build_folders.FIXTURE_PUBLICATION_DIR}
        if folder == source_path:
            excluded.update(omit_root)
        return excluded.intersection(names)

    _ = shutil.copytree(source, destination, symlinks=symlinks, ignore=ignore)


def snapshot_folder(copy_root: Path) -> Path:
    """Name the first admission snapshot folder below a private build root."""
    return copy_root / "claude/main/copies-source"


def copy_folders(copy_root: Path) -> list[Path]:
    """List build root entries other than the admission snapshot, its parents and its claim locks."""
    if not copy_root.exists():
        return []
    snapshot = snapshot_folder(copy_root)
    parents = snapshot.parents[:2]
    entries = [path for folder in (copy_root, *reversed(parents)) if folder.is_dir() for path in folder.iterdir()]
    return sorted(path for path in entries if path not in parents and path.name != ".build-claim-locks"
                  and not (path.parent == snapshot.parent and path.name.startswith(snapshot.name)))


class AdmissionWaitReached(RuntimeError):
    """Stop a private caller after its first admission wait."""


@contextmanager
def stop_before_copy(test: unittest.TestCase, copy_root: Path) -> Generator[None]:
    """Check the real copy state when the private service makes the caller wait."""
    from scripts.build_queue import admission_client, admission_protocol as wire

    def observe(reply: wire.Wait) -> None:
        test.assertGreater(reply.snapshot.peak.bytes, 0)
        test.assertEqual(copy_folders(copy_root), [], "the waiting caller created a copy")
        raise AdmissionWaitReached("the private admission wait has no copy")

    with mock.patch.object(admission_client.WaitOutput, "__call__", new=staticmethod(observe)):
        yield


def copies_environment(root: Path, *, repository: str = "",
                       configuration: Path | None = None) -> dict[str, str]:
    private = private_copy_config(root, configuration=configuration)
    config = Path(private.environment["CONF_DIR"])
    copies = config / "copies.conf"
    _ = memory_test_support.write_config_fixture(copies,
        "git_timeout_seconds=10\nguard_timeout_seconds=10\n")
    if repository:
        key = lane_key("natedev", repository)
        # The client uses its config folder. AdmissionFixture uses the fixture root.
        for folder in dict.fromkeys((config, root)):
            registry = folder / "build_targets.conf"
            if not registry.exists() or key not in conf.settings(registry.read_text()):
                _ = memory_test_support.write_config_fixture(registry, f"{key}=99\n")
    return {
        **private.environment,
        "HOME": str(root),
        "SCRATCH_ROOT": str(root / "scratch"), "SCRATCH_COPIES_ROOT": str(root / "copies"),
        "SCRATCH_HOLDS": str(root / "holds.json"),
        # The borrower scan reads both session roots, so neither can be the live one.
        "SESSION_TEMP_ROOT": str(root / "session"), "SESSION_FORMER_ROOT": str(root / "former-session"),
    }


@contextmanager
def fake_remote_removal(mirrors: Sequence[remote_copy_records.RemoteMirror]) -> Generator[mock.MagicMock]:
    for mirror in mirrors:
        copies.register_remote(mirror)
        with copies.remote_lease(mirror):
            pass

    def remove_record(mirror: remote_copy_records.RemoteMirror) -> None:
        remote_copy_records.remote_record_path(mirror).unlink()

    with mock.patch.object(copies, "remove_remote_mirror", side_effect=remove_record) as remove:
        yield remove


def activate_fixture_receive(root: Path) -> None:
    """Prepare the private publication directory for a fixture."""
    state = folder_publication.publication_state((root,))
    if folder_publication.FIXTURE_PUBLICATION_DIR not in state.parts or not state.is_relative_to(root):
        raise ValueError(f"{state}: expected private fixture state under {root}")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)


def mirror_arguments(mirror: remote_copy_records.RemoteMirror, action: str) -> copies.CopyArguments:
    args = copies.CopyArguments()
    args.path, args.host, args.action = mirror.path, mirror.host, action
    args.owner, args.repository, args.session = mirror.owner, mirror.repository.name, mirror.session
    args.command = ["true"]
    return args


def publish_mirror(mirror: remote_copy_records.RemoteMirror) -> int:
    copies.register_remote(mirror)
    return copies.mirror_run(mirror_arguments(mirror, "mirror-receive"))

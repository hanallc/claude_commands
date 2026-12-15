"""A publication lock file stays only while a process holds it."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import final, override
from unittest import mock

from scripts.copies import copies
from scripts.lib import build_folder_lock, build_folders, folder_publication
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.git_test_support import commit_repository


@final
class PublicationLockFileTests(unittest.TestCase):
    state: Path = Path()
    prefixes: Path = Path()

    @override
    def setUp(self) -> None:
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefixes = self.state / "prefixes"

    @contextmanager
    def hold(self, name: str, *, exclusive: bool) -> Generator[int]:
        with folder_publication.publication_lock(self.state, self.prefixes / name, exclusive=exclusive, wait=False,
                                                 busy=BlockingIOError("held")) as descriptor:
            yield descriptor

    def lock_files(self) -> list[str]:
        return sorted(path.name for path in self.prefixes.glob("*.lock"))

    def test_release_removes_the_lock_file_that_no_process_holds(self) -> None:
        with self.hold("a", exclusive=True):
            self.assertEqual(self.lock_files(), ["a.lock"])
        self.assertEqual(self.lock_files(), [])

    def test_release_keeps_the_lock_file_of_a_second_shared_holder(self) -> None:
        with self.hold("a", exclusive=False):
            with self.hold("a", exclusive=False):
                pass
            self.assertEqual(self.lock_files(), ["a.lock"])
        self.assertEqual(self.lock_files(), [])

    def test_release_keeps_the_lock_file_that_an_inherited_descriptor_holds(self) -> None:
        with self.hold("a", exclusive=True) as descriptor:
            inherited = os.dup(descriptor)
        try:
            self.assertEqual(self.lock_files(), ["a.lock"])
            with self.assertRaises(BlockingIOError), self.hold("a", exclusive=False):
                pass
        finally:
            os.close(inherited)

    def test_acquire_retries_a_lock_file_that_a_release_removed(self) -> None:
        take = build_folder_lock.take_lock
        calls: list[int] = []

        def remove_first(descriptor: int, mode: int, timing: build_folder_lock.ProbeTiming) -> bool:
            calls.append(descriptor)
            if len(calls) == 1:
                (self.prefixes / "a.lock").unlink()
            return take(descriptor, mode, timing)

        with mock.patch.object(build_folder_lock, "take_lock", remove_first), self.hold("a", exclusive=True) as descriptor:
            self.assertEqual(len(calls), 2)
            self.assertTrue(os.path.samestat(os.fstat(descriptor), (self.prefixes / "a.lock").stat()))

    def test_second_copy_source_waits_for_publication_cleanup(self) -> None:
        root = self.state.resolve()
        configuration = private_copy_config(root)
        with mock.patch.dict(os.environ, configuration.environment):
            repository = root / "repo"
            repository.mkdir()
            _ = subprocess.run(["git", "init", "-q", repository], check=True, timeout=10)
            _ = (repository / "fixture").write_text("snapshot\n")
            policy = copies.CommittedSource(commit_repository(repository, "Add the fixture"))
            with copies.requested_source(repository, policy, copies.NO_MERGE) as first:
                self.assertEqual((first / "fixture").read_text(), "snapshot\n")
            self.assertFalse(first.parent.exists())

            build = build_folders.build_root()
            state = folder_publication.publication_state((build,), paths=(first.parent,))
            key = folder_publication.PublicationKey(build, (first.parent.name,))
            lock = folder_publication.publication_lock_path(state, key).with_suffix(".lock")
            self.assertFalse(lock.exists())
            make_folder = build_folders.tool_folder
            flock = fcntl.flock
            refused_modes: list[int] = []

            @contextmanager
            def tool_folder(tool: str, parent: Path | None = None, *,
                            command_use: build_folders.CommandFolderUse, detached_removal: bool) -> Generator[Path]:
                # The copies source asks for the removal service. The fixture removes its folder in the process.
                self.assertTrue(detached_removal)
                with make_folder(tool, parent, command_use=command_use) as folder, lock.open("a+b") as cleanup:
                    self.assertEqual(folder, first.parent)
                    flock(cleanup.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                    def finish_cleanup(descriptor: int, mode: int) -> None:
                        try:
                            flock(descriptor, mode)
                        except BlockingIOError:
                            self.assertTrue(os.path.samestat(os.fstat(descriptor), os.fstat(cleanup.fileno())))
                            refused_modes.append(mode)
                            lock.unlink()
                            cleanup.close()
                            raise

                    with mock.patch.object(fcntl, "flock", finish_cleanup):
                        yield folder

            with (mock.patch.object(build_folders, "tool_folder", tool_folder),
                  copies.requested_source(repository, policy, copies.NO_MERGE) as second):
                self.assertEqual(second, first)
                self.assertEqual((second / "fixture").read_text(), "snapshot\n")
            self.assertEqual(refused_modes, [fcntl.LOCK_SH | fcntl.LOCK_NB])
            self.assertFalse(second.parent.exists())
            self.assertFalse(lock.exists())

    def test_prune_counts_then_removes_only_the_unheld_lock_files(self) -> None:
        self.prefixes.mkdir()
        for name in ("a", "b", "c"):
            (self.prefixes / f"{name}.lock").touch()
        (self.prefixes / "note.txt").touch()
        _ = (self.prefixes / "marked.lock").write_bytes(b"data")
        with open(self.prefixes / "b.lock", "rb") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_SH)
            counted = folder_publication.prune_unheld_locks(self.state, apply=False)
            self.assertEqual((counted.unheld, counted.held), (2, 1))
            self.assertEqual(self.lock_files(), ["a.lock", "b.lock", "c.lock", "marked.lock"])
            pruned = folder_publication.prune_unheld_locks(self.state, apply=True)
            self.assertEqual((pruned.unheld, pruned.held), (2, 1))
            self.assertEqual(self.lock_files(), ["b.lock", "marked.lock"])
        self.assertTrue((self.prefixes / "note.txt").is_file())

    def test_prune_with_a_limit_stops_after_that_many_files(self) -> None:
        self.prefixes.mkdir()
        for name in ("a", "b", "c"):
            (self.prefixes / f"{name}.lock").touch()
        pruned = folder_publication.prune_unheld_locks(self.state, apply=True, limit=2)
        self.assertEqual(pruned.unheld, 2)
        self.assertEqual(len(self.lock_files()), 1)

    def test_prune_of_a_state_with_no_prefixes_counts_nothing(self) -> None:
        pruned = folder_publication.prune_unheld_locks(self.state, apply=True)
        self.assertEqual((pruned.unheld, pruned.held), (0, 0))


if __name__ == "__main__":
    _ = unittest.main()

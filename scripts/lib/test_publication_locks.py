"""A publication lock file stays only while a process holds it."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from contextvars import Context
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from typing import final, override
from unittest import mock

from scripts.copies import copies
from scripts.lib import build_folder_lock, build_folders, folder_publication
from scripts.lib.build_copies_test_support import private_copy_config
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


PROBE_HELD = 3


@final
class WaitClock:
    """A clock that moves only when the lock code waits."""

    def __init__(self, during_first_wait: Callable[[], None] = lambda: None) -> None:
        self.waits: list[float] = []
        self.during_first_wait = during_first_wait

    def monotonic(self) -> float:
        return sum(self.waits)

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if len(self.waits) == 1:
            self.during_first_wait()

    @contextmanager
    def installed(self) -> Generator[None]:
        clock = SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep)
        with mock.patch.object(build_folder_lock, "time", clock), mock.patch.object(folder_publication, "time", clock):
            yield


def lock_for_removal(lock: Path) -> int:
    """Lock a free lock file exclusively, as a release does before it removes the file."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return descriptor


def finish_removal(lock: Path, descriptor: int) -> None:
    lock.unlink()
    os.close(descriptor)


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

    def test_a_held_name_names_its_holder_and_the_asking_call(self) -> None:
        # List 2887: a refusal that names only the key cannot prove which process held the name.
        key = folder_publication.PublicationKey(Path("/fixture/repository"), ())
        with self.hold("named", exclusive=True):
            with self.assertRaises(folder_publication.PublicationNameHeld) as raised:
                with folder_publication.publication_lock(self.state, self.prefixes / "named", exclusive=False, wait=False,
                                                         busy=folder_publication.PublicationNameHeld(key)):
                    pass
        text = str(raised.exception)
        self.assertTrue(text.startswith("/fixture/repository: the staff publication name is held; "), text)
        self.assertIn(f"held by pid {os.getpid()} (exclusive): ", text)
        self.assertIn("; shared use asked by test_publication_locks.py:", text)
        self.assertIs(raised.exception.key, key)

    def test_a_shared_request_waits_for_a_momentary_exclusive_hold(self) -> None:
        lock = self.prefixes / "a.lock"
        descriptor = lock_for_removal(lock)
        clock = WaitClock(lambda: finish_removal(lock, descriptor))
        with clock.installed(), self.hold("a", exclusive=False) as held:
            self.assertTrue(os.path.samestat(os.fstat(held), lock.stat()))
        self.assertEqual(len(clock.waits), 1)

    def test_a_shared_request_is_refused_after_the_probe_limit(self) -> None:
        key = folder_publication.PublicationKey(Path("/fixture/repository"), ())
        clock = WaitClock()
        with (self.hold("a", exclusive=True), clock.installed(),
              self.assertRaises(folder_publication.PublicationNameHeld) as raised,
              folder_publication.publication_lock(self.state, self.prefixes / "a", exclusive=False, wait=False,
                                                  busy=folder_publication.PublicationNameHeld(key))):
            pass
        self.assertAlmostEqual(clock.monotonic(), folder_publication.probe_timing().wait_seconds)
        self.assertRegex(str(raised.exception),
                         r"\A/fixture/repository: the staff publication name is held; "
                         + rf"held by pid {os.getpid()} \(exclusive\): .+; "
                         + r"shared use asked by test_publication_locks\.py:\d+ "
                         + r"test_a_shared_request_is_refused_after_the_probe_limit\Z")

    def test_an_exclusive_request_is_refused_without_a_wait(self) -> None:
        clock = WaitClock()
        with (self.hold("a", exclusive=False), clock.installed(),
              mock.patch.object(folder_publication, "probe_timing") as settings):
            with self.assertRaises(BlockingIOError), self.hold("a", exclusive=True):
                pass
        self.assertEqual(clock.waits, [])
        settings.assert_not_called()

    def test_a_free_lock_reads_no_settings(self) -> None:
        with mock.patch.object(folder_publication, "probe_timing") as settings, self.hold("a", exclusive=False):
            pass
        settings.assert_not_called()

    def check_fixture(self) -> tuple[Path, folder_publication.PublicationName, Path]:
        """Give a run folder, its name and the lock path of its shared parent."""
        root = self.state.resolve()
        self.enterContext(mock.patch.dict(os.environ, private_copy_config(root).environment))
        build = build_folders.build_root()
        run = build / "test-runs" / "run"
        run.mkdir(parents=True)
        state = folder_publication.publication_state((build,), paths=(run,))
        parent = folder_publication.publication_lock_path(
            state, folder_publication.PublicationKey(build, (run.parent.name,)))
        return state, folder_publication.PublicationName(build, run), parent.with_name(parent.name + ".lock")

    def test_check_mode_waits_for_a_momentary_hold_of_a_shared_parent(self) -> None:
        _, name, lock = self.check_fixture()
        descriptor = lock_for_removal(lock)
        clock = WaitClock(lambda: finish_removal(lock, descriptor))
        with clock.installed(), build_folders.hold_publication_names((name,), check_only=True):
            self.assertFalse(lock.exists())
        self.assertEqual(len(clock.waits), 1)

    def test_check_mode_refuses_a_held_name_without_a_wait(self) -> None:
        state, name, _ = self.check_fixture()
        key = folder_publication.verify_publication_name(name).key
        path = folder_publication.publication_lock_path(state, key)
        descriptor = lock_for_removal(path.with_name(path.name + ".lock"))
        _ = self.addCleanup(os.close, descriptor)
        clock = WaitClock()
        with (clock.installed(), self.assertRaises(build_folders.PublicationNameHeld),
              build_folders.hold_publication_names((name,), check_only=True)):
            pass
        self.assertEqual(clock.waits, [])

    def test_check_mode_refuses_a_name_that_changed_during_the_wait(self) -> None:
        _, name, lock = self.check_fixture()
        descriptor = lock_for_removal(lock)

        def remove_run() -> None:
            name.path.rmdir()
            finish_removal(lock, descriptor)

        with (WaitClock(remove_run).installed(),
              self.assertRaisesRegex(build_folders.PublicationNameHeld, "the publication name changed during lock"),
              build_folders.hold_publication_names((name,), check_only=True)):
            pass

    def test_check_mode_waits_for_a_momentary_hold_of_the_root_record(self) -> None:
        state, name, _ = self.check_fixture()
        lock = state / "roots.lock"
        descriptor = lock_for_removal(lock)
        clock = WaitClock(lambda: finish_removal(lock, descriptor))
        with clock.installed(), build_folders.hold_publication_names((name,), check_only=True):
            self.assertFalse(lock.exists())
        self.assertEqual(len(clock.waits), 1)

    @contextmanager
    def lock_file_changes(self, lock: Path, changes: int) -> Generator[tuple[WaitClock, list[int]]]:
        """Replace the lock file before each of the first tries. Each try takes a part of the probe limit."""
        take = build_folder_lock.take_lock
        step = folder_publication.probe_timing().wait_seconds / 4
        clock = WaitClock()
        tries: list[int] = []

        def replace_then_take(descriptor: int, mode: int, timing: build_folder_lock.LockTiming) -> bool:
            tries.append(descriptor)
            if len(tries) <= changes:
                clock.waits.append(step)
                lock.unlink()
                lock.touch()
            return take(descriptor, mode, timing)

        with clock.installed(), mock.patch.object(build_folder_lock, "take_lock", replace_then_take):
            yield clock, tries

    def test_a_shared_request_stops_at_the_limit_while_its_lock_file_changes(self) -> None:
        with self.lock_file_changes(self.prefixes / "a.lock", 20) as (_, tries):
            with self.assertRaises(BlockingIOError), self.hold("a", exclusive=False):
                pass
        # The limit starts at the first change, and each later try takes one of its four parts.
        self.assertEqual(len(tries), 5)

    def test_check_mode_stops_at_the_limit_while_a_lock_file_changes(self) -> None:
        _, name, lock = self.check_fixture()
        lock.parent.mkdir(parents=True)
        lock.touch()
        with self.lock_file_changes(lock, 20) as (_, tries):
            with (self.assertRaises(build_folders.PublicationNameHeld),
                  build_folders.hold_publication_names((name,), check_only=True)):
                pass
        self.assertEqual(len(tries), 5)

    def test_an_exclusive_request_uses_the_current_file_after_many_changes(self) -> None:
        with self.lock_file_changes(self.prefixes / "a.lock", 20) as (_, tries), self.hold("a", exclusive=True):
            self.assertEqual(len(tries), 21)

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

        def remove_first(descriptor: int, mode: int, timing: build_folder_lock.LockTiming) -> bool:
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
            key = folder_publication.PublicationKey(build, first.parent.relative_to(build).parts)
            lock = folder_publication.publication_lock_path(state, key).with_suffix(".lock")
            self.assertFalse(lock.exists())
            make_folder = build_folders.tool_folder
            flock = fcntl.flock
            refused_modes: list[int] = []

            @contextmanager
            def tool_folder(tool: str, parent: Path | None = None, *,
                            command_use: build_folders.CommandFolderUse, detached_removal: bool) -> Generator[Path]:
                # The copies source asks for the removal service.
                self.assertTrue(detached_removal)
                # The first run's cleanup still holds the name when the second run allocates it.
                with ExitStack() as scope, lock.open("a+b") as cleanup:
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
                        folder = scope.enter_context(make_folder(tool, parent, command_use=command_use))
                    self.assertEqual(folder, first.parent)
                    yield folder

            with (mock.patch.object(build_folders, "tool_folder", tool_folder),
                  copies.requested_source(repository, policy, copies.NO_MERGE) as second):
                self.assertEqual(second, first)
                self.assertEqual((second / "fixture").read_text(), "snapshot\n")
            self.assertEqual(refused_modes, [fcntl.LOCK_EX | fcntl.LOCK_NB])
            self.assertFalse(second.parent.exists())
            self.assertFalse(lock.exists())

    def probe_name(self, folder: Path) -> int:
        """Try the folder's publication name from a second process; return its exit status."""
        source = (
            "import sys\n"
            "from pathlib import Path\n"
            "from scripts.lib import build_folders\n"
            "try:\n"
            "    with build_folders.hold_publication_names(build_folders.path_change_names((Path(sys.argv[1]),))):\n"
            "        pass\n"
            "except build_folders.PublicationNameHeld:\n"
            "    sys.exit(PROBE_HELD)\n"
        ).replace("PROBE_HELD", str(PROBE_HELD))
        package = Path(__file__).resolve().parents[2]
        environment = {**os.environ, "PYTHONPATH": str(package)}
        probe = subprocess.run([sys.executable, "-c", source, str(folder)], env=environment, cwd=package,
                               capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        if probe.returncode not in (0, PROBE_HELD):
            raise AssertionError(probe.stderr)
        return probe.returncode

    def test_copy_source_name_stays_held_until_the_source_is_ready(self) -> None:
        """A second process cannot take the copy source name between allocation and preparation (List 2887)."""
        root = self.state.resolve()
        configuration = private_copy_config(root)
        with mock.patch.dict(os.environ, configuration.environment):
            repository = root / "repo"
            repository.mkdir()
            _ = subprocess.run(["git", "init", "-q", repository], check=True, timeout=10)
            _ = (repository / "fixture").write_text("snapshot\n")
            policy = copies.CommittedSource(commit_repository(repository, "Add the fixture"))
            make_folder = build_folders.tool_folder
            probes: list[int] = []

            @contextmanager
            def tool_folder(tool: str, parent: Path | None = None, *,
                            command_use: build_folders.CommandFolderUse, detached_removal: bool) -> Generator[Path]:
                # The copies source asks for the removal service. The fixture removes its folder in the process.
                self.assertTrue(detached_removal)
                with make_folder(tool, parent, command_use=command_use) as folder:
                    probes.append(self.probe_name(folder))
                    yield folder

            with (mock.patch.object(build_folders, "tool_folder", tool_folder),
                  copies.requested_source(repository, policy, copies.NO_MERGE) as tree):
                self.assertEqual((tree / "fixture").read_text(), "snapshot\n")
            self.assertEqual(probes, [PROBE_HELD])
            self.assertEqual(self.probe_name(tree.parent), 0)

    def test_a_tool_folder_and_a_checkout_hold_wait_for_each_other(self) -> None:
        root = self.state.resolve()
        with mock.patch.dict(os.environ, private_copy_config(root).environment):
            checkout = build_folders.worktree_path("origin", "alpha", "probe")
            checkout.mkdir(parents=True)
            parent = build_folders.output_path("origin", "alpha", "probe")
            parent.mkdir(parents=True)
            for held, wanted in (
                    (lambda: build_folders.hold_checkout_publication(checkout),
                     lambda: build_folders.tool_folder("copies-source", parent)),
                    (lambda: build_folders.hold_path_changes((parent / "copies-source",)),
                     lambda: build_folders.hold_checkout_publication(checkout))):
                other, holder = Context(), ExitStack()
                _ = other.run(lambda: holder.enter_context(held()))

                def release(_seconds: float) -> None:
                    other.run(holder.close)

                with (self.subTest(holder=held),
                      mock.patch.object(time, "sleep", side_effect=release) as sleep,
                      wanted() as folder):
                    sleep.assert_called_once()
                    self.assertIn(folder, (None, parent / "copies-source"))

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

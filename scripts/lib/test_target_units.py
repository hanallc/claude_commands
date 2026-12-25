"""List 6333: the unit rule lists only units that no build can use again, and holds the Cargo locks while it reads."""

from __future__ import annotations

import ast
from contextlib import redirect_stdout
import fcntl
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import override

from scripts.lib import target_units
from scripts.lib.target_units import LOCK_NAMES, TargetBusy, UnusedUnits
from scripts.lib.test_target_leftovers import touch, write_fingerprint

SOURCE = Path(target_units.__file__)
CROSS = "x86_64-pc-windows-gnu/debug"
TAKE_LOCK = "import fcntl, sys; fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)"


def can_take(lock: Path) -> bool:
    """Tell whether a second process can take a lock now."""
    return subprocess.run([sys.executable, "-c", TAKE_LOCK, str(lock)], capture_output=True, check=False).returncode == 0


def run_list(*arguments: str, script: Path = SOURCE) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", "-S", str(script), *arguments], capture_output=True, text=True, check=False)


class LockProbe(io.StringIO):
    """An output that records, for each write, whether a second process can take a lock."""

    def __init__(self, lock: Path) -> None:
        super().__init__()
        self.lock: Path = lock
        self.free: list[bool] = []

    @override
    def write(self, s: str, /) -> int:
        self.free.append(can_take(self.lock))
        return super().write(s)


class TargetUnitTests(unittest.TestCase):
    target: Path = Path()

    @override
    def setUp(self) -> None:
        self.target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "target"
        _ = touch(self.target / "debug/.cargo-lock", 100)

    def unit(self, relative: str, at: int, own: int, dependencies: tuple[int, ...] = ()) -> Path:
        """Write one unit with a record. The path is relative to the target, without the build folder."""
        profile, package, name = relative.rsplit("/", 2)
        unit = self.target / profile / "build" / package / name
        _ = touch(unit / "out/lib.rlib", at)
        os.utime(unit, (at, at))
        write_fingerprint(unit, own, dependencies)
        return unit

    def old_and_new(self, package: str, own: int, dependencies: tuple[int, ...] = (), profile: str = "debug") -> Path:
        """Write an old unit and the newest unit of one package, and give the old one."""
        old = self.unit(f"{profile}/{package}/00000000000000aa", 1000, own, dependencies)
        _ = self.unit(f"{profile}/{package}/00000000000000bb", 2000, own + 1)
        return old

    def found(self, cutoff: float = 3000) -> UnusedUnits:
        found = target_units.unused_units(self.target, cutoff)
        assert isinstance(found, UnusedUnits)
        return found

    def paths(self, cutoff: float = 3000) -> list[Path]:
        found = self.found(cutoff)
        self.assertEqual(found.unknown, ())
        return [unit.path for unit in found.units]

    def test_passes_find_each_unit_that_needs_an_unused_unit(self) -> None:
        first = self.old_and_new("first", 10, (404,))
        second = self.old_and_new("second", 20, (10,))
        third = self.old_and_new("third", 30, (20,))
        _ = self.old_and_new("used", 40, (11,))
        self.assertEqual(self.paths(), [first, second, third])

    def test_the_newest_unit_of_a_package_stays_after_each_pass(self) -> None:
        base = self.old_and_new("base", 10, (404,))
        app = self.unit("debug/app/00000000000000aa", 900, 20, (10,))
        newest = self.unit("debug/app/00000000000000bb", 1000, 30, (10,))
        tie = self.unit("debug/app/00000000000000cc", 1000, 40, (10,))
        only = self.unit("debug/only/00000000000000aa", 900, 50, (404,))
        self.assertEqual(self.paths(), [app, base])
        for kept in (newest, tie, only):
            self.assertNotIn(kept, self.paths())

    def test_a_unit_younger_than_the_cutoff_stays_and_so_does_its_user(self) -> None:
        young = self.old_and_new("base", 10, (404,))
        user = self.unit("debug/app/00000000000000aa", 500, 20, (10,))
        _ = self.unit("debug/app/00000000000000bb", 2000, 30)
        self.assertEqual(self.paths(cutoff=1000), [])
        self.assertEqual(self.paths(cutoff=1001), [user, young])

    def test_a_unit_without_a_record_stays(self) -> None:
        old = self.old_and_new("base", 10, (404,))
        shutil.rmtree(old / "fingerprint")
        os.utime(old, (1000, 1000))
        self.assertEqual(self.paths(), [])

    def test_an_unknown_record_keeps_each_unit_of_each_profile_that_uses_it(self) -> None:
        for profile in (CROSS, "release"):
            _ = touch(self.target / profile / ".cargo-lock", 100)
        host = self.old_and_new("base", 10, (404,))
        cross = self.old_and_new("base", 20, (404,), CROSS)
        release = self.old_and_new("base", 30, (404,), "release")
        self.assertEqual(self.paths(), [host, release, cross])
        _ = (host.with_name("00000000000000bb") / "fingerprint/lib-proof.json").write_text("{")
        found = self.found()
        self.assertEqual([unit.path for unit in found.units], [release])
        self.assertEqual([profile.path for profile in found.unknown], [self.target / "debug", self.target / CROSS])
        self.assertIn(str(host.with_name("00000000000000bb")), found.unknown[0].reason)

    def test_an_unknown_record_of_a_target_build_keeps_no_host_unit(self) -> None:
        _ = touch(self.target / CROSS / ".cargo-lock", 100)
        host = self.old_and_new("base", 10, (404,))
        cross = self.old_and_new("base", 20, (404,), CROSS)
        _ = (cross / "fingerprint/lib-proof.json").write_text("{")
        self.assertEqual([unit.path for unit in self.found().units], [host])

    def test_a_target_build_unit_goes_after_its_host_unit(self) -> None:
        _ = touch(self.target / CROSS / ".cargo-lock", 100)
        host = self.old_and_new("macro", 10, (404,))
        cross = self.old_and_new("app", 20, (10,), CROSS)
        self.assertEqual(self.paths(), [host, cross])
        write_fingerprint(host, 10)
        self.assertEqual(self.paths(), [])

    def test_a_folder_that_the_rule_cannot_read_keeps_each_unit(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        closed = self.target / "debug/build/closed"
        closed.mkdir()
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        found = self.found()
        self.assertEqual((found.units, len(found.unknown)), ((), 1))

    def test_a_link_in_place_of_a_folder_or_record_is_not_followed(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        build = self.target / "debug/build"
        for place in (build, build / "app", old, old / "fingerprint", old / "fingerprint/lib-proof.json"):
            with self.subTest(place.name):
                away = self.target.parent / "away"
                _ = place.rename(away)
                place.symlink_to(away)
                found = self.found()
                self.assertEqual((found.units, len(found.unknown)), ((), 1))
                self.assertIn("is a symbolic link", found.unknown[0].reason)
                place.unlink()
                _ = away.rename(place)
        os.utime(old, (1000, 1000))
        os.utime(old / "fingerprint", (1000, 1000))
        self.assertEqual(self.paths(), [old])

    def test_a_linked_host_profile_keeps_each_unit_of_a_target_build(self) -> None:
        _ = touch(self.target / CROSS / ".cargo-lock", 100)
        cross = self.old_and_new("app", 20, (404,), CROSS)
        self.assertEqual(self.paths(), [cross])
        host = self.target / "debug"
        away = self.target.parent / "away"
        _ = host.rename(away)
        host.symlink_to(away)
        found = self.found()
        self.assertEqual(found.units, ())
        self.assertEqual([(profile.path, profile.reason) for profile in found.unknown],
                         [(self.target / CROSS, f"{host} is a symbolic link")])

    def test_a_linked_lock_makes_the_target_busy(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        lock = self.target / "release/.cargo-lock"
        lock.parent.mkdir()
        lock.symlink_to(touch(self.target.parent / "away/.cargo-lock", 100))
        self.assertEqual(target_units.unused_units(self.target, 3000), TargetBusy(lock))

    def test_a_linked_profile_lists_nothing(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        release = self.target / "release"
        _ = touch(release / ".cargo-lock", 100)
        linked = self.old_and_new("app", 30, (404,), "release")
        self.assertEqual(self.paths(), [old, linked])
        away = self.target.parent / "away"
        _ = release.rename(away)
        release.symlink_to(away)
        self.assertEqual(self.paths(), [old])

    def test_a_target_that_cannot_be_read_raises_an_error(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        self.addCleanup(self.target.chmod, 0o755)
        # The second mode can list the folder and not enter it.
        for mode in (0, 0o400):
            with self.subTest(oct(mode)):
                self.target.chmod(mode)
                with self.assertRaises(PermissionError):
                    _ = target_units.unused_units(self.target, 3000)
                result = run_list("list", str(self.target), "--unused-days", "2")
                self.assertEqual((result.returncode, result.stdout, len(result.stderr.splitlines())), (2, "", 1))
                self.assertIn(str(self.target), result.stderr)

    def test_a_record_with_too_many_levels_keeps_each_unit(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        _ = (old / "fingerprint/lib-proof.json").write_text("[" * 200_000)
        found = self.found()
        self.assertEqual((found.units, len(found.unknown)), ((), 1))
        self.assertIn(f"cannot read a Cargo record of {old}", found.unknown[0].reason)

    def test_a_link_in_a_unit_adds_no_size_and_no_time(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        [before] = self.found().units
        outside = touch(self.target.parent / "outside/large", 2500)
        _ = outside.write_bytes(b"x" * 2**20)
        for name, place in (("file", outside), ("folder", outside.parent)):
            (old / "out" / name).symlink_to(place)
            os.utime(old / "out" / name, (1000, 1000), follow_symlinks=False)
        os.utime(old / "out", (1000, 1000))
        [after] = self.found().units
        self.assertEqual(after.newest, before.newest)
        self.assertLess(after.size, before.size + 2**20)

    def test_a_linked_target_or_a_file_is_no_target(self) -> None:
        link = self.target.with_name("link")
        link.symlink_to(self.target)
        for path in (link, self.target / "debug/.cargo-lock", self.target / "missing"):
            with self.subTest(path.name), self.assertRaises(NotADirectoryError):
                _ = target_units.unused_units(path, 3000)

    def test_a_file_with_two_names_counts_one_time(self) -> None:
        first = self.old_and_new("first", 10, (404,))
        second = self.old_and_new("second", 20, (404,))
        apart = [unit.size for unit in self.found().units]
        file = first / "out/lib.rlib"
        blocks = file.lstat().st_blocks * 512
        self.assertGreater(blocks, 0)
        for name in (first / "out/again.rlib", second / "out/lib.rlib"):
            name.unlink(missing_ok=True)
            name.hardlink_to(file)
        for unit in (first, second):
            os.utime(unit / "out", (1000, 1000))
        self.assertEqual([unit.size for unit in self.found().units], [apart[0], apart[1] - blocks])

    def test_each_held_cargo_lock_makes_the_target_busy(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        first = self.target / "debug/.cargo-lock"
        for name in LOCK_NAMES:
            with self.subTest(name):
                lock = self.target / "release" / name
                _ = touch(lock, 100)
                with lock.open() as held:
                    fcntl.flock(held, fcntl.LOCK_EX)
                    with target_units.held_unused_units(self.target, 3000) as found:
                        self.assertEqual(found, TargetBusy(lock))
                    self.assertTrue(can_take(first))
                self.assertIsInstance(target_units.unused_units(self.target, 3000), UnusedUnits)

    def test_the_block_holds_each_lock_until_its_end(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        locks = [touch(self.target / profile / name, 100) for profile in ("debug", CROSS) for name in LOCK_NAMES]
        with target_units.held_unused_units(self.target, 3000) as found:
            assert isinstance(found, UnusedUnits)
            self.assertEqual([unit.path for unit in found.units], [old])
            self.assertEqual([lock for lock in locks if can_take(lock)], [])
        self.assertEqual([lock for lock in locks if can_take(lock)], locks)

    def test_an_error_in_the_block_frees_the_locks(self) -> None:
        lock = self.target / "debug/.cargo-lock"
        with self.assertRaisesRegex(RuntimeError, "proof"), target_units.held_unused_units(self.target, 3000):
            self.assertFalse(can_take(lock))
            raise RuntimeError("proof")
        self.assertTrue(can_take(lock))

    def test_the_read_changes_nothing_and_makes_no_lock_file(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        (self.target / "release").mkdir()

        def state() -> dict[Path, tuple[int, int, int]]:
            return {path: ((info := path.lstat()).st_ino, info.st_mtime_ns, info.st_ctime_ns)
                    for path in (self.target, *self.target.rglob("*"))}

        before = state()
        self.assertEqual(len(self.paths()), 1)
        self.assertEqual(run_list("list", str(self.target), "--unused-days", "2").returncode, 0)
        self.assertEqual(state(), before)

    def test_the_file_runs_alone_with_the_standard_library(self) -> None:
        """The CI runner accounts start this file alone, and the Mac has Python 3.9."""
        alone = Path(shutil.copy(SOURCE, self.enterContext(tempfile.TemporaryDirectory())))
        _ = ast.parse(alone.read_text(), feature_version=(3, 9))
        now = time.time()
        old = self.old_and_new("app", 20, (404,))
        for unit, days in ((old, 3), (old.with_name("00000000000000bb"), 1)):
            for path in (unit, *unit.rglob("*")):
                os.utime(path, (now - days * 86400, now - days * 86400))
        result = run_list("list", str(self.target), "--unused-days", "2", script=alone)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        row, count, size = result.stdout.splitlines()
        self.assertRegex(row, r"^ +0\.0 MiB +3\.0 days  debug/build/app/00000000000000aa$")
        self.assertRegex(count, r"^ +0\.0 MiB  1 unused units$")
        self.assertRegex(size, r"^ +0\.\d MiB  complete target$")

    def test_the_locks_are_free_while_the_list_prints(self) -> None:
        _ = self.old_and_new("app", 20, (404,))
        output = LockProbe(self.target / "debug/.cargo-lock")
        with redirect_stdout(output):
            target_units.print_unused(self.target, 2)
        self.assertIn("1 unused units", output.getvalue())
        self.assertEqual(set(output.free), {True})

    def test_the_list_names_a_busy_lock_and_an_unknown_record(self) -> None:
        old = self.old_and_new("app", 20, (404,))
        lock = self.target / "debug/.cargo-lock"
        with lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = run_list("list", str(self.target), "--unused-days", "2")
        self.assertEqual((result.returncode, result.stdout), (0, f"busy: cannot take the Cargo lock {lock}\n"))
        _ = (old / "fingerprint/lib-proof.json").write_text("{")
        result = run_list("list", str(self.target), "--unused-days", "2")
        self.assertEqual(result.returncode, 0)
        self.assertRegex(result.stdout.splitlines()[0], "^unknown: each unit of debug stays: cannot read a Cargo record of ")

    def test_a_wrong_argument_ends_with_status_2(self) -> None:
        target = str(self.target)
        for arguments in ((), ("remove", target, "--unused-days", "2"), ("list", target), ("list", "--unused-days", "2"),
                          ("list", target, "--unused-days", "-1"), ("list", target, "--unused-days", "nan"),
                          ("list", target, "--unused-days", "1e300"),
                          ("list", target + "/missing", "--unused-days", "2"),
                          ("list", target + "/debug/.cargo-lock", "--unused-days", "2")):
            with self.subTest(arguments):
                result = run_list(*arguments)
                self.assertEqual((result.returncode, result.stdout), (2, ""))


if __name__ == "__main__":
    _ = unittest.main()

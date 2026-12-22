"""List 2798: the target leftover list names only parts that no later build reads."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from typing import override

from scripts.lib import target_leftovers
from scripts.lib.target_leftovers import Kind


# No folder is older than this cutoff, so kind 3 lists nothing.
NO_CUTOFF = 0.0


def touch(path: Path, at: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(b"x" * 4096)
    os.utime(path, (at, at))
    os.utime(path.parent, (at, at))
    return path


class TargetLeftoverTests(unittest.TestCase):
    target: Path = Path()
    profile: Path = Path()

    @override
    def setUp(self) -> None:
        self.target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.target / "debug"
        _ = touch(self.profile / ".cargo-lock", 100)

    def old_layout(self, at: int) -> None:
        _ = touch(self.profile / "deps" / "libbevy-0123456789abcdef.rlib", at)
        _ = touch(self.profile / ".fingerprint" / "bevy-0123456789abcdef" / "lib-bevy", at)
        _ = touch(self.profile / "examples" / "demo", at)

    def new_layout(self, at: int) -> None:
        _ = touch(self.profile / "build" / "bevy" / "0123456789abcdef" / "fingerprint" / "lib-bevy", at)

    def test_old_layout_older_than_the_new_layout_is_listed(self) -> None:
        self.old_layout(1000)
        self.new_layout(2000)
        parts = target_leftovers.leftovers(self.target, NO_CUTOFF)
        assert not isinstance(parts, str)
        self.assertEqual({part.path for part in parts}, {self.profile / "deps", self.profile / ".fingerprint"})
        self.assertTrue(all(part.kind is Kind.OLD_LAYOUT and part.size > 0 for part in parts))

    def test_examples_stays(self) -> None:
        self.old_layout(1000)
        self.new_layout(2000)
        self.assertIsInstance(target_leftovers.typed_leftover(self.profile / "examples", NO_CUTOFF), str)

    def test_an_old_toolchain_build_after_the_new_layout_keeps_the_old_layout(self) -> None:
        self.new_layout(1000)
        self.old_layout(2000)
        self.assertEqual(target_leftovers.leftovers(self.target, NO_CUTOFF), ())

    def test_a_target_without_the_new_layout_lists_nothing(self) -> None:
        self.old_layout(1000)
        _ = touch(self.profile / "build" / "bevy-0123456789abcdef" / "output", 2000)
        self.assertEqual(target_leftovers.leftovers(self.target, NO_CUTOFF), ())

    def test_only_sessions_older_than_the_newest_finished_session_are_listed(self) -> None:
        crate = self.profile / "incremental" / "hana-0abc"
        old = touch(crate / "s-a-1-svh" / "query-cache.bin", 1000).parent
        newest = touch(crate / "s-b-2-svh" / "query-cache.bin", 2000).parent
        working = touch(crate / "s-c-3-working" / "query-cache.bin", 500).parent
        for folder, at in ((old, 1000), (newest, 2000), (working, 500)):
            os.utime(folder, (at, at))
        parts = target_leftovers.leftovers(self.target, NO_CUTOFF)
        assert not isinstance(parts, str)
        self.assertEqual([(part.path, part.kind) for part in parts], [(old, Kind.OLDER_SESSION)])
        self.assertEqual(target_leftovers.typed_leftover(old, NO_CUTOFF), parts[0])
        self.assertIsInstance(target_leftovers.typed_leftover(newest, NO_CUTOFF), str)

    def test_an_unreadable_folder_lists_nothing_and_does_not_fail(self) -> None:
        closed = self.target / "home"
        _ = touch(closed / ".cargo-lock", 100)
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        self.assertEqual(target_leftovers.leftovers(self.target, NO_CUTOFF), ())

    def test_a_held_cargo_lock_lists_nothing(self) -> None:
        self.old_layout(1000)
        self.new_layout(2000)
        fd = os.open(self.profile / ".cargo-lock", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(target_leftovers.leftovers(self.target, NO_CUTOFF), f"a build holds {self.profile / '.cargo-lock'}")
        self.assertEqual(target_leftovers.typed_leftover(self.profile / "deps", NO_CUTOFF),
                         f"a build holds {self.profile / '.cargo-lock'}")

    def test_the_lock_holder_reads_the_part_again(self) -> None:
        self.old_layout(1000)
        self.new_layout(2000)
        fd = os.open(self.profile / ".cargo-lock", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        part = target_leftovers.locked_leftover(self.profile / "deps", NO_CUTOFF)
        assert not isinstance(part, str)
        self.assertEqual((part.path, part.kind), (self.profile / "deps", Kind.OLD_LAYOUT))
        self.assertIsInstance(target_leftovers.locked_leftover(self.profile / "examples", NO_CUTOFF), str)



class OldUnitTests(unittest.TestCase):
    """List 2828: an unused crate folder or build unit goes; the newest of each name stays."""

    profile: Path = Path()

    @override
    def setUp(self) -> None:
        self.profile = Path(self.enterContext(tempfile.TemporaryDirectory())) / "debug"
        _ = touch(self.profile / ".cargo-lock", 100)

    def member(self, relative: str, at: int) -> Path:
        """Write one crate folder or unit and set the mtime of each entry in it."""
        folder = self.profile / relative
        _ = touch(folder / "s-a-1-svh" / "query-cache.bin", at)
        for path in (folder / "s-a-1-svh", folder):
            os.utime(path, (at, at))
        return folder

    def test_unused_members_go_and_the_newest_of_each_name_stays(self) -> None:
        old_crate = self.member("incremental/hana-0aaa", 1000)
        newest_crate = self.member("incremental/hana-1bbb", 2000)
        single_crate = self.member("incremental/other-2ccc", 1000)
        old_unit = self.member("build/bevy/0123456789abcdef", 1000)
        newest_unit = self.member("build/bevy/fedcba9876543210", 2000)
        parts = target_leftovers.leftovers(self.profile.parent, 3000)
        assert not isinstance(parts, str)
        self.assertEqual({(part.path, part.kind) for part in parts},
                         {(old_crate, Kind.OLD_UNIT), (old_unit, Kind.OLD_UNIT)})
        for kept in (newest_crate, single_crate, newest_unit):
            self.assertIsInstance(target_leftovers.typed_leftover(kept, 3000), str)
        self.assertEqual(target_leftovers.typed_leftover(old_unit, 3000),
                         next(part for part in parts if part.path == old_unit))

    def test_a_member_used_since_the_cutoff_stays(self) -> None:
        old_crate = self.member("incremental/hana-0aaa", 1000)
        _ = self.member("incremental/hana-1bbb", 2000)
        self.assertEqual(target_leftovers.leftovers(self.profile.parent, 500), ())
        self.assertIsInstance(target_leftovers.typed_leftover(old_crate, 500), str)

    def test_an_unused_crate_folder_gets_no_session_rows(self) -> None:
        old_crate = self.member("incremental/hana-0aaa", 1000)
        _ = touch(old_crate / "s-b-2-svh" / "query-cache.bin", 1100)
        os.utime(old_crate / "s-b-2-svh", (1100, 1100))
        os.utime(old_crate, (1100, 1100))
        _ = self.member("incremental/hana-1bbb", 2000)
        parts = target_leftovers.leftovers(self.profile.parent, 3000)
        assert not isinstance(parts, str)
        self.assertEqual([(part.path, part.kind) for part in parts], [(old_crate, Kind.OLD_UNIT)])

    def test_a_held_cargo_lock_keeps_the_members(self) -> None:
        old_unit = self.member("build/bevy/0123456789abcdef", 1000)
        _ = self.member("build/bevy/fedcba9876543210", 2000)
        fd = os.open(self.profile / ".cargo-lock", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(target_leftovers.typed_leftover(old_unit, 3000), f"a build holds {self.profile / '.cargo-lock'}")


if __name__ == "__main__":
    _ = unittest.main()

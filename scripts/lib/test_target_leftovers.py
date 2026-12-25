"""List 2798: the target leftover list names only parts that no later build reads."""

from __future__ import annotations

import fcntl
import json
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


def write_fingerprint(unit: Path, own: int, dependencies: tuple[int, ...] = (), name: str = "lib-proof") -> None:
    """Write one Cargo fingerprint record in a unit folder, and keep the times of the folder."""
    at = unit.stat().st_mtime_ns
    folder = unit / "fingerprint"
    folder.mkdir(exist_ok=True)
    files = {name: own.to_bytes(8, "little").hex(),
             f"{name}.json": json.dumps({"rustc": 1, "deps": [[7, "proof", False, value] for value in dependencies]})}
    for file, text in files.items():
        _ = (folder / file).write_text(text)
        os.utime(folder / file, ns=(at, at))
    for path in (folder, unit):
        os.utime(path, ns=(at, at))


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
        # No unit holds the hash 404 now, so Cargo must build the old unit again in any case.
        write_fingerprint(old_unit, 1, (404,))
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

    def assert_units_stay(self, *units: Path) -> None:
        self.assertEqual(target_leftovers.leftovers(self.profile.parent, 3000), ())
        for unit in units:
            self.assertIsInstance(target_leftovers.typed_leftover(unit, 3000), str, unit)

    def test_two_versions_of_one_package_stay_while_a_build_uses_both(self) -> None:
        """List 6129: Cargo does not change a unit that it uses again, so the older version looks unused."""
        base = self.member("build/libc/00000000000000aa", 900)
        write_fingerprint(base, 10)
        old = self.member("build/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (10,))
        new = self.member("build/log/fedcba9876543210", 2000)
        write_fingerprint(new, 2, (10,))
        app = self.member("build/app/00000000000000bb", 2500)
        write_fingerprint(app, 3, (1, 2))
        self.assert_units_stay(base, old, new, app)

        # Without its dependency, Cargo must build the older version again, and only that version goes.
        write_fingerprint(old, 1, (404,))
        parts = target_leftovers.leftovers(self.profile.parent, 3000)
        assert not isinstance(parts, str)
        self.assertEqual([part.path for part in parts], [old])

    def test_a_dependency_that_a_build_restores_after_the_list_keeps_the_unit(self) -> None:
        old = self.member("build/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (10,))
        _ = self.member("build/log/fedcba9876543210", 2000)
        parts = target_leftovers.leftovers(self.profile.parent, 3000)
        assert not isinstance(parts, str)
        self.assertEqual([part.path for part in parts], [old])
        write_fingerprint(self.member("build/libc/00000000000000aa", 2500), 10)
        self.assertEqual(target_leftovers.locked_leftover(old, 3000), "a kept build can still use this part")

    def test_a_host_unit_of_a_target_build_is_a_present_dependency(self) -> None:
        host = self.member("build/serde_derive/00000000000000aa", 900)
        write_fingerprint(host, 10)
        cross = "../aarch64-apple-darwin/debug/build"
        _ = touch(self.profile.parent / "aarch64-apple-darwin/debug/.cargo-lock", 100)
        old = self.member(f"{cross}/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (10,))
        _ = self.member(f"{cross}/log/fedcba9876543210", 2000)
        self.assert_units_stay(self.profile.parent / "aarch64-apple-darwin/debug/build/log/0123456789abcdef")

    def test_a_unit_stays_without_a_record_or_with_one_whole_record(self) -> None:
        old = self.member("build/log/0123456789abcdef", 1000)
        _ = self.member("build/log/fedcba9876543210", 2000)
        self.assert_units_stay(old)
        write_fingerprint(old, 1, (404,))
        write_fingerprint(old, 2, name="run-build-script-proof")
        self.assert_units_stay(old)

    def test_a_record_in_an_unknown_form_keeps_each_unit(self) -> None:
        old = self.member("build/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (404,))
        other = self.member("build/log/fedcba9876543210", 2000)
        write_fingerprint(other, 2)
        record = other / "fingerprint/lib-proof.json"
        for text in ("{", "[]", '{"deps": {}}', '{"deps": [[7, "proof", 1]]}', '{"deps": [[7, "proof", false, "1"]]}',
                     '{"deps": [[7, "proof", false, -1]]}'):
            with self.subTest(text):
                _ = record.write_text(text)
                self.assert_units_stay(old)
        write_fingerprint(other, 2)
        _ = (other / "fingerprint/lib-proof").write_text("no hash")
        os.utime(other / "fingerprint/lib-proof", (2000, 2000))
        self.assert_units_stay(old)

    def judged(self, cutoff: float) -> tuple[list[Path], int | None, bool]:
        judgment = target_leftovers.judge(self.profile.parent, cutoff)
        assert not isinstance(judgment, str)
        return [part.path for part in judgment.parts], judgment.waiting, judgment.complete

    def test_a_judgment_names_the_member_that_becomes_old_first(self) -> None:
        """List 2901: a skipped output is judged again when this member is older than the cutoff."""
        first = self.member("incremental/hana-0aaa", 1000)
        for name, at in (("1bbb", 1500), ("2ccc", 2000)):
            _ = self.member(f"incremental/hana-{name}", at)
        self.assertEqual(self.judged(900), ([], 1000 * 10**9, True))
        self.assertEqual(self.judged(1200), ([first], 1500 * 10**9, True))
        # The newest member never becomes old, so nothing waits then.
        self.assertEqual(self.judged(1800)[1:], (None, True))

    def test_a_failed_read_makes_the_judgment_incomplete(self) -> None:
        old = self.member("build/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (404,))
        newest = self.member("build/log/fedcba9876543210", 2000)
        write_fingerprint(newest, 2)
        self.assertEqual(self.judged(3000), ([old], None, True))
        _ = (newest / "fingerprint/lib-proof.json").write_text("{")
        self.assertEqual(self.judged(3000), ([], None, False))
        newest.chmod(0)
        self.addCleanup(newest.chmod, 0o755)
        self.assertFalse(self.judged(3000)[2])

    def test_folder_times_show_a_new_unit_a_new_session_and_a_new_profile(self) -> None:
        crate = self.member("incremental/hana-0aaa", 1000)
        _ = self.member("build/log/0123456789abcdef", 1000)
        target = self.profile.parent
        times = target_leftovers.folder_times(target)
        self.assertEqual(target_leftovers.folder_times(target), times)
        for change in ("build/log/fedcba9876543210", "incremental/hana-0aaa/s-b-2-svh", "../release/build"):
            with self.subTest(change):
                (self.profile / change).mkdir(parents=True)
                if change.startswith(".."):
                    _ = (target / "release/.cargo-lock").write_text("")
                self.assertNotEqual(target_leftovers.folder_times(target), times)
                times = target_leftovers.folder_times(target)
        crate.parent.chmod(0)
        self.addCleanup(crate.parent.chmod, 0o755)
        self.assertEqual(target_leftovers.folder_times(target), "")
        self.assertEqual(target_leftovers.folder_times(crate), "")

    def test_member_times_show_each_change_that_the_rule_reads(self) -> None:
        """List 2901: the sweep reads these times before the rule and again under the Cargo lock."""
        old = self.member("build/log/0123456789abcdef", 1000)
        write_fingerprint(old, 1, (404,))
        sibling = self.member("build/log/fedcba9876543210", 2000)
        other = self.member("build/app/00000000000000bb", 2000)
        write_fingerprint(other, 3)
        record = other / "fingerprint/lib-proof"
        times = target_leftovers.member_times(old)
        self.assertEqual(target_leftovers.member_times(old), times)
        # A build that writes in place changes no folder time, so the times of the files count too.
        changes = {
            "a file of the part": lambda: (old / "fingerprint/lib-proof").write_text(""),
            "a Cargo record": lambda: record.write_text("02" * 8),
            "a new sibling": lambda: self.member("build/log/00000000000000cc", 2000),
            "a removed sibling": lambda: sibling.rename(self.profile / "gone"),
            "a new unit with a record": lambda: write_fingerprint(self.member("build/libc/00000000000000aa", 2000), 10),
        }
        for name, change in changes.items():
            with self.subTest(name):
                _ = change()
                self.assertNotEqual(target_leftovers.member_times(old), times)
                times = target_leftovers.member_times(old)

    def test_member_times_show_each_change_of_the_old_layout_and_of_a_session(self) -> None:
        """List 2901: kind 1 reads both old folders and the newest unit; kind 2 reads each session of its crate folder."""
        unit = self.member("build/log/0123456789abcdef", 2000)
        deps = self.member("deps", 1000)
        fingerprint = self.member(".fingerprint", 1000)
        older = self.member("incremental/hana-0aaa/s-a-1-svh", 1000)
        newest = self.member("incremental/hana-0aaa/s-b-2-svh", 2000)
        cases = {
            "the other old folder": (deps, lambda: (fingerprint / "log").write_text("")),
            "a file of the old folder": (deps, lambda: (deps / "log").write_text("")),
            "a file of a unit": (deps, lambda: (unit / "log").write_text("")),
            "a removed unit": (deps, lambda: unit.rename(self.profile / "gone")),
            "a file of the session": (older, lambda: (older / "log").write_text("")),
            "a new session": (older, lambda: self.member("incremental/hana-0aaa/s-c-3-svh", 3000)),
            "a removed session": (older, lambda: newest.rename(self.profile / "gone-session")),
        }
        for name, (part, change) in cases.items():
            with self.subTest(name):
                times = target_leftovers.member_times(part)
                self.assertEqual(target_leftovers.member_times(part), times)
                _ = change()
                self.assertNotEqual(target_leftovers.member_times(part), times)


if __name__ == "__main__":
    _ = unittest.main()

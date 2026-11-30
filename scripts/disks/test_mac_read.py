from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.disks import mac_read
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import eligibility

GIB = 1 << 30
KIB = 1 << 10
READ_AT = 1_800_000_000.0


def place(name: str, path: str, what: str = "", budget: int | None = None, limit: str = "") -> mac_read.PlaceSetting:
    return mac_read.PlaceSetting(name, path, what, budget, limit)


SETTINGS = mac_read.MacSettings(
    "mac", ("-o", "BatchMode=yes"),
    (place("hana", "~/.local/state/mac-test/mirror/hana/target", "hana test builds", 56 * GIB),
     place("sccache", "~/Library/Caches/Mozilla.sccache", "Compiler cache", limit="env SCCACHE_CACHE_SIZE"),
     place("guest", "/var/lib/linux-builder/nixos.qcow2", "Linux guest disk", limit="disk size"),
     place("build", "~/build", "Build queue output, {count} repositories", 24 * GIB),
     place("ci", "/Users/hana-ci/actions-runner", "hana GitHub CI builds"),
     place("gone", "~/tmp/old", "Old output")),
    (place("logs", "~/.local/state/mac-test/logs"), place("worktrees", "~/worktrees")),
    "Mac test logs, worktrees", 40 * GIB, 60)

# 16 GiB as the 8 big-endian bytes of a qcow2 header.
QCOW2_16_GIB = " ".join(str(octet) for octet in (16 * GIB).to_bytes(8, "big"))

OUTPUT = "\n".join([
    "important\t160000000000",
    "df\t/dev/disk3s5 1948455240 1800000000 44040192 98% 1 2 0% /System/Volumes/Data",
    f"place\thana\t{235 * GIB // KIB}\t/Users/me/.local/state/mac-test/mirror/hana/target",
    f"place\tsccache\t{64 * GIB // KIB}\t/Users/me/Library/Caches/Mozilla.sccache",
    "limit\tsccache\t64G",
    f"place\tguest\t{12 * GIB // KIB}\t/var/lib/linux-builder/nixos.qcow2",
    f"disk\tguest\t{QCOW2_16_GIB}",
    f"place\tbuild\t{6 * GIB // KIB}\t/Users/me/build",
    f"child\tbuild\t{3 * GIB // KIB}\t/Users/me/build/hana",
    f"child\tbuild\t{2 * GIB // KIB}\t/Users/me/build/bevy_brp",
    "child\tbuild\t12\t/Users/me/build/empty",
    "place\tci\tdu: /Users/hana-ci/actions-runner: Permission denied",
    "place\tgone\tdu: /Users/me/tmp/old: No such file or directory",
    f"place\tlogs\t{GIB // KIB}\t/Users/me/.local/state/mac-test/logs",
    "place\tworktrees\tdu: /Users/me/worktrees: No such file or directory",
])


def answering(output: str, returncode: int = 0, error: str = "") -> mac_read.Runner:
    def runner(argv: Sequence[str], _timeout_seconds: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode, output, error)
    return runner


def failing(error: BaseException) -> mac_read.Runner:
    def runner(_argv: Sequence[str], _timeout_seconds: int) -> subprocess.CompletedProcess[str]:
        raise error
    return runner


class MacReadTests(unittest.TestCase):
    def read(self, output: str = OUTPUT) -> mac_read.MacRead:
        return mac_read.read_mac(SETTINGS, answering(output), lambda: READ_AT)

    def by_name(self, read: mac_read.MacRead) -> dict[str, mac_read.MacPlace]:
        return {entry["name"]: entry for entry in read["places"]}

    def test_the_read_gives_finder_free_space_and_the_df_line(self) -> None:
        read = self.read()
        self.assertEqual((read["read_at"], read["free"], read["total"], read["df_free"], read["need"]),
                         (READ_AT, 160_000_000_000, 1948455240 * KIB, 44040192 * KIB, 40 * GIB))

    def test_a_place_size_is_the_du_total_and_keeps_the_config_order(self) -> None:
        read = self.read()
        self.assertEqual([entry["name"] for entry in read["places"]], ["hana", "sccache", "guest", "build", "ci", "gone"])
        self.assertEqual(self.by_name(read)["hana"]["size"], 235 * GIB)
        self.assertEqual(self.by_name(read)["hana"]["path"], "~/.local/state/mac-test/mirror/hana/target")

    def test_a_closed_place_has_no_size_and_a_missing_place_holds_nothing(self) -> None:
        places = self.by_name(self.read())
        self.assertIsNone(places["ci"]["size"])
        self.assertEqual(places["gone"]["size"], 0)

    def test_a_budget_comes_from_config_and_a_limit_from_the_mac(self) -> None:
        places = self.by_name(self.read())
        self.assertEqual((places["hana"].get("budget"), places["hana"].get("limit")), (56 * GIB, None))
        self.assertEqual((places["sccache"].get("budget"), places["sccache"].get("limit")), (64 * GIB, True))
        self.assertEqual((places["guest"].get("budget"), places["guest"].get("limit")), (16 * GIB, True))
        self.assertNotIn("budget", places["ci"])

    def test_a_limit_the_mac_does_not_give_leaves_the_place_without_a_budget(self) -> None:
        output = OUTPUT.replace("limit\tsccache\t64G", "limit\tsccache\t").replace(f"disk\tguest\t{QCOW2_16_GIB}", "disk\tguest\t")
        places = self.by_name(self.read(output))
        self.assertNotIn("budget", places["sccache"])
        self.assertNotIn("budget", places["guest"])

    def test_the_count_names_the_children_that_show_on_the_card(self) -> None:
        self.assertEqual(self.by_name(self.read())["build"]["what"], "Build queue output, 2 repositories")

    def test_other_adds_the_other_places_and_counts_them(self) -> None:
        self.assertEqual(self.read().get("other"), {"count": 2, "what": "Mac test logs, worktrees", "size": GIB})

    def test_the_script_reads_each_place_and_its_limit_only(self) -> None:
        script = mac_read.read_script(SETTINGS)
        self.assertIn('du -sk "$HOME"/.local/state/mac-test/mirror/hana/target 2>&1 | tail -n 1', script)
        self.assertIn('"${SCCACHE_CACHE_SIZE:-}"', script)
        self.assertIn("od -A n -t u1 -j 24 -N 8 /var/lib/linux-builder/nixos.qcow2", script)
        self.assertIn('du -sk "$HOME"/build/* 2>/dev/null', script)
        self.assertNotRegex(script, r"\brm\b|\bmv\b|(?<!2)>(?!&1)")

    def test_an_answer_without_free_space_is_a_failed_read(self) -> None:
        with self.assertRaisesRegex(mac_read.MacReadError, "no free space"):
            _ = self.read("df\tbad line")

    def test_ssh_failures_are_failed_reads(self) -> None:
        cases: list[tuple[mac_read.Runner, str]] = [
            (answering("", 255, "ssh: connect to host mac port 22: Operation timed out\n"), "ssh exited 255: ssh: connect"),
            (failing(subprocess.TimeoutExpired(["ssh"], 60)), "did not answer in 60 seconds"),
            (failing(FileNotFoundError("ssh")), "did not start"),
        ]
        for runner, words in cases:
            with self.subTest(words=words), self.assertRaisesRegex(mac_read.MacReadError, words):
                _ = mac_read.read_mac(SETTINGS, runner, lambda: READ_AT)

    def test_a_failed_read_keeps_the_last_good_read_and_records_when(self) -> None:
        good = mac_read.mac_state(None, SETTINGS, answering(OUTPUT), lambda: READ_AT)
        self.assertEqual(set(good), {"good"})
        failed = mac_read.mac_state(good, SETTINGS, answering("", 255, "no route"), lambda: READ_AT + 600)
        self.assertEqual(failed.get("good"), good.get("good"))
        self.assertEqual((failed.get("failed_at"), failed.get("error")), (READ_AT + 600, "ssh exited 255: no route"))
        again = mac_read.mac_state(failed, SETTINGS, answering(OUTPUT), lambda: READ_AT + 1200)
        self.assertEqual(set(again), {"good"})

    def test_a_failed_first_read_has_no_good_read(self) -> None:
        state = mac_read.mac_state(None, SETTINGS, answering("", 255, "no route"), lambda: READ_AT)
        self.assertNotIn("good", state)


class MacSettingsTests(unittest.TestCase):
    def configure(self, disks: str) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(folder / "disks.conf", disks)
        _ = write_config_fixture(folder / "mac_test.conf",
                                 "host=mac\nmac_budget_gib=24\nmac_budget_gib.hana=56\nfree_floor_gib=40\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(folder)})))
        _ = cast(object, self.enterContext(mock.patch.object(eligibility, "mac_ssh_options",
                                                             return_value=["-o", "BatchMode=yes"])))

    def test_a_host_without_places_does_not_read_the_mac(self) -> None:
        self.configure("mac.places=\n")
        self.assertIsNone(mac_read.read_settings())

    def test_a_repository_budget_falls_back_to_the_default_budget(self) -> None:
        self.configure("\n".join([
            "mac.places=hana, liner, sccache", "mac.other=logs", "mac.other_what=Mac test logs", "mac.timeout_seconds=60",
            "mac.path.hana=~/hana", "mac.path.liner=~/liner", "mac.path.sccache=~/cache", "mac.path.logs=~/logs",
            "mac.what.hana=hana test builds", "mac.what.liner=liner test builds", "mac.what.sccache=Compiler cache",
            "mac.budget_repo.hana=hana", "mac.budget_repo.liner=cargo-liner", "mac.limit.sccache=env SCCACHE_CACHE_SIZE",
        ]) + "\n")
        settings = mac_read.read_settings()
        assert settings is not None
        self.assertEqual([(entry.name, entry.budget_bytes, entry.limit) for entry in settings.places],
                         [("hana", 56 * GIB, ""), ("liner", 24 * GIB, ""), ("sccache", None, "env SCCACHE_CACHE_SIZE")])
        self.assertEqual((settings.host, settings.need_bytes, settings.timeout_seconds, settings.other_what),
                         ("mac", 40 * GIB, 60, "Mac test logs"))
        self.assertEqual([entry.path for entry in settings.other], ["~/logs"])


if __name__ == "__main__":
    _ = unittest.main()

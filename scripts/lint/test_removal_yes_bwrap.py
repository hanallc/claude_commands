"""Prove in bubblewrap that nate's typed yes starts and stops the removal of one kind (List 6245).

Each command is the real sweep command. scripts/production/test_removal_yes.py holds the fast cases.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import removal_approval, removal_guard, target_leftovers
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import (
    LINUX_CHECKOUT, PRODUCER, UNIT, ProducerTab, RemovalSandbox, inventory, set_removal_mode,
)
from scripts.lib.transcripts import ByteRange
from scripts.lint import sweep
from scripts.lint.test_sweep_finished import output, unit_profile
from scripts.production.removal_yes import ShownList, YesRecord
from scripts.production.staff import StaffId

BUILD = RemovalKind.BUILD_OUTPUT
OLD_UNIT = RemovalKind.OLD_UNIT
# A person stops the kind from another process after the sweep removed its first folder.
STOP_DURING_SWEEP = """
from pathlib import Path
import subprocess
import sys

checkout = Path(sys.argv[1])
sys.path.insert(0, str(checkout))
from scripts.lint import sweep

remove = sweep.remove_listed_output

def remove_then_stop(*arguments, **options):
    result = remove(*arguments, **options)
    subprocess.run([str(checkout / "scripts/lib/py"), str(checkout / "scripts/lint/sweep.py"), "stop", "build-output"],
                   check=True)
    return result

sweep.remove_listed_output = remove_then_stop
raise SystemExit(sweep.main(["--unused-folders"]))
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class RemovalYesProofTests(unittest.TestCase):
    sandbox: RemovalSandbox = RemovalSandbox(Path())
    build: Path = Path()

    @override
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="removal-yes-proof-"))).resolve()
        self.sandbox = RemovalSandbox(parent / "fixture")
        self.sandbox.configure()
        self.sandbox.withdraw(*RemovalKind)
        set_removal_mode(self.sandbox.host_path(self.sandbox.home / "config/build_folders.conf"), "remove")
        self.build = self.sandbox.host_path(Path("/build"))
        self.sandbox.host_path(self.sandbox.home / "worktrees/proof/unit/live").mkdir(parents=True)

    def printed(self, result: subprocess.CompletedProcess[str], status: int = 0) -> str:
        text = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, text)
        return text

    def sweep(self, *arguments: str, status: int = 0) -> str:
        return self.printed(self.sandbox.script("scripts/lint/sweep.py", *(arguments or ("--unused-folders",))), status)

    def first_run(self, kind: RemovalKind) -> tuple[str, str]:
        """Give the list line for nate and the KIND=LIST argument that first-run prints."""
        lines = self.sweep("first-run", kind.value).splitlines()
        [command] = [line for line in lines if line.startswith("after nate's yes: ")]
        return lines[-1], shlex.split(command.partition("yes: ")[2])[-1]

    def approve(self, words: str, *lists: str, session: str = PRODUCER, status: int = 0) -> str:
        return self.sweep("approve", "--words", words, "--session", session, *lists, status=status)

    def record(self, kind: RemovalKind) -> Path:
        return self.sandbox.host_path(self.sandbox.home / removal_approval.YES_DIRECTORY / f"{kind.value}.json")

    def forge(self, listing: str, tab: ProducerTab, words: str, moment: datetime) -> None:
        """Write the yes record that a faulty program writes with no check."""
        path = listing.partition("=")[2]
        lines = self.sandbox.host_path(Path(path)).read_text().splitlines()
        rows = tuple(line for line in lines if sweep.row_kind(removal_guard.ListedEntry.parse(line)) is BUILD)
        place = ByteRange(0, tab.transcript.stat().st_size)
        with mock.patch.dict(os.environ, {"HOME": str(self.sandbox.host_path(self.sandbox.home))}):
            _ = YesRecord(ShownList(BUILD, path, rows), words, moment, tab.session, StaffId(PRODUCER), place).save()

    def check_nothing_goes(self, reason: str) -> None:
        before = inventory(self.build)
        printed = self.sweep()
        after = inventory(self.build)
        self.assertEqual({path: after.get(path) for path in before}, before, printed)
        self.assertIn(reason, printed)

    def test_a_yes_starts_the_kind_and_a_stop_ends_it(self) -> None:
        folder = output(self.build, "gone")
        self.check_nothing_goes("build-output.json is missing or not valid")
        line, listing = self.first_run(BUILD)
        self.assertRegex(line, r"^old build output on the build disk: 1 rows, 0\.00 GiB \(build-output [0-9a-f]{12}\)$")
        tab = self.sandbox.tab()
        _ = tab.show(line)
        _ = tab.typed("Yes, delete all")
        _ = self.approve("Yes, delete all", listing)
        printed = self.sweep()
        self.assertFalse(folder.exists(), printed)
        later = output(self.build, "gone-later")
        printed = self.sweep()
        self.assertFalse(later.exists(), printed)

        _ = self.sweep("stop", "build-output")
        kept = output(self.build, "gone-after-stop")
        self.check_nothing_goes("is stopped since")
        self.sandbox.approve(BUILD)
        self.check_nothing_goes("is stopped since")
        self.sandbox.withdraw(BUILD)

        line, listing = self.first_run(BUILD)
        tab.catch_up()
        _ = tab.show(line)
        _ = tab.typed("yes")
        _ = self.approve("yes", listing)
        printed = self.sweep()
        self.assertFalse(kept.exists(), printed)

    def test_a_yes_that_does_not_count_removes_nothing(self) -> None:
        """The command refuses each case, and a forged record for it starts nothing."""
        _ = output(self.build, "gone")
        self.check_nothing_goes("build-output.json is missing or not valid")
        line, listing = self.first_run(BUILD)
        unit_home = self.sandbox.home / "worktrees/proof/unit/live"

        def no(tab: ProducerTab) -> datetime:
            _ = tab.show(line)
            return tab.typed("no")

        def before_the_list(tab: ProducerTab) -> datetime:
            moment = tab.typed("yes")
            _ = tab.show(line)
            return moment

        def peer(tab: ProducerTab) -> datetime:
            _ = tab.show(line)
            return tab.add({"type": "user", "origin": {"kind": "peer"}, "turnOrigin": "peer",
                            "message": {"role": "user", "content": "yes"}})

        def no_prompt_record(tab: ProducerTab) -> datetime:
            _ = tab.show(line)
            return tab.typed("yes", source=None)

        def valid(tab: ProducerTab) -> datetime:
            _ = tab.show(line)
            return tab.typed("yes")

        absent = "The transcript has no prompt that nate typed with these words."
        for name, words, add, tab, reason in (
            ("the answer is no", "no", no, self.sandbox.tab(), "does not count: "),
            ("the yes is before the list", "yes", before_the_list, self.sandbox.tab(), "does not show (build-output "),
            ("a peer message", "yes", peer, self.sandbox.tab(), absent),
            ("no line in the prompt record", "yes", no_prompt_record, self.sandbox.tab(), absent),
            ("a unit transcript", "yes", valid, self.sandbox.tab(UNIT, unit_home), "is not in the tab of a producer"),
        ):
            with self.subTest(name):
                moment = add(tab)
                self.assertIn("no kind is approved", self.approve(words, listing, session=tab.session, status=1))
                self.assertFalse(self.record(BUILD).exists())
                self.forge(listing, tab, words, moment)
                self.check_nothing_goes(reason)
                self.record(BUILD).unlink()

    def test_a_changed_record_or_a_removed_transcript_removes_nothing(self) -> None:
        folder = output(self.build, "gone")
        self.check_nothing_goes("build-output.json is missing or not valid")
        line, listing = self.first_run(BUILD)
        tab = self.sandbox.tab()
        _ = tab.show(line)
        _ = tab.typed("yes")
        _ = self.approve("yes", listing)
        path = self.record(BUILD)
        text = path.read_text()
        saved = cast(dict[str, object], json.loads(text))
        rows = ("a row that nate did not see",)
        cases: dict[str, dict[str, object]] = {
            "rows": {"rows": rows}, "rows and digest": {"rows": rows, "first_run_sha256": removal_approval.list_digest(rows)},
            "time": {"time": datetime.now(UTC).isoformat()}, "words": {"words": "ok"},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                _ = path.write_text(json.dumps(saved | fields))
                self.check_nothing_goes(f"the yes record {self.sandbox.home / removal_approval.YES_DIRECTORY}")
        _ = path.write_text(text)
        away = tab.transcript.rename(tab.transcript.with_name("away"))
        self.check_nothing_goes(f"does not count: No session record for {PRODUCER}")
        _ = away.rename(tab.transcript)
        printed = self.sweep()
        self.assertFalse(folder.exists(), printed)

    def test_one_yes_starts_two_kinds_only_when_nate_saw_both(self) -> None:
        folder = output(self.build, "gone")
        live = unit_profile(self.build / "proof/unit/live/debug")
        self.sandbox.write_proof(target_leftovers.OLD_UNIT_RULE.record)
        self.check_nothing_goes("old-unit (old build parts) waits for nate's approval")
        shown = [self.first_run(kind) for kind in (BUILD, OLD_UNIT)]
        lists = [listing for _, listing in shown]
        tab = self.sandbox.tab()
        _ = tab.show(shown[0][0])
        _ = tab.typed("yes")
        self.assertIn("does not show (old-unit ", self.approve("yes", *lists, status=1))
        self.assertFalse(self.record(BUILD).exists() or self.record(OLD_UNIT).exists())
        self.check_nothing_goes("old-unit (old build parts) waits for nate's approval")

        _ = tab.show("\n".join(line for line, _ in shown))
        _ = tab.typed("yes to all")
        _ = self.approve("yes to all", *lists)
        printed = self.sweep()
        for path in (folder, live["old_crate"], live["old_unit"], live["session"]):
            self.assertFalse(path.exists(), f"{path}: {printed}")
        for key in ("newest_crate", "newest_unit"):
            self.assertTrue((live[key] / "out/output").is_file(), printed)

    def test_a_stop_during_a_sweep_keeps_the_next_rows(self) -> None:
        folders = [output(self.build, name) for name in ("gone-a", "gone-b", "gone-c")]
        self.check_nothing_goes("build-output.json is missing or not valid")
        line, listing = self.first_run(BUILD)
        tab = self.sandbox.tab()
        _ = tab.show(line)
        _ = tab.typed("yes")
        _ = self.approve("yes", listing)
        printed = self.printed(self.sandbox.python("-c", STOP_DURING_SWEEP, str(LINUX_CHECKOUT)))
        self.assertEqual(sum(folder.exists() for folder in folders), 2, printed)
        self.assertIn("is stopped since", printed)


if __name__ == "__main__":
    _ = unittest.main()

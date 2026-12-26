"""Prove in bubblewrap which paths the outside sweep lists, and which paths it removes after nate's yes (List 969)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest

from scripts.lib import removal_approval, removal_guard
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import (LINUX_CHECKOUT, LINUX_PRIVATE_PATHS, RemovalSandbox, inventory,
                                                    set_removal_mode)
from scripts.lint import outside_sweep, tmp_sweep

LISTS = Path("/home/removal-proof") / removal_guard.LIST_DIRECTORY
# A program works in one folder and listens on a socket in another folder. Then the review ends, and a file changes.
LIST_IN_USE = """
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
import time

checkout, review, used, listens, changed = sys.argv[1:]
wait = "import socket, sys; s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(); print('ready', flush=True); sys.stdin.read()"
child = subprocess.Popen([sys.executable, "-c", wait, listens], cwd=used, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert child.stdout.readline() == "ready\\n"
try:
    fields = json.loads(Path(review).read_text())
    _ = Path(review).write_text(json.dumps(fields | {"unchanged_since": datetime.now(UTC).isoformat()}))
    # The kernel clock for file times can be some milliseconds behind.
    time.sleep(0.05)
    _ = Path(changed).write_text("a later change")
    status = subprocess.run([f"{checkout}/scripts/lib/py", f"{checkout}/scripts/lint/outside_sweep.py",
                             "list", "--review", review]).returncode
finally:
    child.stdin.close()
    child.wait(timeout=10)
raise SystemExit(status)
"""

# A program works in one folder, and another program holds a file open, during the removal.
REMOVE_IN_USE = """
import subprocess
import sys

checkout, used, held = sys.argv[1:]
wait = "import sys; f = open(sys.argv[1]) if len(sys.argv) > 1 else None; print('ready', flush=True); sys.stdin.read()"
children = [subprocess.Popen([sys.executable, "-c", wait, *arguments], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            for folder, arguments in ((used, ()), ("/", (held,)))]
try:
    for child in children:
        assert child.stdout.readline() == "ready\\n"
    status = subprocess.run([f"{checkout}/scripts/lib/py", f"{checkout}/scripts/lint/outside_sweep.py", "remove"]).returncode
finally:
    for child in children:
        child.stdin.close()
        child.wait(timeout=10)
raise SystemExit(status)
"""


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class OutsideSweepProofTests(unittest.TestCase):
    sandbox: RemovalSandbox = RemovalSandbox(Path())

    @override
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="outside-proof-"))).resolve()
        self.sandbox = RemovalSandbox(parent / "fixture")
        self.sandbox.configure()
        self.sandbox.withdraw(*RemovalKind)
        set_removal_mode(self.sandbox.host_path(self.sandbox.home / "config/build_folders.conf"), "remove")
        for root in LINUX_PRIVATE_PATHS:
            self.sandbox.host_path(root).mkdir(parents=True, exist_ok=True)

    def folder(self, path: str) -> Path:
        """Make a folder with one file."""
        local = self.sandbox.host_path(Path(path))
        local.mkdir(parents=True)
        _ = (local / "file").write_text(path)
        return local

    def review(self, *paths: str) -> Path:
        review = self.sandbox.home / "review.json"
        _ = self.sandbox.host_path(review).write_text(json.dumps({"unchanged_since": datetime.now(UTC).isoformat(), "groups": [
            {"name": "test folders", "what": "folders that tests made", "not_in_it": "work of a person", "paths": paths}]}))
        return review

    def printed(self, result: subprocess.CompletedProcess[str], status: int = 0) -> str:
        text = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, text)
        return text

    def contents(self) -> dict[Path, dict[Path, tuple[int, bytes | str]]]:
        """Each entry of the private roots, without the state of the home folder that a command writes."""
        state = self.sandbox.home.relative_to("/home")
        kept = (state / ".local", state / ".claude", state / ".cache", state / "sweep", state / "buildlog", state / "review.json",
                state / "config")
        return {root: {path: entry for path, entry in inventory(self.sandbox.host_path(root)).items()
                       if root != Path("/home") or not any(path.is_relative_to(part) for part in kept)}
                for root in LINUX_PRIVATE_PATHS}

    def check_unchanged(self, before: dict[Path, dict[Path, tuple[int, bytes | str]]], printed: str) -> None:
        after = self.contents()
        for root, entries in before.items():
            self.assertEqual({path: after[root].get(path) for path in entries}, entries, printed)

    def newest_list(self) -> Path:
        [name] = [path.name for path in self.sandbox.host_path(LISTS).glob("outside-*.jsonl")]
        return LISTS / name

    def test_only_a_path_that_passes_each_check_gets_a_row(self) -> None:
        for path in ("/tmp/gone", "/session/gone", "/build/gone", "/tmp/used", "/tmp/listens", "/tmp/changed", "/tmp/below-a-link", "/tmp/around/listed",
                     "/tmp/not-in-the-review"):
            _ = self.folder(path)
        lock = self.sandbox.host_path(Path("/var/tmp/gone.lock"))
        _ = lock.write_text("")
        work = self.folder("/tmp/git-work")
        _ = subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True, timeout=10)
        bare = self.sandbox.host_path(Path("/tmp/bare/store"))
        _ = subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True, timeout=10)
        self.sandbox.host_path(Path("/tmp/link")).symlink_to("/tmp/gone")
        source = self.sandbox.home / "rust/proof"
        stays = {
            "/tmp/used": "works in it", "/tmp/listens": outside_sweep.OPEN_SOCKET,
            "/tmp/around/listed": "it is in /tmp/around, which is in the review",
            "/tmp/changed": outside_sweep.CHANGED, "/tmp/git-work": "it holds a Git repository",
            "/tmp/bare": "it holds a bare Git repository", "/tmp/link": "the path has a link",
            "/tmp/link/file": "the path has a link", "/tmp/missing": "it does not exist",
            str(source): "it is, or it holds, a folder that must stay",
            str(source.parent): "it is, or it holds, a folder that must stay",
            tmp_sweep.MEMORY_ROOT: "it is, or it holds, a folder that must stay",
        }
        goes = ["/tmp/gone", "/session/gone", "/build/gone", "/var/tmp/gone.lock", "/tmp/around"]
        review = self.review(*goes, *stays)
        before = self.contents()
        printed = self.printed(self.sandbox.python("-c", LIST_IN_USE, str(LINUX_CHECKOUT), str(review), "/tmp/used",
                                                   "/tmp/listens/socket", "/tmp/changed/new"))
        self.check_unchanged(before, printed)
        rows = [removal_guard.ListedEntry.parse(line)
                for line in self.sandbox.host_path(self.newest_list()).read_text().splitlines()]
        self.assertEqual([str(row.path) for row in rows], goes, printed)
        self.assertEqual({row.reason for row in rows}, {outside_sweep.REASON})
        self.assertTrue(all(row.fingerprint for row in rows))
        for path, reason in stays.items():
            [line] = [line for line in printed.splitlines() if line.startswith(f"stays {path!r}: ")]
            self.assertIn(reason, line)
        self.assertIn(f"test folders: {len(goes)} paths, 0.00 GiB, {len(stays)} stay", printed)
        self.assertNotIn("not-in-the-review", printed)

    def listed(self, *paths: str) -> Path:
        """Write the removal list of a review with these paths."""
        earlier = set(self.sandbox.host_path(LISTS).glob("outside-*.jsonl"))
        _ = self.printed(self.sandbox.script("scripts/lint/outside_sweep.py", "list", "--review", str(self.review(*paths))))
        [made] = set(self.sandbox.host_path(LISTS).glob("outside-*.jsonl")) - earlier
        return LISTS / made.name

    def say_yes(self) -> str:
        """Show the newest list in the producer's tab and record nate's typed yes for it."""
        lines = self.printed(self.sandbox.script("scripts/lint/sweep.py", "first-run", "outside")).splitlines()
        self.assertEqual(lines[-2], "A yes covers only the paths of this list.")
        self.assertRegex(lines[-1], r"^folders outside the model: \d+ rows, 0\.00 GiB \(outside [0-9a-f]{12}\)$")
        [command] = [line for line in lines if line.startswith("after nate's yes: ")]
        tab = self.sandbox.tab()
        _ = tab.show(lines[-1])
        _ = tab.typed("yes")
        printed = self.printed(self.sandbox.script(
            "scripts/lint/sweep.py", "approve", "--words", "yes", "--session", tab.session, shlex.split(command.partition("yes: ")[2])[-1]))
        self.assertIn("outside approved: ", printed)
        return printed

    def remove(self, status: int = 0) -> str:
        return self.printed(self.sandbox.script("scripts/lint/outside_sweep.py", "remove"), status)

    def test_only_an_unchanged_and_free_path_of_the_approved_list_goes(self) -> None:
        goes = ["/tmp/gone", "/session/gone", "/build/gone", "/var/tmp/gone.lock"]
        stays = {
            "/tmp/used": "works in it", "/var/tmp/held.lock": tmp_sweep.HOLDS_FILE, "/tmp/written": outside_sweep.CHANGED,
            "/tmp/mode": outside_sweep.CHANGED, "/tmp/replaced": outside_sweep.CHANGED, "/tmp/git-work": outside_sweep.CHANGED,
            "/tmp/linked/below": "the path has a link",
        }
        for path in (*goes, *stays):
            if path.endswith(".lock"):
                _ = self.sandbox.host_path(Path(path)).write_text("")
            else:
                _ = self.folder(path)
        gone = self.sandbox.host_path(Path("/tmp/gone"))
        kept = self.folder("/tmp/not-in-the-list")
        (gone / "part/inner").mkdir(parents=True)
        (gone / "part/link").symlink_to("/tmp/not-in-the-list")
        (gone / "part/second-name").hardlink_to(gone / "file")
        _ = self.folder("/tmp/of-a-later-list")
        self.sandbox.write_proof(outside_sweep.RULE.record)
        absent = self.folder("/tmp/absent")
        _ = self.listed(*goes, *stays, "/tmp/absent")
        _ = self.say_yes()
        # A newer list has no yes.
        _ = self.listed("/tmp/of-a-later-list")
        shutil.rmtree(absent)
        _ = (self.sandbox.host_path(Path("/tmp/written")) / "new").write_text("new work")
        self.sandbox.host_path(Path("/tmp/mode/file")).chmod(0o600)
        replaced = self.sandbox.host_path(Path("/tmp/replaced"))
        shutil.rmtree(replaced)
        _ = self.folder("/tmp/replaced")
        _ = subprocess.run(["git", "init", "-q", str(self.sandbox.host_path(Path("/tmp/git-work")))], check=True,
                           capture_output=True, timeout=10)
        linked = self.sandbox.host_path(Path("/tmp/linked"))
        _ = linked.rename(linked.with_name("moved"))
        linked.symlink_to("moved")
        before = self.contents()
        printed = self.printed(self.sandbox.python("-c", REMOVE_IN_USE, str(LINUX_CHECKOUT), "/tmp/used", "/var/tmp/held.lock"))
        going = {Path(path) for path in goes}
        for root, entries in before.items():
            after = inventory(self.sandbox.host_path(root))
            for path, entry in entries.items():
                expected = None if going.intersection((root / path, *(root / path).parents)) else entry
                self.assertEqual(after.get(path), expected, f"{root / path}\n{printed}")
        self.assertTrue(kept.is_dir())
        self.assertEqual([line for line in printed.splitlines() if line.startswith("removed ")], [f"removed {path!r}" for path in goes])
        for path, reason in stays.items():
            [line] = [line for line in printed.splitlines() if line.startswith(f"stays {path!r}: ")]
            self.assertIn(reason, line)
        self.assertEqual(printed.splitlines()[-1], f"{len(goes)} removed, 0.00 GiB; 1 were gone; {len(stays)} stay")

    def test_a_removal_does_not_follow_a_link(self) -> None:
        """The places that the links of a removed folder name stay complete."""
        outside, gone = self.folder("/session/outside"), self.folder("/tmp/gone")
        (outside / "inner").mkdir()
        _ = (outside / "inner/work").write_text("work")
        (gone / "part").mkdir()
        for name, target in {"part/to-file": "/session/outside/file", "part/to-folder": "/session/outside",
                             "part/relative": "../../../session/outside/inner", "part/above": "../..", "to-link": "part/to-folder",
                             "loop": "loop", "broken": "/session/missing"}.items():
            (gone / name).symlink_to(target)
        self.sandbox.write_proof(outside_sweep.RULE.record)
        _ = self.listed("/tmp/gone")
        _ = self.say_yes()
        before = self.contents()
        printed = self.remove()
        self.assertEqual(printed.splitlines(), ["removed '/tmp/gone'", "1 removed, 0.00 GiB; 0 were gone; 0 stay"])
        self.assertFalse(gone.exists())
        self.check_unchanged({root: {path: entry for path, entry in entries.items() if not (root / path).is_relative_to("/tmp/gone")}
                              for root, entries in before.items()}, printed)

    def test_nothing_goes_without_each_permission(self) -> None:
        """nate's yes for this list, the proof record and the removal setting start it. A stop ends it."""
        _ = self.folder("/tmp/gone")
        _ = self.folder("/build/gone")
        listing = self.listed("/tmp/gone", "/build/gone")
        before = self.contents()
        proof = self.sandbox.host_path(self.sandbox.home / "sweep" / outside_sweep.RULE.record)
        settings = self.sandbox.host_path(self.sandbox.home / "config/build_folders.conf")
        yes = self.sandbox.host_path(self.sandbox.home / removal_approval.YES_DIRECTORY / "outside.json")

        def refused(reason: str) -> None:
            printed = self.remove(status=1)
            self.assertIn(reason, printed)
            self.assertNotIn("removed ", printed)
            self.check_unchanged(before, printed)

        refused("proof record")
        self.sandbox.write_proof(outside_sweep.RULE.record)
        refused("waits for nate's approval")
        # A root record names no list.
        self.sandbox.approve(RemovalKind.OUTSIDE)
        refused("outside.json")
        self.sandbox.withdraw(RemovalKind.OUTSIDE)
        printed = self.say_yes()
        # No other removal command takes the paths.
        digest = subprocess.run(["sha256sum", str(self.sandbox.host_path(listing))], check=True, capture_output=True,
                                text=True, timeout=10).stdout.split()[0]
        printed += self.printed(self.sandbox.script(
            "scripts/lib/removal_guard.py", "remove", "--list", str(listing), "--sha256", digest))
        printed += self.printed(self.sandbox.script("scripts/lint/sweep.py", "--unused-folders"))
        self.check_unchanged(before, printed)
        proof.unlink()
        refused("proof record")
        self.sandbox.write_proof(outside_sweep.RULE.record)
        set_removal_mode(settings, "report")
        refused("removal.mode")
        set_removal_mode(settings, "remove")
        record = yes.read_text()
        _ = yes.write_text(record.replace("/tmp/gone", "/tmp/else"))
        refused("do not agree with its first_run_sha256")
        _ = yes.write_text(record)
        _ = self.printed(self.sandbox.script("scripts/lint/sweep.py", "stop", "outside"))
        refused("is stopped since")
        # A later root record does not bring back the yes that nate stopped.
        self.sandbox.approve(RemovalKind.OUTSIDE)
        approval = self.sandbox.host_path(self.sandbox.home / removal_approval.SANDBOX_APPROVALS / "outside.json")
        fields = cast(dict[str, object], json.loads(approval.read_text()))
        _ = approval.write_text(json.dumps(fields | {"approved_at": datetime.now(UTC).isoformat()}))
        refused("is older than the stop")
        self.sandbox.host_path(self.sandbox.home / removal_approval.YES_DIRECTORY / "outside.stop").unlink()
        self.assertEqual(self.remove().splitlines()[-1], "2 removed, 0.00 GiB; 0 were gone; 0 stay")


if __name__ == "__main__":
    _ = unittest.main()

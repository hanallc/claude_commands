"""Run the picture sweep against a private review root and List."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import cast, override
import unittest

from scripts.lib import removal_guard
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, PRODUCER, RemovalSandbox, inventory, set_removal_mode
from scripts.lint import picture_sweep, sweep
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_routing
from scripts.review_links import image_store

KIND = RemovalKind.UNUSED_PICTURE
FREE = ("aaaaaaaaaaaa", "bbbbbbbbbbbb")
ITEM = "cccccccccccc"
ROW = "dddddddddddd"
RECENT = "eeeeeeeeeeee"
MOUNT = "ffffffffffff"
MAIN = "0123456789ab"

MAKE_ITEM = """
from pathlib import Path
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
from scripts.lib.git_test_support import commit_repository
from scripts.production import list_records, staff, the_list

repo = Path.home() / "rust/proof"
head = commit_repository(repo, "Keep picture " + sys.argv[4], allow_empty=True)
subprocess.run(["git", "-C", repo, "update-ref", "refs/remotes/origin/main", head], check=True)
keeper = staff.StaffId(sys.argv[2])
item = the_list.add(keeper, "Check picture " + sys.argv[3], owner=keeper, source="nate", changes={"producer": keeper})
print(list_records.item_store(keeper).path(item.id))
"""


class PictureCase(unittest.TestCase):
    sandbox: RemovalSandbox = RemovalSandbox(Path())
    root: Path = Path()
    pictures: Path = Path()
    item: Path = Path()
    review: Path = Path()
    document: Path = Path()

    @override
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="picture-proof-"))).resolve()
        sandbox = self.sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        config = sandbox.host_path(sandbox.home / "config")
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={PRODUCER}\n")
        _ = write_config_fixture(config / "build_targets.conf", "repositories=proof\n")
        settings = config / "build_folders.conf"
        lines = settings.read_text().splitlines(keepends=True)
        _ = settings.write_text("".join(line for line in lines if not line.startswith("main_checkout.")
                                        or line.startswith("main_checkout.proof=")))
        sandbox.write_proof(picture_sweep.RULE.record)
        set_removal_mode(settings, "remove")
        self.root = sandbox.host_path(sandbox.home / ".local/share/review-links")
        self.pictures = self.root / image_store.CHANGE_FOLDER
        self.pictures.mkdir(parents=True)
        self.review = sandbox.host_path(sandbox.home / "rust/hanadocs/change-review" / (change_routing.PREFIX + "test.md"))
        self.review.parent.mkdir(parents=True)
        _ = self.review.write_text(f"## To review\n\n| # | Image |\n| --- | --- |\n| C1 | {ROW} |\n")
        doc = sandbox.home / "showrunner.md"
        self.document = sandbox.host_path(doc)
        _ = self.document.write_text(f"- **Change review:** {sandbox.home}/rust/hanadocs/change-review/{self.review.name}\n")
        staff = sandbox.host_path(sandbox.home / "staff.json")
        record = cast(dict[str, list[dict[str, object]]], json.loads(staff.read_text()))
        runner = next(row for row in record["rows"] if row["kind"] == "showrunner")
        runner["doc"] = {"machine": "natedev", "path": str(doc), "state": "live"}
        _ = staff.write_text(json.dumps(record))
        result = sandbox.python("-c", MAKE_ITEM, str(LINUX_CHECKOUT), PRODUCER, ITEM, MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.item = sandbox.host_path(Path(result.stdout.strip()))
        for name in FREE:
            _ = self.picture(name)

    def picture(self, name: str) -> Path:
        folder = self.pictures / name
        folder.mkdir()
        _ = (folder / "image.png").write_bytes(b"saved picture")
        _ = (folder / ".review-link-image.json").write_text(json.dumps({"id": name}))
        if name != RECENT:
            os.utime(folder, (1, 1))
        return folder

    def sweep(self, program: str = "", *, expected_status: int = 0) -> tuple[str, list[removal_guard.ListedEntry]]:
        result = (self.sandbox.python("-c", program, str(LINUX_CHECKOUT)) if program else
                  self.sandbox.script("scripts/lint/sweep.py", "--unused-folders"))
        printed = result.stdout + result.stderr
        self.assertEqual(result.returncode, expected_status, printed)
        lists = self.sandbox.host_path(self.sandbox.home / removal_guard.LIST_DIRECTORY)
        listing = lists / (lists / sweep.FULL_SWEEP_REPORT).read_text().strip()
        return printed, [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]

    def removals(self) -> list[dict[str, object]]:
        logs = self.sandbox.host_path(self.sandbox.home / "buildlog")
        records = [cast(dict[str, object], json.loads(line)) for log in logs.glob("*/*.jsonl")
                   for line in log.read_text().splitlines()]
        return [row for row in records if row.get("kind") == "sweep_trim"]


@unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
class PictureProofTests(PictureCase):
    def test_only_approved_old_unused_pictures_go(self) -> None:
        for name in (ITEM, ROW, MAIN, RECENT, "other"):
            _ = self.picture(name)
        _ = (self.root / "index.html").write_text("Keep this page.")
        (self.root / ".change-image-references.lock").touch()
        (self.pictures / "123456789abc").symlink_to(ITEM)
        nested = self.picture("123456789abd")
        (nested / "child").mkdir()
        linked = self.picture("123456789abe")
        (linked / "link").symlink_to("../../index.html")
        shared = self.picture("123456789abf")
        (self.root / "shared.png").hardlink_to(shared / "image.png")
        for folder in (nested, linked):
            os.utime(folder, (1, 1))
        base = self.sandbox.home / ".local/share/review-links" / image_store.CHANGE_FOLDER
        mount = self.picture(MOUNT)
        self.sandbox: RemovalSandbox = replace(self.sandbox, binds=((mount, base / MOUNT),))
        before = inventory(self.root)
        expected = {base / name: sum(file.stat().st_blocks * 512 for file in (self.pictures / name).iterdir())
                    for name in FREE}
        self.sandbox.withdraw(KIND)
        printed, rows = self.sweep()
        self.assertEqual(inventory(self.root), before, printed)
        self.assertCountEqual([(row.path, row.size) for row in rows if sweep.row_kind(row) is KIND],
                              list(expected.items()), printed)
        self.assertNotIn(base / ITEM, [row.path for row in rows])
        self.sandbox.approve(KIND)
        printed, rows = self.sweep()
        self.assertCountEqual([row.path for row in rows if sweep.row_kind(row) is KIND], expected, printed)
        kept = {path: entry for path, entry in before.items()
                if path.parts[:2] not in {(image_store.CHANGE_FOLDER, name) for name in FREE}}
        self.assertEqual(inventory(self.root), kept, printed)
        records = self.removals()
        self.assertCountEqual([(row["folder"], row["bytes_freed"], row["extent"], row["cause"])
                               for row in records],
                              [(str(path), size, "whole", picture_sweep.CAUSE) for path, size in expected.items()], printed)

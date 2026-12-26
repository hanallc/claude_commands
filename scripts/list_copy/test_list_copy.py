"""Check the store manifest, the copy of a store and the walls of the box."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import override
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib.git_test_support import commit_repository
from scripts.lint.memory_test_support import write_config_fixture
from scripts.list_copy import inside, list_copy, manifest, proof
from scripts.list_copy.box import HOME, INSTALLED, OUTBOX, REAL_CODE, SealedCopy, copy_store, same_start
from scripts.list_copy.manifest import Store
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_list_producer, fixture_member, recorded_showrunner

ROWS = """library_address=https://library.example/three.js
library_timeout_seconds=5
server_start_seconds=5
"""


class ManifestTests(unittest.TestCase):
    def read(self, rows: str) -> manifest.CopySettings:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(folder / "list_copy.conf", ROWS + rows)
        with patch.dict("os.environ", {"CONF_DIR": str(folder)}):
            return manifest.read()

    def test_a_row_names_the_store_its_patterns_and_the_checkouts(self) -> None:
        settings = self.read("store.list=~/state/list\nleave_out.list=*.lock\ncheckout.main=~/main\n")
        self.assertEqual(settings.stores, (Store("list", HOME / "state/list", ("*.lock",)),))
        self.assertEqual(settings.checkouts, (manifest.EmptyCheckout(HOME / "main"),))
        with self.assertRaisesRegex(ValueError, "one main checkout"):
            _ = self.read("checkout.main=~/main one:~/work/one\n")

    def test_shared_folder_settings(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rows = f"store.runs={folder}\nshared_copy.folder={folder.parent / 'bases'}\nshared_copy.max_age_minutes=15\n"
        settings = self.read(rows + "shared_copy.stores=runs\n")
        self.assertEqual(settings.base, manifest.BaseSettings(folder.parent / "bases", 15, settings.stores))
        with self.assertRaisesRegex(ValueError, "no store row"):
            _ = self.read(rows + "shared_copy.stores=missing\n")

    def test_a_store_inside_another_store_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "store list holds store orders"):
            _ = self.read("store.list=~/state\nstore.orders=~/state/orders\n")

    def test_the_committed_file_holds_no_credential(self) -> None:
        settings = manifest.read()
        keys = next(store for store in settings.stores if store.name == "review_state")
        self.assertTrue(keys.leaves_out(PurePosixPath("reply-token.key")))
        for secret in (".config/pushover/env", ".cargo/credentials.toml", ".claude/.credentials.json"):
            self.assertFalse([store.name for store in settings.stores if (HOME / secret).is_relative_to(store.path)])


class ProofRoleTests(StaffTestCase):
    def test_staff_selects_local_documents_and_merge_worktrees(self) -> None:
        main = self.root.resolve() / "main"
        worktree = main.parent / "work" / "one"
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
        _ = commit_repository(main, "Initial fixture", allow_empty=True)
        _ = subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "one", str(worktree)], check=True)
        first, second, pilot = main / "first.md", main / "second.md", main / "pilot.md"
        for document, merge in ((first, worktree), (second, main)):
            _ = document.write_text(f"- **Merge checkout:** `{merge}`\n", encoding="utf-8")
            _ = recorded_showrunner(f"fixture-{document.stem}", document)
        _ = shutil.copy2(second, pilot)
        _ = fixture_member("test_showrunner", name="fixture-pilot", doc=staff.LiveDoc(remote.local_machine(), pilot))
        _ = fixture_member("producer", name="fixture-folder", doc=staff.LiveDoc(remote.local_machine(), self.root))
        settings = manifest.CopySettings("https://library.example/three.js", 5, (Store("staff", self.staff_file),),
                                         (manifest.EmptyCheckout(main),))
        selected = manifest.with_productions(settings, self.staff_file)
        self.assertCountEqual([store.path for store in selected.stores], [self.staff_file, first, second, pilot])
        self.assertEqual(selected.checkouts, (manifest.EmptyCheckout(main, (("one", worktree),)),))

        covered = main / "covered"
        covered.mkdir()
        shared = covered / "shared.md"
        _ = shutil.copy2(first, shared)
        _ = recorded_showrunner("fixture-shared", shared)
        configured = replace(settings, stores=(*settings.stores, Store("covered", covered)))
        selected = manifest.with_productions(configured, self.staff_file)
        self.assertCountEqual([store.path for store in selected.stores], [self.staff_file, covered, first, second, pilot])
        self.assertEqual(selected.checkouts, (manifest.EmptyCheckout(main, (("one", worktree),)),))

    def test_roles_follow_the_config_and_the_lowest_suitable_id(self) -> None:
        _ = fixture_member("producer", name="fixture-other")
        keeper = fixture_list_producer()
        document = self.root / "production.md"
        document.touch()
        parent = recorded_showrunner("fixture-present", document)
        missing = recorded_showrunner("fixture-absent", self.root / "missing.md")
        units = [fixture_member("unit", name=f"fixture-role-{i}", parent=parent.id) for i in range(5)]
        exited, paused, absent, first, second = sorted(units, key=lambda unit: unit.id)
        snapshot = staff.local_snapshot()
        others = [row for row in snapshot.rows if row.kind != "unit"]
        rows = [*others, replace(exited, exited=staff.Exited("today", "fixture", "stop")),
                replace(paused, paused=staff.Paused("today", "fixture", "hold")),
                replace(absent, parent=staff.ReportsTo(missing.id)), first, second]
        for order in (rows, rows[::-1]):
            _ = self.write_document({"schema": snapshot.schema, "rows": [row.to_json() for row in order], "pending_retire": []})
            producer, unit = inside.proof_roles()
            self.assertEqual((producer.row.id, unit.row.id), (keeper.id, first.id))

    def test_unavailable_roles_stop_the_proof(self) -> None:
        keeper = fixture_list_producer()
        parent = recorded_showrunner("fixture-empty", self.root / "missing.md")
        _ = fixture_member("unit", name="fixture-alone", parent=parent.id)
        with self.assertRaisesRegex(ValueError, "no suitable unit.*session.*paused.*exited.*production document"):
            _ = inside.proof_roles()
        self.forget_rows(keeper.id)
        with self.assertRaisesRegex(ValueError, "page.list.owner.*no staff row"):
            _ = inside.proof_roles()


class CopyTests(unittest.TestCase):
    def test_a_copy_keeps_modes_and_links_and_leaves_out_the_patterns(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = folder / "store"
        (source / "private").mkdir(parents=True)
        (source / "private").chmod(0o700)
        _ = (source / "private/L1.md").write_text("one", encoding="utf-8")
        _ = (source / "a.lock").write_text("", encoding="utf-8")
        (source / "linked").symlink_to("private")
        copy_store(Store("list", source, ("*.lock",)), folder / "copy")
        self.assertEqual(sorted(path.name for path in (folder / "copy").iterdir()), ["linked", "private"])
        self.assertTrue((folder / "copy/linked").is_symlink())
        self.assertEqual((folder / "copy/private").stat().st_mode & 0o777, 0o700)
        self.assertEqual((folder / "copy/private/L1.md").read_text(encoding="utf-8"), "one")

    def test_commit_during_object_copy(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        live, copied = folder / "live", folder / "copy"
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(live)], check=True)
        initial = commit_repository(live, "Initial version", allow_empty=True)
        history = live / ".git"
        walk = os.walk

        def objects_first(root: Path) -> Iterator[tuple[str, list[str], list[str]]]:
            for current, folders, files in walk(root):
                if Path(current) == history:
                    folders.sort(key=lambda name: name != "objects")
                elif Path(current) == history / "objects":
                    folders.sort(key=lambda name: name == "pack")
                elif Path(current) == history / "objects/pack":
                    # The walk has listed every loose object. The new commit cannot enter the copy.
                    _ = commit_repository(live, "Concurrent change", allow_empty=True)
                yield current, folders, files

        with patch.object(os, "walk", new=objects_first):
            copy_store(Store("document_history", history), copied / ".git")
        result = subprocess.run(["git", "-C", str(copied), "log", "-1", "--format=%H"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), initial)

    def test_a_missing_store_is_an_error(self) -> None:
        with self.assertRaisesRegex(FileNotFoundError, "store list is missing"):
            copy_store(Store("list", Path("/no/such/store")), Path("/no/such/copy"))


class SameStartTests(unittest.TestCase):
    def test_the_second_copy_keeps_the_start(self) -> None:
        first = SealedCopy(Path(self.enterContext(tempfile.TemporaryDirectory())) / "first")
        record = first.path(HOME / "list/L1.md")
        for folder in (record.parent, first.work, first.folder / "tmp"):
            folder.mkdir(parents=True)
        _ = (first.folder / "outside-home").write_text("", encoding="utf-8")
        _ = record.write_text("start", encoding="utf-8")
        with same_start(first) as second:
            _ = record.write_text("changed by the first run", encoding="utf-8")
            self.assertEqual(second.path(HOME / "list/L1.md").read_text(encoding="utf-8"), "start")
            _ = second.path(HOME / "list/L1.md").write_text("changed by the second run", encoding="utf-8")
            self.assertEqual(record.read_text(encoding="utf-8"), "changed by the first run")
        self.assertFalse(second.folder.exists())


class SealTests(unittest.TestCase):
    def test_a_writable_place_outside_the_copy_is_a_leak(self) -> None:
        copy = SealedCopy(Path("/copies/list-copy-1"))
        inside = "/copies/list-copy-1/root/home/one at /home/one"
        self.assertTrue(list_copy.mount_checks(copy, [inside])[0]["passed"])
        self.assertFalse(list_copy.mount_checks(copy, [inside, "/home/one at /home/one"])[0]["passed"])
        self.assertFalse(list_copy.mount_checks(copy, [])[0]["passed"])
        for target, options, accepted in (
            ("/store", "upperdir=/copies/list-copy-1/layers/0/upper", True),
            ("/store", "upperdir=/other/list-copy-1/upper", False),
            ("/store", "lowerdir=/base", False),
            ("/dev/store", "upperdir=/other/upper", False),
        ):
            with self.subTest(target=target, options=options):
                line = f"20 10 0:5 / {target} rw - overlay overlay rw,{options},workdir=/work"
                with patch.object(Path, "read_text", return_value=line):
                    writable = proof.writable_mounts()
                self.assertEqual(list_copy.mount_checks(copy, [inside, *writable])[0]["passed"], accepted)


@unittest.skipUnless(shutil.which("bwrap"), "this machine has no bwrap")
class BoxTests(unittest.TestCase):
    copy: SealedCopy = SealedCopy(Path())

    @override
    def setUp(self) -> None:
        self.copy = SealedCopy(Path(self.enterContext(tempfile.TemporaryDirectory())))
        for folder in (self.copy.path(INSTALLED / "docs"), self.copy.work, self.copy.folder / "tmp"):
            folder.mkdir(parents=True)
        _ = (self.copy.folder / "outside-home").write_text("", encoding="utf-8")
        (self.copy.work / OUTBOX.name).touch()

    def shell(self, script: str) -> str:
        result = self.copy.run(["/bin/sh", "-c", script], timeout=60)
        return f"{result.returncode} {result.stdout.strip()}"

    def test_a_write_stays_in_the_copy_and_the_programs_are_read_only(self) -> None:
        self.assertEqual(self.shell("echo one > ~/note && cat ~/note"), "0 one")
        self.assertEqual(self.copy.path(HOME / "note").read_text(encoding="utf-8"), "one\n")
        self.assertFalse((HOME / "note").exists())
        self.assertFalse(self.shell(f"echo one >> {INSTALLED}/CLAUDE.md").startswith("0"))
        self.assertFalse(self.shell("echo one > /note").startswith("0"))

    def test_the_box_has_no_network_and_no_runtime_folder(self) -> None:
        self.assertEqual(self.shell("cat /proc/net/route | wc -l; ls /run"), "0 1\ncurrent-system")

    def test_a_send_and_a_model_call_go_to_the_outbox(self) -> None:
        shown = self.shell(f"{INSTALLED}/scripts/lib/py {INSTALLED}/scripts/message/send.py --to one --text two")
        self.assertEqual(shown, "0 SENT: outbox of the sealed copy")
        schema = json.dumps({"type": "object", "properties": {"failed": {"type": "array"}}})
        shown = self.shell(f"claude -p --json-schema '{schema}' text")
        self.assertEqual(shown, '0 {"is_error": false, "structured_output": {"failed": []}}')
        self.assertTrue(self.shell("codex exec").startswith("1"))
        lines = [json.loads(line)["program"] for line in (self.copy.work / OUTBOX.name).read_text().splitlines()]
        self.assertEqual(lines, ["send", "claude", "codex"])

    def test_the_driver_code_sees_the_real_send_module(self) -> None:
        shown = self.shell(f"cat {REAL_CODE}/scripts/message/send.py | wc -l")
        self.assertGreater(int(shown.split()[1]), 1000)


if __name__ == "__main__":
    _ = unittest.main()

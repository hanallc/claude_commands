"""Check review lines on incoming commits and publish one row per visible change.

Every test works in a temporary git repository and a temporary list; none reads or writes hanadocs.
"""
from __future__ import annotations

from scripts.production import item_changes, list_destination, list_settings, new_records
from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.production.staff_test_support import foreign_hostname

import errno
import fcntl
import hashlib
import io
import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from collections.abc import Callable, Generator
from datetime import UTC, date, datetime, timedelta
from dataclasses import dataclass, replace
from pathlib import Path
from typing import ClassVar, TextIO, cast, override
from unittest import mock
from uuid import UUID


from scripts.production import change_review, delivery_store, exclusions_check, investigation, record_store, the_list
from scripts.lib import conf, copy_record, file_lock, main_push_lock, session_folder
from scripts.lib.atomic_file import sync_folder, write_text_atomic
from scripts.lib.checkout_test_support import write_python_tool
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import config_environment
from scripts.notify import review
from scripts.message import session_send
from scripts.production import (
    showrunners, staff, change_routing, delivery_state, merge_checkpoint, session_staff, production_doc, unit_config, unit_lookup,
)
from scripts.agents import remote
from scripts.production.production_doc import Production
from zoneinfo import ZoneInfo
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, recorded_showrunner, recorded_unit
from scripts.production import showrunner_tree
from scripts.production.change_review import Invisible, Malformed, Visible
from scripts.production.change_review_test_support import (
    fixture_image, fixture_row_image, pictured_changes, pictured_publication, pictured_review_lines,
)
from scripts.review_links import change_page, console, image_store, images, list_page, review_events, review_later

# Importable once change_review has put scripts/lib on the path.
from scripts.lib import scratch
from scripts.lib import urgency
from scripts.worktree import worktree_records, worktrees
from scripts.lib.fork_test_support import ForkChild, ForkChildren
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.production.cli_fixture import invoke_cli

TIMER_DOCS = showrunners.timer_docs

LIST = """# Change review list

## To review

| # | Change | Merged | On the Mac build | How to check |
| --- | --- | --- | --- | --- |
| C76 | Panels keep shields | 2026-10-14 | not yet | Launch Hana |
| C77 | Fonts redraw | 2026-10-14 | not yet | Change a font |

## Questions: later

| C80 | a closed row elsewhere still counts | 2026-10-01 | yes | - |

## Reviewed

| # | Change | Verdict | Date |
| --- | --- | --- | --- |
| C70 | Older | works | 2026-10-13 |
"""
GRID = Visible("The grid fades more gently", "Run `hana` in a natedev terminal", "The grid lines fade out farther away")
SEE = f"Change-Review: {GRID.change} | {GRID.check} | {GRID.see}"
GRID_WITH_IMAGE = replace(GRID, image="012345abcdef")
SEE_WITH_IMAGE = SEE + " | image " + GRID_WITH_IMAGE.image
DEMO_DOC = Path("worktrees/demo-trunk/docs/plans/demo-production.md")
PRODUCTION = Path.home() / DEMO_DOC
DOC = "demo"
DEMO_ID = fixture_runtime_id("showrunner::demo")
KEEPER_ID = staff.StaffId(fixture_runtime_id("producer::review-keeper"))


def register_list_keeper() -> None:
    _ = fixture_member("producer", name="review-keeper", runtime_id=KEEPER_ID)


def setUpModule() -> None:
    """Keep the verdict state and scratch folders in the module fixture."""
    unittest.enterModuleContext(foreign_hostname())
    folder = Path(tempfile.mkdtemp(prefix="change-review-fixture-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, folder)
    home = folder / "home"
    home.mkdir()
    environment = staff.child_environment(fixture_git_environment(folder))
    for key in ("BASH_ENV", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SESSION_ID", "CODEX_HOME",
                "CODEX_SESSION_ID", "CODEX_THREAD_ID", "UNIT_RUN_DIR"):
        _ = environment.pop(key, None)
    unittest.enterModuleContext(mock.patch.dict(os.environ, {
        **environment,
        **config_environment(folder / "config"),
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
        "NOTIFIER_SESSIONS_DIR": str(folder / "session-records"), session_folder.ROOT_ENV: str(folder / "sessions"),
        "STAFF_FILE": str(folder / "staff.json"), "NEXT_STATE_DIR": str(folder),
        "REVIEW_LINKS_ROOT": str(folder / "links"), "CHANGE_REVIEW_DIR": str(folder),
        "SHOWRUNNER_STATE_DIR": str(folder / "showrunner-state"),
        "UNIT_HISTORY_DIR": str(folder / "history"), copy_record.ROOT_ENV: str(folder / "scratch"),
        copy_record.COPIES_ENV: str(folder / "copies"),
        scratch.HOLDS_ENV: str(folder / "holds.json")}, clear=True))

    unittest.enterModuleContext(accepting_console_text())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(folder / "notify")}))
    _ = unittest.enterModuleContext(mock.patch.object(sys.modules[__name__], "PRODUCTION", home / DEMO_DOC))
    fallback = fixture_member("showrunner", name="fixture")
    _ = fixture_member("showrunner", name="demo", runtime_id=DEMO_ID,
                       doc=staff.LiveDoc(remote.local_machine(), PRODUCTION))
    register_list_keeper()
    _ = (folder / "config" / "console.conf").write_text(
        f"page.list.owner={KEEPER_ID}\nowner.default={fallback.id}\n")
    _ = unittest.enterModuleContext(mock.patch.object(showrunners, "timer_docs", return_value={}))


def producer_rows(root: Path, documents: dict[str, Path], lists: dict[Path, str],
                    *, selected_rows: dict[Path, set[str]] | None = None) -> None:
    """Give the selected fixture rows Producer ids and staff records."""
    runners: dict[str, staff.StaffRow] = {}
    for name, doc in documents.items():
        runners[name] = fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), doc))
        text = doc.read_text() if doc.exists() else f"# {name}\n"
        if "**Change review:**" not in text:
            text += f"- **Change review:** `{next(iter(lists))}`\n"
        _ = doc.write_text(text)
    for path, default in lists.items():
        rows = change_review.pending(path)
        text = path.read_text()
        for row in rows:
            if selected_rows is not None and row["#"] not in selected_rows.get(path, set[str]()):
                continue
            owner = row.get("Production") or default
            if owner not in runners:
                continue
            name = "fixture-" + owner + "-" + path.stem.replace(" ", "-") + "-" + row["#"]
            member = fixture_member("unit", name=name, parent=runners[owner].id,
                                    worktree=staff.PresentWorktree(remote.local_machine(), root / name))
            if "| Producer |" not in text:
                lines = text.splitlines()
                header = next(i for i, line in enumerate(lines) if line.startswith("| # |"))
                lines[header] += " Producer |"
                lines[header + 1] += " --- |"
                for i in range(header + 2, len(lines)):
                    if lines[i].startswith("| C"):
                        lines[i] += " |"
                text = "\n".join(lines) + "\n"
            columns = next(line for line in text.splitlines() if line.startswith("| # |")).strip("|").split("|")
            index = [column.strip() for column in columns].index("Producer")
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.startswith(f"| {row['#']} |"):
                    cells = line.strip("|").split("|")
                    cells[index] = " " + str(member.id) + " "
                    lines[i] = "|" + "|".join(cells) + "|"
                    break
            text = "\n".join(lines) + "\n"
        if not text.startswith("---\n"):
            docs = "".join(f"  - {doc}\n" for doc in documents.values())
            text = f"---\nshowrunner: {default}\nproductions:\n{docs}---\n" + text
        _ = path.write_text(text)


@dataclass(frozen=True)
class FixtureTemplate:
    """One built fixture root, copied into each later test root of the same class."""
    folder: Path
    built_root: str
    naming_files: tuple[str, ...]
    unit: staff.StaffId

    @classmethod
    def save(cls, root: Path, unit: staff.StaffId) -> FixtureTemplate:
        folder = Path(tempfile.mkdtemp(prefix="change-review-template-"))
        _ = subprocess.run(["cp", "-a", f"{root}/.", str(folder)], check=True)
        # Absolute paths of the build root are in staff.json, the doc, git remotes and clone reflogs.
        naming = tuple(str(path.relative_to(folder)) for path in folder.rglob("*")
                       if path.is_file() and not path.is_symlink() and str(root).encode() in path.read_bytes())
        return cls(folder, str(root), naming, unit)

    def restore(self, root: Path) -> None:
        _ = subprocess.run(["cp", "-a", f"{self.folder}/.", str(root)], check=True)
        for name in self.naming_files:
            path = root / name
            _ = path.write_bytes(path.read_bytes().replace(self.built_root.encode(), str(root).encode()))


class ProducerFixture(unittest.TestCase):
    # A class that sets no other per-test state before setUp copies the first built fixture.
    copies_fixture: ClassVar[bool] = False
    fixture_template: ClassVar[FixtureTemplate | None] = None
    root: Path = Path()
    repo: Path = Path()
    doc: Path = Path()
    listing: Path = Path()
    unit: staff.StaffRow

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.unit = staff.StaffRow(staff.StaffId(""), "unit", "", staff.StaffRoot(), current_session=staff.StaffId(""), unit_type=staff.UnitDetails("direct"))


    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.doc = self.root / "top.md"
        self.listing = self.root / "change-review - top.md"
        self.enterContext(mock.patch.dict(os.environ, {"STAFF_FILE": str(self.root / "staff.json"),
            "CHANGE_REVIEW_DIR": str(self.root), "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "NEXT_STATE_DIR": str(self.root / "next"), "UNIT_HISTORY_DIR": str(self.root / "history"),
            "GIT_AUTHOR_DATE": "2026-11-13T12:00:00Z", "GIT_COMMITTER_DATE": "2026-11-13T12:00:00Z"}))
        # The first test of a class builds the fixture with real git; each later test copies it.
        template = type(self).__dict__.get("fixture_template")
        if not self.copies_fixture:
            self.build_fixture()
        elif isinstance(template, FixtureTemplate):
            template.restore(self.root)
            self.fixture_paths()
            unit = staff.by_id(template.unit)
            assert unit is not None
            self.unit = unit
        else:
            self.build_fixture()
            template = FixtureTemplate.save(self.root, self.unit.id)
            type(self).addClassCleanup(shutil.rmtree, template.folder)
            type(self).fixture_template = template
        register_list_keeper()

    def build_fixture(self) -> None:
        _ = self.git("init", "-b", "main")
        _ = self.git("config", "user.name", "Producer fixture")
        _ = self.git("config", "user.email", "producer@example.invalid")
        _ = self.git("commit", "--allow-empty", "-m", "Initial")
        origin = self.root / "origin.git"
        _ = self.git("init", "--bare", str(origin))
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "origin", "main")
        self.unit = self.branch_unit("new", "unit", "old-branch", "old-plan.md")
        _ = self.doc.write_text(f"# Top\n- **Repository:** `{self.repo}`\n- **Merge branch:** `main`\n"
            + f"- **Change review:** `{self.listing}`\n")

    def fixture_paths(self) -> None:
        """Set the paths that the fixture build moves, after a copy restores the fixture."""

    def branch_unit(self, unit: str, folder: str, branch: str, plan: str) -> staff.StaffRow:
        row = recorded_unit("top", unit, self.root / folder, self.doc, plan=plan)
        _ = subprocess.run(["git", "-C", str(self.root / folder), "checkout", "-q", "-B", branch], check=True)
        return row

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", "-C", str(cwd or self.repo), *arguments], capture_output=True,
                              text=True, check=True).stdout.strip()

    def record_unit_commit(self, checkpoint: str, unit: str) -> None:
        record = staff.snapshot()
        documents = [self.doc]
        for row in sorted(record.find(kind="unit"), key=lambda row: isinstance(row.worktree, staff.RemovedWorktree)):
            parent = record.parent_of(row)
            if parent is not None and isinstance(parent.doc, (staff.LiveDoc, staff.WrappedDoc)):
                if parent.doc.path not in documents:
                    documents.append(parent.doc.path)
        source = change_review.unit_branches(documents).get(unit)
        path = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps({"schema_version": 1, "event_type": "checkpoint",
            "checkpoint_commit": checkpoint, "owner_staff_id": source.producer if source is not None else "",
            "status": "completed", "unit": unit, "working_dir": str(source.worktree) if source is not None else ""}) + "\n")

    def merge(self, name: str = "old-branch", change: str = "A visible change") -> str:
        _ = self.git("checkout", "-b", name)
        _ = self.git("commit", "--allow-empty", "-m",
            pictured_review_lines(f"checkpoint({name}): change\n\nChange-Review: {change} | Read | Proof"))
        self.record_unit_commit(self.git("rev-parse", "HEAD"), name)
        _ = self.git("checkout", "main")
        _ = self.git("merge", "--no-ff", name, "-m", f"Merge {name} into main")
        _ = self.git("push", "origin", "main")
        return self.git("rev-parse", "HEAD")

class ProducerImageRequirementTests(ProducerFixture):
    copies_fixture: ClassVar[bool] = True
    def test_add_refuses_a_visible_row_without_an_image(self) -> None:
        code, output, error = run("add", "--production", "top", "--change", "No image", "--check", "Read", "--see", "Proof")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("change_review.py image --image <png>", error)
        self.assertIn("--output <text file>", error)
        self.assertFalse(self.listing.exists())

    def test_edit_requires_an_image_and_never_clears_an_existing_image(self) -> None:
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        arguments = ("edit", "--production", "top", "--list", str(self.listing), "--row", "C76",
                     "--change", "Edited", "--check", "Read", "--see", "Proof")
        code, output, error = run(*arguments)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("C76", error)
        self.assertIn("change_review.py image --image <png>", error)
        self.assertEqual(self.listing.read_bytes(), before)
        image = fixture_image()
        self.assertEqual(run(*arguments, "--image", image)[0], 0)
        self.assertEqual(run(*arguments)[0], 0)
        self.assertEqual(change_review.pending(self.listing)[0][change_review.IMAGE], image)

    def test_edit_fills_the_check_steps_of_a_record_entry_with_no_image(self) -> None:
        entry = LIST.replace("| not yet | Launch Hana |", f"| not yet | {delivery_store.ENTRY_CHECK}. You see: The change |", 1)
        _ = self.listing.write_text(entry)
        arguments = ("edit", "--production", "top", "--list", str(self.listing), "--row", "C76",
                     "--change", "Edited", "--check", "Read", "--see", "Proof. No image: the picture is gone")
        code, _, error = run(*arguments)
        self.assertEqual((code, error), (0, ""))
        row = change_review.pending(self.listing)[0]
        self.assertEqual((row["Change"], row[change_review.IMAGE]), ("Edited", ""))
        self.assertIn("No image: the picture is gone", row[change_review.CHECK])
        code, _, error = run(*arguments)
        self.assertEqual(code, 1)
        self.assertIn("C76", error)

    def test_edit_corrects_the_words_of_no_visible_change_with_no_image(self) -> None:
        hidden = f"{delivery_store.HIDDEN_CHECK}. You see: {delivery_store.HIDDEN_SEE}"
        label = f"{delivery_store.NO_VISIBLE_CHANGE}: "
        _ = self.listing.write_text(LIST.replace("Panels keep shields | 2026-10-14 | not yet | Launch Hana |",
                                                 f"{label}old words | 2026-10-14 | not yet | {hidden} |", 1))
        batch_file = self.root / "batch.json"
        for command, start in (("edit", label), ("edit", ""), ("batch", label), ("batch", "")):
            with self.subTest(command=command, start=start):
                words = f"the {command} text {'with' if start else 'without'} the label"
                fields = {"production": "top", "list": str(self.listing), "row": "C76", "change": start + words,
                          "check": delivery_store.HIDDEN_CHECK, "see": delivery_store.HIDDEN_SEE}
                _ = batch_file.write_text(json.dumps([{"op": "edit", **fields}]))
                arguments = (("batch", "--file", str(batch_file)) if command == "batch"
                             else ("edit", *(part for name, value in fields.items() for part in (f"--{name}", value))))
                code, _, error = run(*arguments)
                self.assertEqual((code, error), (0, ""))
                row = change_review.pending(self.listing)[0]
                self.assertEqual((row["Change"], row[change_review.CHECK], row[change_review.IMAGE]), (label + words, hidden, ""))

    def test_edit_with_no_image_refuses_a_change_that_is_visible_before_or_after_it(self) -> None:
        hidden = (delivery_store.HIDDEN_CHECK, delivery_store.HIDDEN_SEE)
        unlabeled = LIST.replace("| not yet | Launch Hana |", f"| not yet | {hidden[0]}. You see: {hidden[1]} |", 1)
        saved = unlabeled.replace("Panels keep shields", f"{delivery_store.NO_VISIBLE_CHANGE}: old words", 1)
        batch_file = self.root / "batch.json"
        steps = f"{hidden[0]} on the home page. Open Settings"
        for name, text, (check, see) in (
                ("a visible change gets hidden words", LIST, hidden),
                ("a change without the label has hidden words", unlabeled, hidden),
                ("a hidden change gets check steps", saved, ("Open the page", "A green light")),
                ("check steps start with the hidden words", saved, (steps, "A green light")),
                ("saved steps start with the hidden words", saved.replace(hidden[0], steps, 1), hidden)):
            _ = self.listing.write_text(text)
            fields = {"production": "top", "list": str(self.listing), "row": "C76", "change": "Edited",
                      "check": check, "see": see}
            _ = batch_file.write_text(json.dumps([{"op": "edit", **fields}]))
            for arguments in (("edit", *(part for key, value in fields.items() for part in (f"--{key}", value))),
                              ("batch", "--file", str(batch_file))):
                with self.subTest(name=name, command=arguments[0]):
                    code, _, error = run(*arguments)
                    self.assertEqual(code, 1)
                    self.assertIn("C76: a visible row requires an image", error)
                    self.assertEqual(self.listing.read_text(), text)

    def test_batch_edit_of_a_record_entry_with_no_image_is_refused(self) -> None:
        text = LIST.replace("| not yet | Launch Hana |", f"| not yet | {delivery_store.ENTRY_CHECKS[0]}. You see: x |", 1)
        _ = self.listing.write_text(text)
        batch_file = self.root / "batch.json"
        _ = batch_file.write_text(json.dumps([{"op": "edit", "production": "top", "list": str(self.listing), "row": "C76",
                                               "change": "Edited", "check": "Open the page", "see": "A green light"}]))
        code, _, error = run("batch", "--file", str(batch_file))
        self.assertEqual(code, 1)
        self.assertIn("C76: a visible row requires an image", error)
        self.assertEqual(self.listing.read_text(), text)

    def test_batch_names_every_imageless_row_and_writes_nothing(self) -> None:
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes(), self.listing.stat().st_mtime_ns
        batch_file = self.root / "batch.json"
        _ = batch_file.write_text(json.dumps([
            {"op": "edit", "production": "top", "list": str(self.listing), "row": row,
             "change": "Edited", "check": "Read", "see": "Proof"}
            for row in ("C76", "C77")]))
        with mock.patch.object(change_review, "write_text_atomic") as write:
            code, output, error = run("batch", "--file", str(batch_file))
        self.assertEqual((code, output), (1, ""))
        for index, row in enumerate(("C76", "C77")):
            self.assertIn(f"batch item {index}: {row}:", error)
        self.assertIn("change_review.py image --image <png>", error)
        self.assertEqual((self.listing.read_bytes(), self.listing.stat().st_mtime_ns), before)
        write.assert_not_called()

class NativeVerdictTests(unittest.TestCase):
    def test_withdraw_preserves_a_pending_verdict_until_recovery_delivers_it(self) -> None:
        from scripts.review_links import change_page, review_page, test_review_page

        case = test_review_page.ReviewPageTests('runTest')
        case.setUp()
        self.addCleanup(case.doCleanups)
        delivery, _ = review_page.submit(case.root, case.body('page-owner/C1', 'works', 'Clear numbers'), case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        listing = delivery.page.review_list
        record = case.status.path(delivery.page, delivery.row)
        before = listing.read_bytes(), record.read_bytes()
        arguments = ('withdraw', '--production', 'page-owner', '--list', str(listing),
                     '--row', delivery.row, '--reason', 'The change was reverted')
        self.assertEqual(run(*arguments), (1, '', 'C1 has a pending verdict message. Withdraw it after delivery.\n'))
        self.assertEqual((listing.read_bytes(), record.read_bytes()), before)
        read_text = Path.read_text

        def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path == record:
                raise PermissionError('fixture record is unreadable')
            return read_text(path, encoding=encoding, errors=errors)

        with mock.patch.object(Path, 'read_text', new=read):
            code, output, error = run(*arguments)
        self.assertEqual((code, output), (1, ''))
        self.assertIn('fixture record is unreadable', error)
        self.assertEqual((listing.read_bytes(), record.read_bytes()), before)

        for damaged in (b'{', b'{"verdict":{"state":"pending"}}',
                        b'{"kind":"verdict","state":"pending","attempt":""}'):
            with self.subTest(damaged=damaged):
                _ = record.write_bytes(damaged)
                code, output, error = run(*arguments)
                self.assertEqual((code, output), (1, ''))
                self.assertIn('cannot read its verdict delivery record', error)
                self.assertEqual((listing.read_bytes(), record.read_bytes()), (before[0], damaged))
            _ = listing.write_bytes(before[0])
        _ = record.write_bytes(before[1])
        self.assertEqual(case.fixture.messages, [])

        change_page.recover_pending(change_page.DeliveryStatus(case.root))
        self.assertCountEqual([recipient for recipient, _, _ in case.fixture.messages],
                              ['builder-unit', 'page-owner'])
        for _, _, message in case.fixture.messages:
            self.assertIn('Change review: works: Clear numbers', message)
        self.assertEqual(run(*arguments)[0], 0)
        row = next(row for row in change_review.review_rows(listing) if row['#'] == delivery.row)
        self.assertEqual(row['Verdict'], 'withdrawn')

    def test_native_verdict_keeps_the_exchange_locked_until_the_list_save(self) -> None:
        from scripts.review_links import change_page, review_page, test_review_page

        case = test_review_page.ReviewPageTests('runTest')
        case.setUp()
        self.addCleanup(case.doCleanups)
        delivery, _ = review_page.submit(case.root, case.body('page-owner/C1', 'validate', 'Check the current case.'), case.status)
        assert isinstance(delivery, change_page.MessageDelivery)
        change_page.deliver(delivery, case.status)
        lock = case.root/'.review-link-delivery.lock'
        record_verdict = cast(Callable[..., object], change_review.record_verdict)
        blocked: list[bool] = []

        def replace_before_write(*args: object, **kwargs: object) -> object:
            with file_lock.exclusive(lock, wait=False) as held:
                blocked.append(held == file_lock.LockResult.BUSY)
                if held == file_lock.LockResult.ACQUIRED:
                    case.status.write_slots(delivery.page, delivery.row,
                        change_page.DeliverySlots(change_page.NoDelivery(), change_page.NoDelivery(),
                            change_page.OpenQuestion('replacement', 'A newer question.', change_page.NoDelivery())))
            return record_verdict(*args, **kwargs)

        with mock.patch.object(change_review, 'record_verdict', side_effect=replace_before_write):
            result = change_review.save_verdict(delivery.page.review_list, delivery.row, 'works', case.fixture.production,
                                                validation_id=delivery.attempt)
        self.assertEqual(blocked, [True], 'The replacement cannot enter between the exchange check and the list save.')
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertIsInstance(case.status.slots(delivery.page, delivery.row).question, change_page.NoQuestion)
        self.assertEqual(next(row['Verdict'] for row in change_review.review_rows(delivery.page.review_list)
                              if row['#'] == delivery.row), 'works')

    def test_validation_fault_reopens_a_change_without_a_review_log(self) -> None:
        from scripts.review_links import review_items, test_review_page

        case = test_review_page.ReviewPageTests('runTest')
        case.setUp()
        self.addCleanup(case.doCleanups)
        listing = case.fixture.review_list
        sent = {'attempt': 'check-id', 'state': 'sent', 'feedback': 'Check the spacing.'}
        for row, fields, identity in (
            ('C1', {'validation': sent}, 'check-id'),
            ('C2', {'kind': 'validation', **sent}, 'check-id'),
            ('C3', {'feedback': 'Check the spacing.'}, ''),
        ):
            with self.subTest(row=row):
                pending = next(item for item in change_review.pending(listing) if item['#'] == row)
                self.assertFalse(pending.get('Review log'))
                record = change_routing.delivery_path(case.root, listing, row)
                record.parent.mkdir(parents=True, exist_ok=True)
                handed_at = '2026-11-16T12:49:08-05:00'
                _ = record.write_text(json.dumps({**fields, 'waiting_why': 'The showrunner checks the spacing.',
                                                  'handed_at': handed_at}))
                result = change_review.save_verdict(listing, row, 'not works: the spacing differs',
                                                   case.fixture.production, validation_id=identity)
                self.assertIsInstance(result, change_review.VerdictSaved)
                item = next(item for item in review_items.read(case.root) if item.key == f'page-owner/{row}')
                self.assertEqual(item.state, review_items.ReviewState.OPEN)
                self.assertIn(row, [pending['#'] for pending in change_review.pending(listing)])
                self.assertEqual(item.log[-1].words, 'Check found a problem: not works: the spacing differs')
                saved = next(item for item in change_review.pending(listing) if item['#'] == row)
                self.assertEqual(change_review.current_verdict(saved), change_review.CurrentChangeVerdict(
                    change_review.ChangeVerdictKind.NOT_WORKS, 'not works: the spacing differs', fault_pressed=False,
                ))
                slots = change_routing.delivery_slots(record)
                self.assertFalse(slots.validation_requested)
                self.assertEqual(slots.waiting_why, 'The showrunner checks the spacing.')
                self.assertEqual(cast(dict[str, object], json.loads(record.read_text())).get('handed_at'), handed_at)

    def test_native_verdict_uses_the_current_validation_id(self) -> None:
        from scripts.review_links import change_page, question_record, review_items, review_page, test_review_page

        for verdict in ('works', 'not works: the spacing differs'):
            for supplied in ('missing', 'old', 'current'):
                with self.subTest(verdict=verdict, supplied=supplied):
                    case = test_review_page.ReviewPageTests('runTest')
                    case.setUp()
                    try:
                        key = 'page-owner/C1'
                        current, _ = review_page.submit(
                            case.root, case.body(key, 'validate', 'Check the current case.'), case.status)
                        assert isinstance(current, change_page.MessageDelivery)
                        change_page.deliver(current, case.status)
                        listing = current.page.review_list
                        record = case.status.path(current.page, current.row)
                        before = listing.read_bytes(), record.read_bytes()
                        messages = list(case.fixture.messages)
                        with self.assertRaisesRegex(question_record.AnswerRefused, 'already with the showrunner'):
                            _ = review_page.submit(case.root, case.body(key, 'validate', 'Check a second case.'), case.status)
                        self.assertEqual((listing.read_bytes(), record.read_bytes(), case.fixture.messages),
                                         (*before, messages))
                        identity = {'missing': '', 'old': 'old-validation-id', 'current': current.attempt}[supplied]
                        arguments = ('verdict', '--production', 'page-owner', '--list', str(listing),
                                     '--row', 'C1', '--verdict', verdict)
                        if supplied != 'current':
                            result = (change_review.save_verdict(listing, 'C1', verdict, case.fixture.production)
                                      if supplied == 'missing' else
                                      change_review.save_verdict(listing, 'C1', verdict, case.fixture.production, validation_id=identity))
                            self.assertIsInstance(result, change_review.VerdictRefused)
                            assert isinstance(result, change_review.VerdictRefused)
                            reason = 'this question id does not match the current question'
                            self.assertEqual((result.lines, result.reason), ([], reason))
                            args = arguments+('--validation', identity) if identity else arguments
                            code, output, errors = run(*args)
                            self.assertEqual((code, output, errors.strip()), (1, '', reason))
                            self.assertEqual((listing.read_bytes(), record.read_bytes()), before)
                            continue
                        if verdict == 'works':
                            result = change_review.save_verdict(listing, 'C1', verdict, case.fixture.production, validation_id=identity)
                            self.assertIsInstance(result, change_review.VerdictSaved)
                        else:
                            code, _, errors = run(*arguments, '--validation', identity)
                            self.assertEqual((code, errors), (0, ''))
                        updated = next(item for item in review_items.read(case.root) if item.key == key)
                        self.assertEqual(updated.state, review_items.ReviewState.DONE if verdict == 'works' else review_items.ReviewState.OPEN)
                        if verdict != 'works':
                            before = listing.read_bytes(), record.read_bytes()
                            stale = change_review.save_verdict(listing, 'C1', 'works', case.fixture.production, validation_id=identity)
                            self.assertIsInstance(stale, change_review.VerdictRefused)
                            assert isinstance(stale, change_review.VerdictRefused)
                            self.assertEqual(stale.reason, 'this row has no open question')
                            code, output, errors = run(*arguments, '--validation', identity)
                            self.assertEqual((code, output, errors.strip()), (1, '', 'this row has no open question'))
                            self.assertEqual((listing.read_bytes(), record.read_bytes()), before)
                    finally:
                        case.doCleanups()

    def test_linked_validation_works_retry_confirms_the_saved_verdict(self) -> None:
        from scripts.review_links import change_page, test_review_page

        case = test_review_page.ReviewPageTests('runTest')
        case.setUp()
        self.addCleanup(case.doCleanups)
        page = case.fixture.page
        listing = page.review_list
        written, = change_review.append_rows(
            listing, pictured_changes([Visible('Fix spacing', 'Open the menu', 'Check the spacing')]),
            date(2026, 11, 1), '', page.production, producers=[case.fixture.unit.id], record=staff.snapshot(),
            bind_items=True)
        row = change_review.row_id(written)
        attempt = case.status.begin(page, row, 'validation', 'Check the spacing.')
        case.status.record(change_page.MessageDelivery(page, row, (), '', attempt))
        verdict = 'works: The spacing is correct.'
        args = ('verdict', '--production', 'page-owner', '--list', str(listing), '--row', row, '--verdict', verdict)
        self.assertEqual(run(*args, '--validation', attempt)[0], 0)
        self.assertFalse(case.status.slots(page, row).validation_requested)
        record = case.status.path(page, row)
        reviewed = next(fields for fields in change_review.review_snapshot(listing).reviewed if fields['#'] == row)
        item = reviewed['Item']
        self.assertTrue(item)
        batch = case.fixture.temporary / 'batch.json'
        _ = batch.write_text(json.dumps([{'op': 'verdict', 'production': 'page-owner', 'list': str(listing),
                                          'row': row, 'verdict': verdict, 'validation': attempt}]))
        for cleared in (False, True):
            with self.subTest(cleared=cleared):
                if cleared:
                    self.assertEqual(run('clear-item', '--list', str(listing), '--row', row, '--item', item)[::2], (0, ''))
                    saved = next(fields for fields in change_review.review_snapshot(listing).reviewed if fields['#'] == row)
                    self.assertEqual(saved, {**reviewed, 'Item': ''})
                before = listing.read_bytes(), record.read_bytes()
                code, output, errors = run(*args, '--validation', attempt)
                self.assertEqual((code, errors), (0, ''))
                self.assertIn('already has this verdict', output)
                self.assertEqual(run(*args, '--validation', 'another-check')[0], 1)
                code, output, errors = run('batch', '--file', str(batch))
                self.assertEqual((code, errors), (0, ''))
                self.assertIn('already has this verdict', output)
                self.assertEqual((listing.read_bytes(), record.read_bytes()), before)

    def test_native_verdict_keeps_validation_when_a_second_question_is_refused(self) -> None:
        from scripts.review_links import change_page, question_record, review_page, test_review_page

        case = test_review_page.ReviewPageTests('runTest')
        case.setUp()
        self.addCleanup(case.doCleanups)
        key = 'page-owner/C1'
        current, _ = review_page.submit(case.root, case.body(key, 'validate', 'Check the current case.'), case.status)
        assert isinstance(current, change_page.MessageDelivery)
        change_page.deliver(current, case.status)
        listing = current.page.review_list
        record = case.status.path(current.page, current.row)
        before = listing.read_bytes(), record.read_bytes(), list(case.fixture.messages)
        with self.assertRaisesRegex(question_record.AnswerRefused, 'already with the showrunner'):
            _ = review_page.submit(case.root, case.body(key, 'question', 'Check a second case.'), case.status)
        self.assertEqual((listing.read_bytes(), record.read_bytes(), case.fixture.messages), before)

        reason = 'this question id does not match the current question'
        result = change_review.save_verdict(listing, 'C1', 'works', case.fixture.production)
        self.assertIsInstance(result, change_review.VerdictRefused)
        assert isinstance(result, change_review.VerdictRefused)
        self.assertEqual(result.reason, reason)
        self.assertEqual(result.lines, [])
        code, output, errors = run('verdict', '--production', 'page-owner', '--list', str(listing),
                                   '--row', 'C1', '--verdict', 'works')
        self.assertEqual((code, output, errors.strip()), (1, '', reason))
        self.assertEqual((listing.read_bytes(), record.read_bytes(), case.fixture.messages), before)

        result = change_review.save_verdict(listing, 'C1', 'works', case.fixture.production,
                                            validation_id=current.attempt)
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertEqual(next(row['Verdict'] for row in change_review.review_rows(listing) if row['#'] == 'C1'),
                         'works')


class ProducerWriterTests(ProducerFixture):
    copies_fixture: ClassVar[bool] = True
    def test_output_capture_adds_an_image_to_add_edit_and_batch_rows(self) -> None:
        output = self.root / "output.txt"
        _ = output.write_text("All checks passed\n", encoding="utf-8")
        binaries = self.root / "bin"
        binaries.mkdir()
        chrome = binaries / "google-chrome"
        _ = chrome.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\n"
            + "if '--dump-dom' in sys.argv:\n"
            + "    print('<title>output-size:70</title>')\n"
            + "    sys.exit(0)\n"
            + "shot = next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--screenshot='))\n"
            + "Path(shot).write_bytes(b'fixture rendered output')\n", encoding="utf-8")
        chrome.chmod(0o755)
        identities: list[str] = []
        with mock.patch.dict(os.environ, {"PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}"}):
            for operation in ("add", "edit", "batch"):
                with self.subTest(operation=operation):
                    if operation == "add":
                        code, _, errors = run("add", "--production", "top", "--change", "Output proof",
                                              "--check", "Read", "--see", "All checks passed", "--output", str(output))
                    elif operation == "edit":
                        code, _, errors = run("edit", "--production", "top", "--row", "C1", "--output", str(output))
                    else:
                        batch = self.root / "output-batch.json"
                        _ = batch.write_text(json.dumps([{"op": "edit", "production": "top", "row": "C1",
                            "list": str(self.listing), "output": str(output)}]), encoding="utf-8")
                        code, _, errors = run("batch", "--file", str(batch))
                    self.assertEqual((code, errors), (0, ""))
                    row = change_review.pending(self.listing)[0]
                    identity = row[change_review.IMAGE]
                    self.assertNotIn(identity, identities)
                    identities.append(identity)
                    self.assertEqual((row["Change"], row[change_review.CHECK]),
                                     ("Output proof", "Read. You see: All checks passed"))
                    self.assertTrue(image_store.change_image(self.root / "links", identity))
                    folder = self.root / "links" / image_store.CHANGE_FOLDER / identity
                    record = image_store.read_record(folder)
                    self.assertEqual((folder / record["file"]).read_bytes(), b"fixture rendered output")
            for identity in identities[:-1]:
                self.assertFalse((self.root / "links" / image_store.CHANGE_FOLDER / identity).exists())
            args = ("add", "--production", "top", "--change", "Retry output",
                    "--check", "Read", "--see", "All checks passed", "--output")
            with mock.patch.object(change_review, "sync_folder", side_effect=OSError("The item edit failed.")):
                code, printed, errors = run(*args, str(output))
            self.assertEqual((code, printed), (0, "C2\n"))
            self.assertIn("The item edit failed.", errors)
            self.assertEqual(run(*args, str(output)), (0, "C2\n", ""))

    def test_conflicting_or_unsupported_image_options_write_nothing(self) -> None:
        _ = self.listing.write_text(LIST, encoding="utf-8")
        for arguments, rejected_option in (
            (("add", "--change", "Conflicting", "--check", "Read", "--see", "Proof", "--image", "X", "--output", "Y"), "image"),
            (("edit", "--row", "C76", "--image", "X", "--output", "Y"), "image"),
            (("show", "--image", "X"), "--image"),
            (("show", "--output", "Y"), "--output"),
            (("verdict", "--row", "C76", "--verdict", "works", "--output", "Y"), "--output"),
            (("verdict", "--row", "C76", "--verdict", "works", "--change", "Ignored"), "--change"),
        ):
            with self.subTest(arguments=arguments):
                before = self.listing.read_bytes(), self.listing.stat().st_mtime_ns
                code, printed, errors = run(*arguments, "--production", "top", "--list", str(self.listing))
                self.assertEqual(code, 1)
                self.assertEqual(printed, "")
                self.assertIn(rejected_option, errors)
                if rejected_option.startswith("--"):
                    self.assertIn(f"{arguments[0]} does not accept {rejected_option}", errors)
                self.assertEqual((self.listing.read_bytes(), self.listing.stat().st_mtime_ns), before)

    def test_image_commands_report_store_errors(self) -> None:
        commands = (("image", "--image", "invalid.txt"),
            ("add", "--repo", str(self.repo), "--production", "top", "--change", "Preview",
             "--check", "Read", "--see", "The image", "--image", "invalid.txt"),
            ("edit", "--production", "top", "--row", "C1", "--image", "invalid.txt"))
        for arguments in commands:
            for error in (ValueError("invalid image"), subprocess.SubprocessError("image capture failed")):
                with self.subTest(arguments=arguments, error=error), mock.patch.object(
                        image_store, "register_change", side_effect=error):
                    code, _, errors = run(*arguments)
                    self.assertEqual(code, 1)
                    self.assertIn(str(error), errors)

    def test_edit_image_adds_the_image_column_without_changing_other_cells(self) -> None:
        _ = self.listing.write_text(LIST, encoding="utf-8")
        before = change_review.pending(self.listing)
        self.assertNotIn(change_review.IMAGE, before[0])
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        code, _, errors = run("edit", "--production", "top", "--list", str(self.listing),
                              "--row", "C76", "--image", str(shot))
        self.assertEqual((code, errors), (0, ""))
        after = change_review.pending(self.listing)
        self.assertEqual([{key: value for key, value in row.items() if key != change_review.IMAGE}
                          for row in after], before)
        self.assertTrue(image_store.change_image(self.root / "links", after[0][change_review.IMAGE]))
        self.assertEqual(after[1][change_review.IMAGE], "")

    def test_edit_image_replaces_the_old_folder_after_the_cell_is_written(self) -> None:
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        code, _, errors = run("add", "--repo", str(self.repo), "--production", "top", "--change", "Preview",
                              "--check", "Read", "--see", "The image", "--image", str(shot))
        self.assertEqual((code, errors), (0, ""))
        before = change_review.pending(self.listing)[0]
        old = before[change_review.IMAGE]
        remove = image_store.remove_change

        def remove_written(root: Path, identity: str) -> None:
            self.assertNotEqual(change_review.pending(self.listing)[0][change_review.IMAGE], identity)
            remove(root, identity)

        with mock.patch.object(image_store, "remove_change", side_effect=remove_written) as removed:
            code, _, errors = run("edit", "--production", "top", "--row", "C1", "--image", str(shot))
        self.assertEqual((code, errors), (0, ""))
        removed.assert_called_once_with(self.root / "links", old)
        after = change_review.pending(self.listing)[0]
        self.assertEqual({**after, change_review.IMAGE: old}, before)
        self.assertFalse((self.root / "links" / image_store.CHANGE_FOLDER / old).exists())
        self.assertTrue(image_store.change_image(self.root / "links", after[change_review.IMAGE]))

    def test_edit_and_verdict_keep_an_image_named_by_another_review_row(self) -> None:
        for action in ("edit", "verdict"):
            for location in ("same", "sibling", "configured", "declared"):
                with self.subTest(action=action, location=location):
                    folder = self.root / f"{action}-{location}"
                    folder.mkdir()
                    configured = folder / "configured"
                    configured.mkdir()
                    first = folder / "change-review - first.md"
                    second = (first if location == "same" else configured / "change-review - second.md"
                              if location == "configured" else folder / "other" / "custom.md"
                              if location == "declared" else folder / "change-review - second.md")
                    document = self.root / "top.md"
                    if location == "declared":
                        _ = document.write_text(f"# Top\n- **Change review:** `{second}`\n")
                    else:
                        _ = document.write_text(f"# Top\n- **Change review:** `{first}`\n")
                    shared = fixture_image()
                    with mock.patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(configured)}):
                        for path, title in ((first, "First"), (second, "Second")):
                            _ = change_review.append_rows(path, [Visible(title, "Read", "Proof", image=shared)],
                                date(2026, 11, 17), "", self.doc, record=staff.snapshot())
                        second_row = "C2" if second == first else "C1"
                        if action == "edit":
                            _ = change_review.edit_row(first, "C1", change_review.KeepRowText(), date(2026, 11, 17),
                                                       self.doc, image=fixture_image())
                        else:
                            _ = change_review.record_verdict(first, "C1", "works", date(2026, 11, 17), self.doc)
                        remaining = next(row for row in change_review.pending(second) if row["#"] == second_row)
                        self.assertEqual(remaining[change_review.IMAGE], shared)
                        self.assertTrue(image_store.change_image(self.root / "links", shared))
                        _ = change_review.record_verdict(second, second_row, "works", date(2026, 11, 17), self.doc)
                        self.assertEqual(image_store.change_image(self.root / "links", shared), "")

    def test_image_cleanup_and_row_writers_share_one_lock(self) -> None:
        for operation in ("add", "edit", "batch"):
            for first_operation in ("cleanup", "writer"):
                with self.subTest(operation=operation, first=first_operation):
                    folder = self.root / f"race-{operation}-{first_operation}"
                    first = folder / "cleanup" / "change-review - first.md"
                    second = folder / "writer" / "change-review - second.md"
                    day = date(2026, 11, 17)
                    shared = fixture_image()
                    other = fixture_image()
                    _ = self.doc.write_text(f"# Top\n- **Change review:** `{first}`\n")
                    with mock.patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(second.parent)}):
                        _ = change_review.append_rows(first, [Visible("First", "Read", "Proof", image=shared)],
                            day, "", self.doc, record=staff.snapshot())
                        _ = change_review.append_rows(second, [Visible("Second", "Read", "Proof", image=other)],
                            day, "", self.doc, record=staff.snapshot())
                        target = "C2" if operation == "add" else "C1"
                        batch_file = folder / "batch.json"
                        _ = batch_file.write_text(json.dumps([{"op": "edit", "production": "top",
                            "list": str(second), "row": target, "image": shared}]))
                        reached = threading.Event()
                        writer_errors: list[Exception] = []
                        cleanup_errors: list[Exception] = []

                        def write_row() -> None:
                            try:
                                if operation == "add":
                                    _ = change_review.append_rows(second,
                                        [Visible("Concurrent", "Read", "Proof", image=shared)],
                                        day, "", self.doc, record=staff.snapshot())
                                elif operation == "edit":
                                    _ = change_review.edit_row(second, target, change_review.KeepRowText(),
                                                              day, self.doc, image=shared)
                                else:
                                    _ = change_review.batch(batch_file)
                            except Exception as error:
                                writer_errors.append(error)
                            finally:
                                if threading.current_thread() is contender:
                                    reached.set()

                        def cleanup() -> None:
                            try:
                                _ = change_review.record_verdict(first, "C1", "works", day, self.doc)
                            except Exception as error:
                                cleanup_errors.append(error)
                            finally:
                                if threading.current_thread() is contender:
                                    reached.set()

                        contender = threading.Thread(target=write_row if first_operation == "cleanup" else cleanup)
                        flock = fcntl.flock
                        remove = image_store.remove_change
                        publish = write_text_atomic

                        def observe_lock(descriptor: int, operation: int) -> None:
                            if threading.current_thread() is contender and operation == fcntl.LOCK_EX:
                                try:
                                    flock(descriptor, operation | fcntl.LOCK_NB)
                                except BlockingIOError:
                                    reached.set()
                                else:
                                    return
                            flock(descriptor, operation)

                        def start_contender() -> None:
                            contender.start()
                            self.assertTrue(reached.wait(TEST_HANG_GUARD_SECS),
                                            "The concurrent operation did not reach its lock or finish.")

                        def remove_after_scan(root: Path, identity: str) -> None:
                            if first_operation == "cleanup" and identity == shared:
                                start_contender()
                            remove(root, identity)

                        def publish_after_check(path: Path, text: str) -> None:
                            if first_operation == "writer" and path == second:
                                start_contender()
                            publish(path, text)

                        with (mock.patch.object(fcntl, "flock", side_effect=observe_lock),
                              mock.patch.object(image_store, "remove_change", side_effect=remove_after_scan),
                              mock.patch.object(change_review, "write_text_atomic", side_effect=publish_after_check)):
                            try:
                                if first_operation == "cleanup":
                                    cleanup()
                                else:
                                    write_row()
                            finally:
                                if contender.ident is not None:
                                    contender.join(TEST_HANG_GUARD_SECS)
                        self.assertFalse(contender.is_alive(), "The concurrent operation did not release its locks.")
                        self.assertEqual(cleanup_errors, [])
                        rows = change_review.pending(second)
                        for row in rows:
                            self.assertTrue(image_store.change_image(self.root / "links", row[change_review.IMAGE]),
                                            f"{row['#']} names a deleted image.")
                        if first_operation == "cleanup":
                            self.assertEqual(len(writer_errors), 1)
                            self.assertIsInstance(writer_errors[0], change_review.ChangeReviewError)
                            self.assertIn(target, str(writer_errors[0]))
                            self.assertIn(f"image {shared} is unavailable", str(writer_errors[0]))
                        else:
                            self.assertEqual(writer_errors, [])
                            self.assertEqual(next(row for row in rows if row["#"] == target)[change_review.IMAGE], shared)

    def test_edit_image_keeps_text_validation_and_accepts_a_complete_text_edit(self) -> None:
        _ = self.listing.write_text(LIST, encoding="utf-8")
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        arguments = ("edit", "--production", "top", "--list", str(self.listing),
                     "--row", "C76", "--image", str(shot), "--change", "New preview")
        code, _, errors = run(*arguments)
        self.assertEqual(code, 1)
        self.assertIn("--check needs one line of words", errors)
        self.assertEqual(self.listing.read_text(encoding="utf-8"), LIST)
        code, _, errors = run(*arguments, "--check", "Open", "--see", "The result")
        self.assertEqual((code, errors), (0, ""))
        row = change_review.pending(self.listing)[0]
        self.assertEqual((row["Change"], row[change_review.CHECK]), ("New preview", "Open. You see: The result"))
        self.assertTrue(image_store.change_image(self.root / "links", row[change_review.IMAGE]))

    def test_a_missing_image_does_not_add_an_empty_image_column(self) -> None:
        with self.assertRaisesRegex(change_review.ChangeReviewError, "image abcdef012345 is unavailable"):
            _ = change_review.append_rows(self.listing, [Visible("Preview", "Read", "Proof", image="abcdef012345")],
                date(2026, 11, 15), "", self.doc, producers=[self.unit.id], record=staff.snapshot())
        self.assertFalse(self.listing.exists())

    def test_both_verdicts_keep_images_only_on_list_linked_rows(self) -> None:
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        day = date(2026, 11, 15)
        root = self.root / "links"
        for linked in (False, True):
            for verdict in ("works", "return"):
                with self.subTest(linked=linked, verdict=verdict):
                    identity = image_store.register_change(shot)
                    written, = change_review.append_rows(
                        self.listing, [Visible(f"Preview for {verdict}", "Read", "The image", image=identity)],
                        day, "", self.doc, producers=[self.unit.id], record=staff.snapshot(), bind_items=linked)
                    row = change_review.row_id(written)
                    pending = next(item for item in change_review.pending(self.listing) if item["#"] == row)
                    self.assertEqual(pending[change_review.IMAGE], identity)
                    self.assertEqual(bool(pending.get(change_review.ITEM)), linked)
                    self.assertTrue(image_store.change_image(root, identity))

                    result = change_review.record_verdict(self.listing, row, verdict, day, self.doc)

                    self.assertIsInstance(result, change_review.VerdictRecorded)
                    reviewed = next(item for item in change_review.review_snapshot(self.listing).reviewed if item["#"] == row)
                    self.assertEqual(reviewed.get(change_review.IMAGE, ""), identity if linked else "")
                    self.assertEqual(bool(image_store.change_image(root, identity)), linked)
                    self.assertEqual((root / image_store.CHANGE_FOLDER / identity).exists(), linked)

    def test_a_delivery_record_entry_is_text_only(self) -> None:
        record_entry = change_review.parse(f"Record work | Read the commits | The change | item L12 | {change_review.RECORD_CELL}")
        assert isinstance(record_entry, Visible)
        self.assertTrue(record_entry.from_record)
        written, = change_review.append_rows(self.listing, [record_entry], date(2026, 12, 9), "", self.doc,
                                             producers=[self.unit.id], record=staff.snapshot())
        self.assertIn("Record work", written)
        with self.assertRaises(change_review.ChangeReviewError):
            _ = change_review.append_rows(self.listing, [Visible("Unit work", "Read", "Proof")], date(2026, 12, 9), "",
                                          self.doc, producers=[self.unit.id], record=staff.snapshot())
        message = f"work\n\n{change_review.TRAILER}: Unit work | Read | Proof | {change_review.RECORD_CELL}\n"
        self.assertIn("only a delivery record", change_review.problem("work", message, ("a.py",)))

    def test_verdict_reports_failed_image_cleanup_after_the_write(self) -> None:
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        day = date(2026, 11, 15)
        _ = change_review.append_rows(self.listing, [Visible("Preview", "Read", "The image", image=identity)],
            day, "", self.doc, producers=[self.unit.id], record=staff.snapshot())
        warnings: list[str] = []
        with mock.patch.object(image_store, "remove_change", side_effect=PermissionError("The image cannot be removed.")):
            result = change_review.record_verdict(self.listing, "C1", "works", day, self.doc, report_warning=warnings.append)
        self.assertIsInstance(result, change_review.VerdictRecorded)
        self.assertEqual(change_review.review_snapshot(self.listing).reviewed[0]["Verdict"], "works")
        warning, = warnings
        self.assertIn("Image cleanup failed", warning)

    def test_open_cells_follow_staff_changes_without_rewriting_review_history(self) -> None:
        _ = change_review.append_rows(self.listing, pictured_changes([Visible("Unit", "Read", "Proof"),
            Visible("Production", "Read", "Proof"), Visible("Reviewed", "Read", "Proof")]),
            date(2026, 11, 4), "", self.doc,
            producers=[self.unit.id, change_review.UnknownProducer(), self.unit.id], record=staff.snapshot())
        _ = change_review.record_verdict(self.listing, "C3", "works", date(2026, 11, 4), self.doc)
        before = self.listing.read_bytes()
        parent = self.unit.parent
        assert isinstance(parent, staff.ReportsTo)
        destination = fixture_member("showrunner", name="destination")
        _ = staff.rename(parent.id, "renamed-production")
        _ = staff.rename(self.unit.id, "renamed")
        _ = staff.move(self.unit.id, staff.ReportsTo(destination.id))
        snapshot = change_review.review_snapshot(self.listing)
        unit, production = snapshot.pending
        self.assertEqual(unit["Production"], self.unit.id)
        self.assertEqual(production["Production"], parent.id)
        self.assertEqual(snapshot.reviewed[0]["Production"], "top")
        router = change_routing.StaffRouting(staff.snapshot(), {})
        self.assertEqual(router.owner(unit, self.listing).tab, "destination")
        self.assertEqual(router.owner(production, self.listing).tab, "renamed-production")
        self.assertIn("Production: destination", change_review.describe(unit))
        self.assertIn("Producer: renamed", change_review.describe(unit))
        self.assertEqual(self.listing.read_bytes(), before)

    def test_migrate_owners_is_not_a_command(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            _ = change_review.main(["migrate-owners"])
        self.assertEqual(error.exception.code, 2)

    def colliding_units(self) -> staff.StaffRow:
        _ = self.branch_unit("new", "unit", "branch-a", "branch-b.md")
        return self.branch_unit("second", "second", "branch-b", "second.md")

    def unrelated_unit(self, name: str = "external-unit", plan: str = "external-plan.md") -> staff.StaffRow:
        doc = self.root / "other.md"
        _ = doc.write_text("# Other\n")
        row = recorded_unit("other", name, self.root / "external", doc, plan=plan)
        _ = subprocess.run(["git", "-C", str(self.root / "external"), "checkout", "-q", "-B", "external-branch"],
                           check=True)
        return row

    def test_an_exact_branch_wins_over_an_earlier_unit_alias(self) -> None:
        _ = self.colliding_units()
        source = change_review.unit_branches([self.doc])["branch-b"]
        self.assertEqual(source.worktree, self.root / "second")
        self.assertEqual(source.name, "second")

    def test_merge_publication_uses_the_exact_branch_producer_before_an_alias(self) -> None:
        second = self.colliding_units()
        _ = self.git("checkout", "-b", "checkpoints")
        for name in ("branch-b", "branch-a"):
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines(f"checkpoint({name}): change\n\nChange-Review: {name} | Read | Proof"))
            self.record_unit_commit(self.git("rev-parse", "HEAD"), name)
        _ = self.git("checkout", "main")
        _ = self.git("merge", "--no-ff", "checkpoints", "-m", "Merge checkpoints into main")
        _ = self.git("push", "origin", "main")
        merged = self.git("rev-parse", "HEAD")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"), unit_lookup.doc_owner(self.doc, staff.snapshot()))
        merge_checkpoint.record_publication_changes(
            production, known_producer=change_review.KnownMergeProducer(merged, self.unit.id))
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], second.id)
        rows = change_review.pending(self.listing)
        self.assertEqual([row["Producer"] for row in rows], [second.id, self.unit.id])
        self.assertEqual([row["Production"] for row in rows], [production.owner.id, production.owner.id])

    def test_publication_writes_an_unrelated_units_producer_and_production(self) -> None:
        other = self.unrelated_unit()
        _ = self.merge("external-branch")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"),
                                unit_lookup.doc_owner(self.doc, staff.snapshot()))
        merge_checkpoint.record_publication_changes(production)
        row = change_review.pending(self.listing)[0]
        self.assertEqual(row["Producer"], other.id)
        assert isinstance(other.parent, staff.ReportsTo)
        self.assertEqual(row["Production"], other.parent.id)

    def test_publication_uses_the_live_unit_before_a_retired_unit_with_the_same_branch(self) -> None:
        retired = self.unrelated_unit(name="retired-unit")
        live_doc = self.root / "live.md"
        _ = live_doc.write_text("# Live\n")
        live = recorded_unit("live", "live-unit", self.root / "live", live_doc)
        _ = subprocess.run(["git", "-C", str(self.root / "live"), "checkout", "-q", "-B", "external-branch"],
                           check=True)
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root)}))
        parked = unit_config.parked_path(retired.id)
        parked.parent.mkdir(parents=True)
        _ = parked.write_text((self.root / "external/.unit.toml").read_text()
            + f'\n[retired]\ndate = "2026-11-05"\nsession = "{retired.current_session}"\nbranch = "external-branch"\n')
        _ = staff.set_worktree(retired.id, staff.RemovedWorktree(remote.local_machine(), self.root / "external"),
                              expected=retired.worktree)
        _ = self.merge("external-branch")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"),
                                unit_lookup.doc_owner(self.doc, staff.snapshot()))
        merge_checkpoint.record_publication_changes(production)
        row = change_review.pending(self.listing)[0]
        self.assertEqual(row["Producer"], live.id)
        assert isinstance(live.parent, staff.ReportsTo)
        self.assertEqual(row["Production"], live.parent.id)

        with self.subTest(checkpoint="legacy owner at a reused worktree"):
            retired = staff.snapshot().by_id(retired.id)
            assert retired is not None
            _ = staff.set_worktree(retired.id, staff.RemovedWorktree(remote.local_machine(), self.root / "live"),
                                  expected=retired.worktree)
            _ = self.git("checkout", "-b", "legacy-owner")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("checkpoint(legacy): change\n\nChange-Review: Legacy owner | Read | Live unit"))
            checkpoint = self.git("rev-parse", "HEAD")
            history = self.root / "history/runs/legacy.jsonl"
            _ = history.write_text(json.dumps({"schema_version": 1, "event_type": "checkpoint",
                "checkpoint_commit": checkpoint, "working_dir": str(self.root / "live")}) + "\n")
            _ = self.git("checkout", "main")
            _ = self.git("merge", "--no-ff", "legacy-owner", "-m", "Merge legacy delivery")
            merged = self.git("rev-parse", "HEAD")
            snapshot = staff.snapshot()
            rows = [row for row in snapshot.rows if row.id != retired.id]
            retired = snapshot.by_id(retired.id)
            assert retired is not None
            for members in ((*rows, retired), (retired, *rows)):
                with self.subTest(retired_last=members[-1].id == retired.id):
                    changes = change_review.publication_changes(change_review.merge_commits(self.repo, merged), self.doc,
                                                                 record=staff.StaffSnapshot(tuple(members)))
                    self.assertEqual(changes[0].producer, live.id)

    def test_unit_producer_resolves_the_exact_staff_name_across_productions(self) -> None:
        other = self.unrelated_unit()
        for name, expected in (("new", self.unit.id), ("external-unit", other.id),
                               ("new-unit", change_review.UNKNOWN_PRODUCER), ("external", change_review.UNKNOWN_PRODUCER)):
            with self.subTest(name=name):
                self.assertEqual(change_review.unit_producer(name), expected)

    def test_unit_producer_returns_unknown_for_duplicate_and_absent_names(self) -> None:
        _ = self.unrelated_unit(name="new")
        for name in ("new", "absent"):
            with self.subTest(name=name):
                self.assertIs(change_review.unit_producer(name), change_review.UNKNOWN_PRODUCER)

    def test_publication_keeps_the_scoped_alias_when_another_production_has_it(self) -> None:
        other = self.unrelated_unit(plan="old-plan.md")
        _ = self.git("checkout", "-b", "checkpoints")
        for name in ("external-branch", "old-plan", "old"):
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines(f"checkpoint({name}): change\n\nChange-Review: {name} | Read | Proof"))
            self.record_unit_commit(self.git("rev-parse", "HEAD"), name)
        _ = self.git("checkout", "main")
        _ = self.git("merge", "--no-ff", "checkpoints", "-m", "Merge checkpoints into main")
        _ = self.git("push", "origin", "main")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"),
                                unit_lookup.doc_owner(self.doc, staff.snapshot()))
        merge_checkpoint.record_publication_changes(production)
        rows = change_review.pending(self.listing)
        self.assertEqual([row["Producer"] for row in rows], [other.id, self.unit.id, self.unit.id])
        assert isinstance(other.parent, staff.ReportsTo)
        assert isinstance(self.unit.parent, staff.ReportsTo)
        self.assertEqual([row["Production"] for row in rows],
                         [other.parent.id, self.unit.parent.id, self.unit.parent.id])

    def test_a_checkpoint_with_an_unmatched_branch_pattern_keeps_the_row_values_aligned(self) -> None:
        _ = self.git("checkout", "-b", "old-branch")
        for name, change in (("old-branch", "First"), ("a (b)", "Unmatched"), ("old-branch", "Last")):
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines(f"checkpoint({name}): change\n\nChange-Review: {change} | Read | Proof"))
            self.record_unit_commit(self.git("rev-parse", "HEAD"), name)
        _ = self.git("checkout", "main")
        _ = self.git("merge", "--no-ff", "old-branch", "-m", "Merge all into main")
        _ = self.git("push", "origin", "main")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"), unit_lookup.doc_owner(self.doc, staff.snapshot()))
        merge_checkpoint.record_publication_changes(production)
        rows = change_review.pending(self.listing)
        self.assertEqual([row["Change"] for row in rows], ["First", "Unmatched", "Last"])
        self.assertEqual([row["Producer"] for row in rows], [self.unit.id, "", self.unit.id])
        assert isinstance(self.unit.parent, staff.ReportsTo)
        self.assertEqual([row["Production"] for row in rows], [self.unit.parent.id] * 3)


    def test_a_verdict_preserves_the_producer_for_a_returning_row(self) -> None:
        _ = change_review.append_rows(self.listing, pictured_changes([change_review.Visible("Return", "Read", "Proof")]),
            date(2026, 11, 2), "", self.doc, producers=[self.unit.id], record=staff.snapshot())
        _ = change_review.record_verdict(self.listing, "C1", "not works", date(2026, 11, 2), self.doc)
        row = change_review.review_snapshot(self.listing).reviewed[0]
        self.assertEqual(row["Producer"], self.unit.id)
        self.assertEqual(change_routing.StaffRouting(staff.snapshot(), {}).owner(row, self.root / "change-review - other.md").tab, "top")

    def test_merge_publication_writes_the_units_staff_id(self) -> None:
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"), unit_lookup.doc_owner(self.doc, staff.snapshot()))
        for branch in ("old-branch", "natedev-shutdown"):
            with self.subTest(branch=branch):
                _ = subprocess.run(["git", "-C", str(self.root / "unit"), "branch", "-M", branch], check=True)
                _ = self.merge(branch, change=branch)
                merge_checkpoint.record_publication_changes(production)
                row = change_review.pending(self.listing)[-1]
                self.assertEqual(row["Producer"], self.unit.id)
                self.assertNotIn(self.unit.name, row["Producer"])
                self.assertEqual(row["Production"], production.owner.id)
                item = list_records.load(KEEPER_ID, row[change_review.ITEM])
                self.assertEqual(item.requested_by, self.unit.id)
                self.assertEqual(next(the_list.log_field_changes(item))["requested_by"], self.unit.id)

    def test_append_rows_uses_the_production_showrunner_for_a_removed_producer(self) -> None:
        record = staff.snapshot()
        showrunner = unit_lookup.doc_owner(self.doc, record)
        remaining = replace(record, rows=tuple(row for row in record.rows if row.id != self.unit.id))
        machine = remote.local_machine()
        removed = replace(self.unit, worktree=staff.RemovedWorktree(machine, self.root / "unit"))
        receipt = staff.RetiredUnitCopyCleanup("a" * 32, machine, (self.unit.id,),
                                               (self.unit.current_session,), showrunner.id)
        claim = staff.RetirementCheckoutClaim("b" * 32, machine, self.root / "unit", self.root / "unit")
        for evidence, snapshot in (
            ("staff row", replace(remaining, rows=(*remaining.rows, removed))),
            ("copy receipt", replace(remaining, retirement_cleanup={self.unit.id: receipt})),
            ("checkout receipt", replace(remaining, retirement_cleanup={self.unit.id: claim})),
        ):
            with self.subTest(evidence=evidence):
                self.listing.unlink(missing_ok=True)
                source = change_review.UnitSource(self.doc, change_review.MissingUnitWorktree(), self.unit.name, self.unit.id)
                change = change_review.PublicationChange(Visible("Publication", "Read", "Proof"), source,
                                                         self.unit.id, "a" * 40, self.unit.name)
                changes = pictured_changes([change, Visible("Manual", "Read", "Proof")])
                _ = change_review.append_rows(self.listing, changes, date(2026, 11, 2), "", self.doc,
                                              producers=[self.unit.id, self.unit.id], record=snapshot)
                rows = change_review.pending(self.listing)
                self.assertEqual([(row["Producer"], row["Production"]) for row in rows],
                                 [(showrunner.id, showrunner.id)] * 2)

    def test_append_rows_keeps_an_unknown_producer_unrouted(self) -> None:
        record = staff.snapshot()
        unknown = staff.StaffId(fixture_runtime_id("unknown-producer"))
        change = change_review.PublicationChange(Visible("Publication", "Read", "Proof"),
                                                 change_review.UnresolvedSource(), unknown, "a" * 40, "")
        changes = pictured_changes([change, Visible("Manual", "Read", "Proof")])
        _ = change_review.append_rows(self.listing, changes, date(2026, 11, 2), "", self.doc,
                                      producers=[unknown, unknown], record=record)
        routing = change_routing.StaffRouting(record, {})
        rows = change_review.pending(self.listing)
        self.assertEqual([row["Producer"] for row in rows], [unknown, unknown])
        for row in rows:
            self.assertIsInstance(routing.owner(row, self.listing), change_routing.UnroutedChange)

    def test_unit_merge_with_an_unmatched_slug_writes_the_units_staff_id(self) -> None:
        merged = self.merge("unmatched-checkpoint-slug")
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"),
                                unit_lookup.doc_owner(self.doc, staff.snapshot()))
        unit = merge_checkpoint.unit_from_row(
            self.unit, session_staff.RowResolver(staff.snapshot()))
        assert isinstance(unit, merge_checkpoint.Unit)
        request = merge_checkpoint.MergeRequest(
            production, unit, "1", merged, merge_checkpoint.ShrinkCommit(), merge_checkpoint.ValidateAndPush(),
            production_doc.NoPromotion(), (), frozenset(), frozenset(), (unit,), self.root,
            (), merge_checkpoint.NoReviewTrial(), "", False, "", "", 0, 0, "",
        )
        output = io.StringIO()
        with redirect_stdout(output):
            merge_checkpoint.record_publication_changes(
                request.production, record=request.staff_record,
                known_producer=change_review.KnownMergeProducer(merged, request.unit.staff_id))
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], self.unit.id)
        self.assertEqual(change_review.pending(self.listing)[0]["Production"], production.owner.id)
        notes = [line for line in output.getvalue().splitlines() if line.startswith("change review: no staff row")]
        self.assertEqual(notes, [])

        with self.subTest(subject="queue(7): queued change"):
            _ = self.git("checkout", "-b", "queue-unit")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("queue(7): queued change\n\nChange-Review: Queued change | Read | Queue result"))
            _ = self.git("checkout", "main")
            _ = self.git("merge", "--no-ff", "queue-unit", "-m", "Merge queue-unit into main")
            _ = self.git("push", "origin", "main")
            queued_merge = self.git("rev-parse", "HEAD")
            merge_checkpoint.record_publication_changes(
                production, known_producer=change_review.KnownMergeProducer(queued_merge, self.unit.id))
            row = change_review.pending(self.listing)[-1]
            self.assertEqual(row["Change"], "Queued change")
            self.assertEqual(row["Producer"], self.unit.id)
            self.assertEqual(row["Production"], production.owner.id)

        with self.subTest(subject="checkpoint(old-branch): final change"):
            _ = self.git("checkout", "-b", "draft-unit")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("fix(unit): draft change\n\nChange-Review: Draft change | Draft check | Draft result"))
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("checkpoint(old-branch): final change\n\nChange-Review: Final change | Read | Final result"))
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("queue(7): later change\n\nChange-Review: Queued later | Read | Later result"))
            _ = self.git("checkout", "main")
            _ = self.git("merge", "--no-ff", "draft-unit", "-m", "Merge draft-unit into main")
            _ = self.git("push", "origin", "main")
            final_merge = self.git("rev-parse", "HEAD")
            merge_checkpoint.record_publication_changes(
                production, known_producer=change_review.KnownMergeProducer(final_merge, self.unit.id))
            rows = change_review.pending(self.listing)
            self.assertEqual([row["Change"] for row in rows],
                             ["A visible change", "Queued change", "Final change", "Queued later"])

        for location in ("unfilled", "other-machine", "absent", "remote-parent"):
            with self.subTest(location=location):
                _ = self.git("checkout", "-b", f"producer-{location}")
                _ = self.git("commit", "--allow-empty", "-m",
                             pictured_review_lines(f"queue(8): delivery\n\nChange-Review: {location} | Read | Fixed producer"))
                _ = self.git("checkout", "main")
                _ = self.git("merge", "--no-ff", f"producer-{location}", "-m", "Merge delivery")
                _ = self.git("push", "origin", "main")
                merged = self.git("rev-parse", "HEAD")
                member = replace(self.unit, worktree=(staff.WorktreeUnfilled() if location == "unfilled"
                                 else staff.PresentWorktree(remote.other_machine(), self.root / "unit")))
                if location == "remote-parent":
                    parent = fixture_member("showrunner", name="remote-parent",
                        doc=staff.LiveDoc(remote.other_machine(), self.root / "remote-production.md"))
                    member = replace(member, parent=staff.ReportsTo(parent.id))
                rows = tuple(member if row.id == self.unit.id else row for row in staff.snapshot().rows
                             if row.id != self.unit.id or location != "absent")
                merge_checkpoint.record_publication_changes(production, record=staff.StaffSnapshot(rows),
                    known_producer=change_review.KnownMergeProducer(merged, self.unit.id))
                row = change_review.pending(self.listing)[-1]
                self.assertEqual(row["Change"], location)
                self.assertEqual(row["Producer"], self.unit.id)
                if location == "remote-parent":
                    self.assertEqual(row["Production"], production.owner.id)

    def test_an_unregistered_unit_writes_an_empty_producer_and_one_named_note(self) -> None:
        production = Production(self.doc, "top", "main", self.repo, self.root / "log", ZoneInfo("UTC"), unit_lookup.doc_owner(self.doc, staff.snapshot()))
        output = io.StringIO()
        with (mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(
                  tuple(staff.snapshot().find(kind="showrunner")))), redirect_stdout(output)):
            _ = self.merge()
            merge_checkpoint.record_publication_changes(production)
        notes = [line for line in output.getvalue().splitlines() if line.startswith("change review: no staff row")]
        self.assertEqual(len(notes), 1)
        self.assertIn("old-branch", notes[0])
        self.assertEqual(change_review.pending(self.listing)[0]["Producer"], "")

    def test_add_in_a_unit_worktree_saves_its_id_and_a_showrunner_saves_no_id(self) -> None:
        for directory, expected in ((self.root / "unit", self.unit.id),
                                    (self.root / "unit" / "src", self.unit.id), (self.repo, ""), (self.root, "")):
            with self.subTest(directory=directory), redirect_stdout(io.StringIO()):
                result = change_review.main(["add", "--repo", str(directory), "--production", "top",
                    "--list", str(self.listing), "--change", "Check the producer", "--check", "Read", "--see", "Proof", "--image", fixture_image()])
                self.assertEqual(result, 0)
                self.assertEqual(change_review.pending(self.listing)[-1]["Producer"], expected)


class ReviewKindTest(unittest.TestCase):
    def test_set_kind_is_recorded_once_and_survives_the_verdict_with_its_proof(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "change-review - sample.md"
            _ = change_review.append_rows(path, pictured_changes([GRID]), date(2026, 11, 1), "abc12345", PRODUCTION, record=staff.snapshot())
            self.assertEqual(run("set-kind", "--production", DOC, "--list", str(path), "--row", "C1",
                                 "--kind", "Read only")[0], 0)
            row = change_review.review_rows(path)[0]
            self.assertEqual(row["Kind"], "Read only")
            before = path.read_bytes()
            self.assertEqual(run("set-kind", "--production", DOC, "--list", str(path), "--row", "C1",
                                 "--kind", "hidden")[0], 1)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(run("verdict", "--production", DOC, "--list", str(path), "--row", "C1",
                                 "--verdict", "works")[0], 0)
            saved = change_review.review_rows(path)[0]
            self.assertEqual((saved["Kind"], saved[change_review.CHECK], saved["Verdict"]),
                             ("Read only", GRID.how(), "works"))


class ParseTest(unittest.TestCase):
    def test_merged_history_accepts_an_optional_last_image_field(self) -> None:
        identity = "012345abcdef"
        self.assertEqual(change_review.parse("Change | Try | See"), Visible("Change", "Try", "See"))
        self.assertEqual(change_review.parse(f"Change | Try | See | image {identity}"),
                         Visible("Change", "Try", "See", image=identity))
        self.assertEqual(change_review.parse(f"Change | Try | See | after restart | image {identity}"),
                         Visible("Change", "Try", "See", change_review.AfterStep("restart"), identity))
        for suffix in ("image bad", "image ../outside", f"image {identity} | after restart", "image "):
            with self.subTest(suffix=suffix):
                self.assertIsInstance(change_review.parse("Change | Try | See | " + suffix), Malformed)

    def test_a_visible_line_a_none_line_and_a_malformed_line(self) -> None:
        self.assertEqual(change_review.entries(f"checkpoint(x): y\n\n{SEE}\nChange-Review: none — scripts only\n"
                                               + "Change-Review: something\n"),
                         [GRID, Invisible("scripts only"),
                          Malformed("something")])

    def test_the_subject_does_not_exempt_a_commit(self) -> None:
        self.assertTrue(change_review.needs_trailer("checkpoint(x): y", ("src/a.rs",)))
        self.assertFalse(change_review.needs_trailer("checkpoint(x): y", ("docs/a.md", "b.md")))
        for subject in ("ci(x): fix", "as-built(x): docs", "merge(x): origin", "production(x): row", "fix the vault",
                        "queue(7): queued change"):
            self.assertTrue(change_review.needs_trailer(subject, ("src/a.rs",)), subject)
            self.assertFalse(change_review.needs_trailer(subject, ("docs/a.md", "b.md")), subject)

    def test_only_test_paths_can_omit_a_line(self) -> None:
        files = ("scripts/production/test_gate.py", "scripts/production/gate_test_support.py",
                 "scripts/production/fixtures/data.json", "scripts/hana_shot/testdata/saved.plist",
                 "sample.py.fixture")
        self.assertEqual(change_review.problem("Add tests", "Add tests", files), "")
        self.assertIn("no Change-Review line",
                      change_review.problem("Add tests", "Add tests", (*files, "scripts/production/gate.py")))
        self.assertIn("needs three parts",
                      change_review.problem("Add tests", "Change-Review: incomplete", files))

    def test_a_rust_file_in_a_tests_folder_can_omit_a_line(self) -> None:
        test_file = "crates/hana/tests/render_warmup/capture_draw.rs"
        self.assertEqual(change_review.problem("Fix a comment", "Fix a comment", (test_file,)), "")
        for other in ("crates/hana/src/render/capture_draw.rs", "crates/hana/tests/Cargo.toml"):
            with self.subTest(other=other):
                for files in ((other,), (test_file, other)):
                    self.assertIn("no Change-Review line", change_review.problem("Fix a comment", "Fix a comment", files))

    def test_a_missing_or_malformed_line_is_named(self) -> None:
        self.assertIn("no Change-Review line", change_review.problem("checkpoint(x): y", "checkpoint(x): y\n", ("a.py",)))
        self.assertIn(change_review.FORM, change_review.problem("checkpoint(x): y", "checkpoint(x): y\n", ("a.py",)))
        self.assertIn(change_review.FORM, change_review.problem("checkpoint(x): y", "Change-Review: grid\n", ("a.py",)))
        self.assertEqual(change_review.problem("checkpoint(x): y", SEE_WITH_IMAGE, ("a.py",)), "")
        with self.subTest(line="two item cells"):
            reason = change_review.problem("checkpoint(x): y", SEE + " | item L38 | item L94 | image 012345abcdef", ("a.py",))
            for part in (GRID.change, "L38", "L94", "git commit --amend"):
                self.assertIn(part, reason)
        for subject, files in (("Show waiting and starting session states", ("a.py",)),
                               ("docs: describe session states", ("a.md",)),
                               ("checkpoint(x): docs", ("a.md",))):
            with self.subTest(subject=subject, files=files):
                self.assertIn("needs three parts", change_review.problem(subject, "Change-Review: a worker reads waiting", files))
                missing = change_review.problem(subject, subject, files)
                if files == ("a.py",):
                    self.assertIn("no Change-Review line", missing)
                else:
                    self.assertEqual(missing, "")
                self.assertEqual(change_review.problem(subject, SEE_WITH_IMAGE, files), "")

    def test_each_visible_line_requires_an_image_and_names_the_fix(self) -> None:
        for suffix in ("", " | after restart"):
            line = SEE + suffix
            expected = (f"Change-Review line {line!r} has no image: register one with change_review.py image --image <png> "
                        + "(or --output <text file> for terminal output), then end the line with | image <id>")
            for subject, files in (("checkpoint(x): y", ("a.py",)), ("fix: y", ("a.py",)), ("checkpoint(x): docs", ("a.md",))):
                with self.subTest(suffix=suffix, subject=subject):
                    self.assertEqual(change_review.problem(subject, line, files), expected)
                    self.assertEqual(change_review.problem(subject, SEE_WITH_IMAGE + "\n" + line, files), expected)
                    self.assertEqual(change_review.problem(subject, line + " | image 012345abcdef", files), "")
                    self.assertEqual(change_review.problem(subject, "Change-Review: none — scripts only", files), "")

    def test_missing_names_the_commit_with_an_image_free_visible_line(self) -> None:
        commit = change_review.Commit("abcdef0123456789", "checkpoint(x): y", "checkpoint(x): y\n\n" + SEE, ("a.py",),
                                      change_review.IMAGES_CHECKED_FROM)
        reason = change_review.problem(commit.subject, commit.message, commit.files)
        self.assertEqual(change_review.missing([commit]), [f"abcdef01 checkpoint(x): y: {reason}"])
        self.assertIn("has no image", reason)
        self.assertEqual(change_review.visible([commit]), [GRID])

    def test_only_the_missing_image_refusal_uses_the_commit_time_cutoff(self) -> None:
        for timestamp in (1794805199, 1794805200):
            with self.subTest(timestamp=timestamp):
                commit = change_review.Commit("abcdef0123456789", "checkpoint(x): y", SEE, ("a.py",), timestamp)
                if timestamp < change_review.IMAGES_CHECKED_FROM:
                    self.assertEqual(change_review.missing([commit]), [])
                else:
                    self.assertIn("has no image", change_review.missing([commit])[0])
                for message in ("Change-Review: incomplete", "Change-Review: A | B | C | image invalid"):
                    self.assertIn("needs three parts", change_review.problem(
                        commit.subject, message, commit.files, timestamp=timestamp))
                self.assertIn("no Change-Review line", change_review.problem(
                    commit.subject, "", commit.files, timestamp=timestamp))

    def test_a_line_without_exactly_three_full_parts_is_refused(self) -> None:
        for value in ("The grid fades | Look across the floor", "A | B | ", " | B | C", "A | B | C | D"):
            self.assertEqual(change_review.parse(value), Malformed(value.strip()), value)
            problem = change_review.problem("checkpoint(x): y", f"Change-Review: {value}\n", ("a.py",))
            self.assertIn("needs three parts", problem, value)
            self.assertIn(change_review.FORM, problem, value)

    def test_checkpoint_validation_accepts_a_named_live_step(self) -> None:
        line = "Change-Review: New service | Open | New result | after restart | image 012345abcdef"
        self.assertEqual(change_review.problem("checkpoint(x): service", line, ("service.py",)), "")
        item, = change_review.entries(line)
        self.assertIsInstance(item, Visible)
        assert isinstance(item, Visible)
        self.assertEqual(item.readiness, change_review.AfterStep("restart"))

    def test_the_check_cell_is_how_to_try_it_then_what_you_see(self) -> None:
        self.assertEqual(GRID.how(), "Run `hana` in a natedev terminal. You see: The grid lines fade out farther away")
        self.assertEqual(Visible("A", "Type `x`:", "B").how(), "Type `x`: You see: B")

    def test_a_row_with_no_merge_date_uses_its_verdict_date(self) -> None:
        verdict_day = datetime(2026, 11, 20)
        for merged, day, since in (("", "2026-11-20", verdict_day),
                                   ("4ed9960e42 on main", "2026-11-20", verdict_day),
                                   ("4ed9960e42 on main", "", None),
                                   ("", "", None),
                                   ("2026-11-18 4ed9960e42", "2026-11-20", datetime(2026, 11, 18))):
            with self.subTest(merged=merged, day=day):
                entry, = change_review.row_entries([{"#": "C1", "Merged": merged, "Date": day}])
                self.assertEqual(entry.since, since)


class ListTest(unittest.TestCase):
    path: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "change-review.md"
        _ = self.path.write_text(LIST, encoding="utf-8")

    def test_rows_take_the_next_number_in_the_whole_file_and_end_the_table(self) -> None:
        rows = change_review.append_rows(self.path, pictured_changes([Visible("A | B", "Look", "It"), Visible("C", "D.", "E")]),
                                         date(2026, 10, 14), "61b65bbf", PRODUCTION, record=staff.snapshot())
        images = [row[change_review.IMAGE] for row in change_review.pending(self.path)[-2:]]
        self.assertEqual(rows, [f"| C81 | A \\| B | 2026-10-14 · 61b65bbf | not yet | Look. You see: It | {DEMO_ID} |  | {images[0]} |",
                                f"| C82 | C | 2026-10-14 · 61b65bbf | not yet | D. You see: E | {DEMO_ID} |  | {images[1]} |"])
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[lines.index("| C77 | Fonts redraw | 2026-10-14 | not yet | Change a font | | | |") + 1], rows[0])

    def test_a_list_without_the_section_is_refused_and_left_alone(self) -> None:
        _ = self.path.write_text("# list\n", encoding="utf-8")
        self.assertRaises(change_review.ChangeReviewError, change_review.append_rows, self.path,
                          pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 14), "abc", PRODUCTION, record=staff.snapshot())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "# list\n")

    def test_a_row_with_only_a_separator_raises_a_named_review_error(self) -> None:
        _ = self.path.write_text(LIST.replace("| C76 | Panels keep shields | 2026-10-14 | not yet | Launch Hana |", "|"))
        with self.assertRaises(change_review.ChangeReviewError) as raised:
            _ = change_review.review_snapshot(self.path)
        self.assertEqual(str(raised.exception), f"{self.path}: | has the wrong number of cells")

    def test_one_routed_pass_lists_delivery_records_once_for_three_lists(self) -> None:
        root = self.path.parent
        doc = root / "top.md"
        _ = doc.write_text("# Top")
        listings = [root / f"change-review - {name}.md" for name in ("top", "child", "other")]
        for listing in listings:
            _ = listing.write_text("## To review\n\n| # | Change |\n| --- | --- |\n| C1 | First |\n| C2 | Second |\n")
        links = root / "links"
        record = staff.StaffSnapshot((fixture_member("showrunner", name="top",
            doc=staff.LiveDoc(remote.local_machine(), doc)),))
        scans = mock.Mock(wraps=links.glob)
        folder = mock.Mock(glob=scans)
        with (mock.patch.object(change_review, "lists_directory", return_value=root),
              mock.patch.object(change_routing, "review_root", return_value=folder)):
            routed = change_review.routed_review_entries(listings[0], doc, record=record)
        self.assertEqual(sorted((source.path.name, owner.tab, row["#"]) for source, owner, row in routed),
                         sorted((listing.name, name, row) for listing, name in zip(listings, ("top", "child", "other"))
                                for row in ("C1", "C2")))
        scans.assert_called_once_with(".review-link-delivery-*")

    def test_a_production_doc_names_its_list_or_none(self) -> None:
        doc = self.path.with_name("production.md")
        _ = doc.write_text("# p\n\n- **Change review:** `~/rust/hanadocs/change-review.md`\n", encoding="utf-8")
        self.assertEqual(change_review.list_path(doc), Path.home() / "rust/hanadocs/change-review.md")
        _ = doc.write_text("# p\n", encoding="utf-8")
        self.assertIsNone(change_review.list_path(doc))

    def test_the_list_is_named_for_the_running_top_level_showrunner(self) -> None:
        doc = self.path.with_name("demo-production.md")
        mine = change_review.list_file("natedev")
        _ = doc.write_text(f"- **Change review:** `{mine}` — changes for the user to check\n", encoding="utf-8")
        with mock.patch.object(change_review, "showrunner_of", return_value="natedev"):
            self.assertEqual(change_review.list_path(doc), mine)
        self.assertEqual(mine.name, "change-review - natedev.md")
        stale = Path.home() / "rust/hanadocs/change-review/build-followups.md"
        _ = doc.write_text(f"- **Change review:** `{stale}`\n", encoding="utf-8")
        error = io.StringIO()
        with mock.patch.object(change_review, "showrunner_of", return_value="natedev"), redirect_stderr(error):
            self.assertEqual(change_review.list_path(doc), mine)
        self.assertIn(f"names {stale}", error.getvalue())
        down = change_review.ChangeReviewError("the showrunner of demo is not running")
        with mock.patch.object(change_review, "showrunner_of", side_effect=down):
            self.assertEqual(change_review.list_path(doc), stale)



from scripts.production.staff_test_support import isolated_staff_file


class StaffProductionNameTests(unittest.TestCase):
    def test_child_document_uses_the_staff_parent_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with isolated_staff_file(root / "staff.json", {}):
                parent = fixture_member("showrunner", name="hana")
                doc = root / "tool-based-ui-production.md"
                _ = fixture_member("showrunner", name="child", parent=parent.id,
                                   doc=staff.LiveDoc(remote.local_machine(), doc))
                self.assertEqual(change_review.showrunner_of(doc), "hana")
                self.assertEqual(change_review.production_doc("child"), doc)


    def test_inherited_list_uses_one_staff_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with isolated_staff_file(root / "staff.json", {}):
                listing = root / "change-review - hana.md"
                parent_doc = root / "parent-settings.md"
                _ = parent_doc.write_text(f"- **Change review:** {listing}\n")
                parent = fixture_member("showrunner", name="hana",
                    doc=staff.LiveDoc(remote.local_machine(), parent_doc))
                child_doc = root / "child-settings.md"
                _ = child_doc.write_text("# Child\n")
                _ = fixture_member("showrunner", name="child", parent=parent.id,
                    doc=staff.LiveDoc(remote.local_machine(), child_doc))
                record = staff.snapshot()
                with (mock.patch.object(change_review, "lists_directory", return_value=root),
                      mock.patch.object(staff, "snapshot", side_effect=[record]) as reads):
                    self.assertEqual(change_review.scope_list(child_doc), listing)
                reads.assert_called_once_with()
                child_doc.unlink()
                with (mock.patch.object(change_review, "lists_directory", return_value=root),
                      mock.patch.object(staff, "snapshot", side_effect=AssertionError("use the supplied snapshot"))):
                    self.assertEqual(change_review.scope_list(child_doc, record=record),
                                     root / "change-review - child.md")


class AttachedListTest(unittest.TestCase):
    root: Path = Path()
    doc: Path = Path()
    current: Path = Path()
    earlier: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.doc = self.root / "child-production.md"
        _ = self.doc.write_text("# Child\n")
        self.current = self.root / "change-review - parent.md"
        self.earlier = self.root / "change-review - child.md"
        _ = self.current.write_text("## To review\n\n| # | Change | Production | How to check | Merged |\n" +
            "| --- | --- | --- | --- | --- |\n" +
            "| C9 | Current child | child | Check current | 2026-10-20 |\n" +
            "| C10 | Parent-only legacy row | | Check parent | 2026-10-01 |\n")
        _ = self.earlier.write_text("## To review\n\n| # | Change | How to check | Merged | Urgency |\n" +
            "| --- | --- | --- | --- | --- |\n" +
            "| C9 | Earlier child | Check earlier | 2026-10-02 | |\n" +
            "| C11 | Dependent child | Check dependent | 2026-10-03 | blocks, after C9 |\n")
        _ = self.enterContext(mock.patch.object(change_review, "lists_directory", return_value=self.root))
        _ = self.enterContext(mock.patch.object(showrunner_tree, "root_of", return_value="parent"))

        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        producer_rows(self.root, {"parent": self.root / "parent-production.md", "child": self.doc},
                        {self.current: "parent", self.earlier: "child"})

    def test_descendant_lists_use_the_supplied_staff_names_after_a_rename(self) -> None:
        child = unit_lookup.doc_owner(self.doc, staff.snapshot())
        doc = self.root / "descendant-settings.md"
        _ = doc.write_text("# Descendant\n")
        _ = fixture_member("showrunner", name="grandchild", parent=child.id,
                           doc=staff.LiveDoc(remote.local_machine(), doc))
        earlier = self.root / "change-review - grandchild.md"
        _ = earlier.write_text("# Earlier changes\n")
        record = staff.snapshot()
        _ = staff.rename(child.id, "renamed-child")
        with mock.patch.object(staff, "snapshot", side_effect=AssertionError("use the supplied snapshot")):
            lists = change_review.scope_lists(self.current, self.doc, below=True, record=record)
            scope = change_review.review_scope(self.doc, True, record)
        self.assertEqual([item.path for item in lists], [self.current, self.earlier, earlier])
        self.assertEqual(scope, {"child", "grandchild"})

    def test_columnless_earlier_rows_belong_to_the_attached_production_without_list_edits(self) -> None:
        before = {path: path.read_bytes() for path in (self.current, self.earlier)}
        rows = change_review.scope_rows(self.current, self.doc)
        self.assertEqual([(row["#"], row["Change"]) for row in rows],
                         [("C9", "Current child"), ("C9", "Earlier child"), ("C11", "Dependent child")])
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_merged_prerequisite_names_its_own_list_despite_a_repeated_row_number(self) -> None:
        entries = change_review.scope_entries(self.current, self.doc)
        self.assertEqual({entry.key: entry.after for entry in entries},
                         {"C9": "", "child/C9": "", "child/C11": "child/C9"})
        ordered = [entry.key for entry in urgency.queue_order(entries, "attached-list-prerequisites")]
        self.assertLess(ordered.index("child/C9"), ordered.index("child/C11"))

    def test_broken_current_list_keeps_earlier_rows_and_reports_one_problem(self) -> None:
        _ = self.current.write_text("# Missing table\n")
        errors = io.StringIO()
        with redirect_stderr(errors):
            rows = change_review.scope_rows(self.current, self.doc)
        self.assertEqual([row["Change"] for row in rows], ["Earlier child", "Dependent child"])
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(str(self.current), errors.getvalue())

    def test_a_collector_retains_unreadable_lists_while_default_readers_skip_them(self) -> None:
        open_path = Path.open

        def read(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                 errors: str | None = None, newline: str | None = None) -> TextIO:
            if path == self.current:
                raise PermissionError(f"{path}: unreadable")
            return cast(TextIO, open_path(path, mode, buffering, encoding, errors, newline))

        record = staff.snapshot()
        errors = io.StringIO()
        sources: list[Path] = []
        with mock.patch.object(Path, "open", read), redirect_stderr(errors):
            routed = change_review.routed_review_entries(self.current, self.doc, record=record)
            with self.assertRaises(ValueError) as raised:
                _ = change_review.routed_review_entries(self.current, self.doc, record=record, sources=sources)
        self.assertIn(self.earlier, {source.path for source, _, _ in routed})
        self.assertNotIn(self.current, {source.path for source, _, _ in routed})
        self.assertIn(self.doc, sources)
        self.assertIn(self.current, sources)
        self.assertIn(str(self.current), str(raised.exception))
        self.assertIn(str(self.current), errors.getvalue())

    def test_absent_earlier_list_preserves_current_row_keys_and_filter(self) -> None:
        self.earlier.unlink()
        entries = change_review.scope_entries(self.current, self.doc)
        self.assertEqual([(entry.key, entry.item["Change"]) for entry in entries], [("C9", "Current child")])

    def test_show_for_the_calling_production_includes_earlier_rows_and_scoped_count(self) -> None:
        before = {path: path.read_bytes() for path in (self.current, self.earlier)}
        with mock.patch.object(change_review, "production_doc", return_value=self.doc), \
                mock.patch.object(change_review, "production_list", return_value=self.current):
            code, output, error = run("show")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.splitlines()[0], "Earlier child")
        self.assertIn("  --row child/C9", output.splitlines())
        self.assertEqual(output.splitlines()[-1], "2 more to review")
        self.assertNotIn("Parent-only", output)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_current_list_prerequisites_keep_their_local_row_ids_after_attachment(self) -> None:
        _ = self.current.write_text("## To review\n\n| # | Change | Production | How to check | Merged | Urgency |\n" +
            "| --- | --- | --- | --- | --- | --- |\n" +
            "| C9 | Current child | child | Check current | 2026-10-20 | after C12 |\n" +
            "| C12 | Current prerequisite | child | Check prerequisite | 2026-10-21 | |\n")
        producer_rows(self.root, {"parent": self.root / "parent-production.md", "child": self.doc},
                        {self.current: "parent"})
        entries = change_review.scope_entries(self.current, self.doc)
        self.assertEqual({entry.key: entry.after for entry in entries},
                         {"C9": "C12", "C12": "", "child/C9": "", "child/C11": "child/C9"})
        ordered = [entry.key for entry in urgency.queue_order(entries, "attached-current-prerequisites")]
        self.assertLess(ordered.index("C12"), ordered.index("C9"))


class StampTest(unittest.TestCase):
    """Every write sets date_modified and adds its production once, keeping every other key."""

    path: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "change-review - natedev.md"
        _ = self.path.write_text("\n".join([
            "---", 'date_created: "[[2026-10-14]]"', 'date_modified: "[[2026-10-14]]"', "productions:",
            f'  - "{PRODUCTION}"', "showrunner: natedev", "tags:", "  - review", "---", "",
            "# natedev showrunner: changes to review", "", change_review.BODY]), encoding="utf-8")

    def frontmatter(self) -> list[str]:
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return lines[:lines.index("---", 1) + 1]

    def test_every_row_writer_preserves_pipes_through_sorting_and_the_saved_verdict(self) -> None:
        item = Visible("Use A | B", "Print A | B", "A | B appears")
        _ = change_review.append_rows(self.path, pictured_changes([item]), date(2026, 11, 2), "abc12345", PRODUCTION, record=staff.snapshot())
        _ = change_review.set_row_kind(self.path, "C1", "See in action", PRODUCTION)
        edited = Visible("Use C | D", r"grep 'C\|D'", "C | D appears")
        _ = change_review.edit_row(self.path, "C1", edited, date(2026, 11, 2), PRODUCTION, image=fixture_row_image(self.path, "C1"))
        _ = change_review.mark_row(self.path, "C1", datetime(2026, 11, 2, 12), PRODUCTION)
        _ = change_review.append_rows(self.path, pictured_changes([item]), date(2026, 11, 2), "def12345", PRODUCTION, record=staff.snapshot())
        before = change_review.review_snapshot(self.path)
        self.assertEqual(before.pending[0]["Change"], edited.change)
        self.assertEqual(before.pending[0][change_review.CHECK], edited.how())
        _ = change_review.record_verdict(self.path, "C1", "works: C | D", date(2026, 11, 2), PRODUCTION)
        after = change_review.review_snapshot(self.path)
        self.assertEqual(after.reviewed[0]["Verdict"], "works: C | D")
        self.assertEqual(after.reviewed[0][change_review.CHECK], edited.how())
        self.assertEqual(after.pending[0]["Change"], item.change)

    def test_a_malformed_cell_count_is_refused_before_a_snapshot_can_misroute_a_row(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 11, 2), "", PRODUCTION, record=staff.snapshot())
        text = self.path.read_text().replace("| A |", "| A | extra |")
        _ = self.path.write_text(text)
        with self.assertRaisesRegex(change_review.ChangeReviewError, "C1 has the wrong number of cells"):
            _ = change_review.review_snapshot(self.path)

    def test_page_and_save_readers_refuse_the_same_malformed_review_rows(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 11, 2), "", PRODUCTION, record=staff.snapshot())
        for reviewed in (False, True):
            with self.subTest(reviewed=reviewed):
                if reviewed:
                    _ = change_review.record_verdict(self.path, "C1", "works", date(2026, 11, 2), PRODUCTION)
                original = self.path.read_text()
                _ = self.path.write_text(original.replace("| A |", "| A | extra |"))
                for reader in (change_review.review_rows, change_review.review_snapshot):
                    with self.assertRaisesRegex(change_review.ChangeReviewError, "C1 has the wrong number of cells"):
                        _ = reader(self.path)
                if not reviewed:
                    with self.assertRaisesRegex(change_review.ChangeReviewError, "C1 has the wrong number of cells"):
                        _ = change_review.pending(self.path)
                _ = self.path.write_text(original)

    def test_a_write_moves_date_modified_and_keeps_a_listed_production_in_either_form(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 15), "",
                                      Path("~/worktrees/demo-trunk/docs/plans/demo-production.md"), record=staff.snapshot())
        self.assertEqual(self.frontmatter(), [
            "---", 'date_created: "[[2026-10-14]]"', 'date_modified: "[[2026-10-15]]"', "productions:",
            f'  - "{PRODUCTION}"', "showrunner: natedev", "tags:", "  - review", "---"])

    def test_a_new_production_is_added_after_the_listed_ones(self) -> None:
        other = Path.home() / "rust/cargo-liner/docs/child-production.md"
        _ = fixture_member("showrunner", name="child", doc=staff.LiveDoc(remote.local_machine(), other))
        _ = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 15), "", other, record=staff.snapshot())
        _ = change_review.record_verdict(self.path, "C1", "works", date(2026, 10, 16), other)
        self.assertEqual(self.frontmatter()[2:6], [
            'date_modified: "[[2026-10-16]]"', "productions:", f'  - "{PRODUCTION}"',
            '  - "~/rust/cargo-liner/docs/child-production.md"'])

    def test_a_list_without_frontmatter_gains_it_on_its_next_write(self) -> None:
        _ = self.path.write_text(change_review.BODY, encoding="utf-8")
        _ = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 15), "", PRODUCTION, record=staff.snapshot())
        self.assertEqual(self.frontmatter(), [
            "---", 'date_created: "[[2026-10-15]]"', 'date_modified: "[[2026-10-15]]"', "productions:",
            '  - "~/worktrees/demo-trunk/docs/plans/demo-production.md"', "showrunner: natedev", "---"])


ADD_TIME = datetime(2026, 11, 13, 16, 20, tzinfo=ZoneInfo("America/New_York"))
"""The clock that the add tests read: the Merged cell holds its date and time."""


def run(*arguments: str) -> tuple[int, str, str]:
    """The command line's exit code, standard output and standard error."""
    output, error = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(error):
        code = change_review.main(list(arguments))
    return code, output.getvalue(), error.getvalue()


def run_with_image(*arguments: str) -> tuple[int, str, str]:
    """Supply an image explicitly for existing add and edit fixtures."""
    if arguments[0] not in ("add", "edit"):
        return run(*arguments)
    image = ""
    if arguments[0] == "edit":
        options = change_review.CommandLine()
        for flag, attribute in (("--production", "production"), ("--list", "list"), ("--row", "row")):
            if flag in arguments:
                setattr(options, attribute, arguments[arguments.index(flag) + 1])
        try:
            target = change_review.resolve_row(options.row, production=options.production,
                                               review_list=Path(options.list) if options.list else None)
            image = fixture_row_image(target.path, target.row)
        except (change_review.ChangeReviewError, OSError):
            return run(*arguments)
    return run(*arguments, "--image", image or fixture_image())


def run_review_child(arguments: list[str], environment: dict[str, str]) -> int:
    """Run the real command with private output and the fresh CLI's timer reader."""
    with mock.patch.object(showrunners, "timer_docs", TIMER_DOCS):
        result = invoke_cli(change_review, lambda: change_review.main(arguments), arguments,
                            {**environment, "MODELS_CONFIG_TIER_ONLY": "1"}, Path.cwd())
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


def origin_commits(root: Path) -> tuple[Path, str, str]:
    """Create two commits on main and push them to a temporary bare origin."""
    repo = root / "source"
    repo.mkdir()

    def git(*arguments: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True,
                              text=True, check=True).stdout.strip()

    _ = git("init", "-q", "-b", "main")
    for key, value in (("user.name", "Review fixture"), ("user.email", "review@example.invalid"),
                       ("commit.gpgsign", "false")):
        _ = git("config", key, value)
    _ = git("commit", "-q", "--allow-empty", "-m", "First change")
    first = git("rev-parse", "HEAD")
    _ = git("commit", "-q", "--allow-empty", "-m", "Second change")
    second = git("rev-parse", "HEAD")
    origin = root / "origin.git"
    _ = git("init", "-q", "--bare", str(origin))
    _ = git("remote", "add", "origin", str(origin))
    _ = git("push", "-q", "origin", "main")
    return repo, first, second


class ExclusionsTests(unittest.TestCase):
    def test_one_graph_gives_the_history_that_each_outside_branch_had_before_it_imported_a_merge(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                                  env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()

        def merge(name: str) -> str:
            _ = git("switch", "-q", "-c", name, "main")
            _ = git("commit", "-q", "--allow-empty", "-m", name)
            _ = git("switch", "-q", "main")
            _ = git("merge", "-q", "--no-ff", "-m", f"merge {name}", name)
            return git("rev-parse", "HEAD")

        _ = git("init", "-q", "-b", "main")
        _ = git("commit", "-q", "--allow-empty", "-m", "base")
        first = merge("one")
        _ = git("switch", "-q", "-c", "other")
        _ = git("commit", "-q", "--allow-empty", "-m", "own work")
        own = git("rev-parse", "HEAD")
        _ = git("switch", "-q", "main")
        second = merge("two")
        _ = git("switch", "-q", "other")
        _ = git("merge", "-q", "--no-ff", "-m", "import main", "main")
        _ = git("switch", "-q", "main")
        third = merge("three")
        exclusions = change_review._Exclusions(root, [first, second, third], ["other"])  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(exclusions(first), [])
        self.assertEqual(exclusions(second), [own])
        self.assertEqual(exclusions(third), ["other"])
        self.assertEqual(exclusions_check.differences(root, [first, second, third], ["other", "main"]), [])


class ReadyListTests(ProducerFixture):
    copies_fixture: ClassVar[bool] = True
    repo: Path = Path()
    doc: Path = Path()
    promotion: Path = Path()
    listing: Path

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        source = self.root / "source"
        _ = self.git("clone", "--branch", "main", str(self.root / "origin.git"), str(source))
        self.repo = source
        self.doc = source / self.doc.name
        _ = self.git("config", "user.name", "Ready fixture")
        _ = self.git("config", "user.email", "ready@example.invalid")
        self.promotion = self.root / "promotion"
        _ = self.git("clone", "--branch", "main", str(self.root / "origin.git"), str(self.promotion))
        _ = self.git("checkout", "-b", "integration")
        _ = self.git("push", "origin", "integration")
        _ = self.doc.write_text(f"# Top\n- **Change review:** `{self.listing}`\n")
        _ = recorded_showrunner("top", self.doc)

    @override
    def fixture_paths(self) -> None:
        self.repo = self.root / "source"
        self.doc = self.repo / self.doc.name
        self.promotion = self.root / "promotion"

    def production_checkout(self, branch: str) -> Path:
        checkout = self.root / branch
        _ = self.git("worktree", "add", str(checkout), branch)
        return checkout

    def merge_change(self, lines: str, *, branch: str = "old-branch", day: str = "2026-11-13T12:00:00Z",
                     inner_subject: str = "") -> str:
        _ = self.git("checkout", "-b", branch)
        environment = {**os.environ, "GIT_AUTHOR_DATE": day, "GIT_COMMITTER_DATE": day}
        subject = inner_subject or f"checkpoint({branch}): visible change"
        message = pictured_review_lines(f"{subject}\n\n{lines}")
        commits = [("commit", "--allow-empty", "-m", message)]
        if inner_subject:
            commits.append(("commit", "--allow-empty", "-m", "Save the phase"))
        for arguments in (*commits, ("checkout", "integration"),
                          ("merge", "--no-ff", branch, "-m", f"Merge {branch} into integration")):
            result = subprocess.run(["git", "-C", str(self.repo), *arguments], env=environment,
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        _ = self.git("push", "origin", "integration")
        self.record_unit_commit(self.git("rev-parse", "HEAD^2"), branch)
        return self.git("rev-parse", "HEAD")

    def promote(self) -> None:
        for arguments in (("fetch", "origin", "integration"), ("merge", "--ff-only", "origin/integration"),
                          ("push", "origin", "main")):
            result = subprocess.run(["git", "-C", str(self.promotion), *arguments],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)

    def ready(self, *options: str) -> tuple[int, str, str]:
        return run("list-ready", "--repo", str(self.repo), "--production", "top", *options)

    def live(self, merged: str, step: str = "restart") -> tuple[int, str, str]:
        return run("live", "--repo", str(self.repo), "--production", "top", "--merged", merged, "--step", step)

    def recorded_merge(self, title: str, branch: str = "old-branch") -> tuple[str, str]:
        """A merge of a unit line on one item with its delivery record, not yet on main: (item, merge)."""
        from scripts.production import merge_records

        work = the_list.add(KEEPER_ID, title, owner=self.unit.id, source="test", changes={})
        merged = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: Ready change | Read | Ready",
                                   branch=branch)
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{merged}^1", merged, "integration")
        return work.id, merged

    def test_a_change_goes_on_its_item_before_main_moves_and_once(self) -> None:
        item, merged = self.recorded_merge("Work added before the push")
        written = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertEqual(len(written), 1, written)
        self.assertIn((item, merged[:change_review.SHORT]), change_review.entry_keys())
        row = change_review.pending(self.listing)[-1]
        self.assertFalse(change_review.merged_on_main(row["Merged"]), "the page shows not yet before main moves")
        self.assertEqual(change_review.add_changes(self.repo, self.doc, "integration", merged), [])
        self.promote()
        _ = self.git("fetch", "origin", "main")
        self.assertTrue(change_review.merged_on_main(row["Merged"]), "main has the merge, read from main")

    def backfilled_pair(self) -> tuple[str, str, str, str]:
        """List 2649: two recorded merges on main, one with a Visible line and one with none: (items and merges)."""
        from scripts.production import delivery_store, merge_records

        seen, seen_merge = self.recorded_merge("Work with a Visible line", branch="seen-branch")
        work = the_list.add(KEEPER_ID, "Work with no Visible line", owner=self.unit.id, source="test", changes={})
        plain_merge = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: none — runner only",
                                        branch="plain-branch")
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{plain_merge}^1", plain_merge, "integration")
        # backfill --write marks each record it saves; only those rows close.
        for record in delivery_store.records():
            delivery_store.save(replace(record, backfilled=True))
        self.promote()
        _ = self.git("fetch", "origin", "main")
        return seen, seen_merge, work.id, plain_merge

    def backfill(self) -> list[str]:
        from scripts.production import merge_records

        # A verdict message goes out only through send.py; the backfill close must never reach it.
        with mock.patch.object(session_send, "send_argv", side_effect=AssertionError("a verdict message was sent")):
            added = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=True)
        self.assertEqual(added.missing, ())
        return added.lines

    def test_the_backfill_adds_one_open_row_and_closes_the_other_as_the_tool(self) -> None:
        from scripts.production import merge_records

        seen, seen_merge, plain, plain_merge = self.backfilled_pair()
        rehearsal = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=False)
        planned = sorted((*line.split("\t")[:2], line.split("\t")[3], line.split("\t")[4][-change_review.SHORT:])
                         for line in rehearsal.lines[:-2])
        self.assertEqual(planned, sorted([("added", "open", seen, seen_merge[:change_review.SHORT]),
                                          ("added", "Reviewed", plain, plain_merge[:change_review.SHORT])]))
        self.assertEqual(rehearsal.missing, ())
        self.assertEqual(change_review.entry_keys(), set(), "the rehearsal writes nothing")
        lines = self.backfill()
        keys = change_review.entry_keys()
        self.assertIn((seen, seen_merge[:change_review.SHORT]), keys)
        self.assertIn((plain, plain_merge[:change_review.SHORT]), keys)
        open_rows = [row for row in change_review.pending(self.listing) if row.get(change_review.ITEM)]
        self.assertEqual(len(open_rows), 1, open_rows)
        self.assertIn(seen, open_rows[0][change_review.ITEM])
        closed, = [row for row in change_review.review_snapshot(self.listing).reviewed
                   if plain_merge[:change_review.SHORT] in row.get("Merged", "")]
        self.assertEqual(closed["Verdict"], merge_records.EARLIER_VERDICT)
        self.assertIn(change_review.BACKFILL_CLOSER, closed["Review log"])
        self.assertNotIn("nate", closed["Review log"])
        delivery = change_routing.delivery_path(change_routing.review_root(), self.listing, closed["#"])
        self.assertFalse(delivery.exists(), "no verdict exchange starts for the closed row")
        self.assertIn("closed 1 row(s)", lines[-2])
        self.assertEqual(len(lines), 4, "one line for each written row")
        rerun = self.backfill()
        self.assertEqual(rerun, [f"0 entry(s) not added: added 0 row(s); filled 0 row(s); closed 0 row(s) as "
                                 + f"{merge_records.EARLIER_VERDICT}: none",
                                 "0 entry(s) still not on their item: none"])

    def test_a_row_of_another_merge_does_not_cover_a_record_entry(self) -> None:
        """List 2649: only a row of its own merge on its own item covers a record entry."""
        seen, seen_merge, plain, plain_merge = self.backfilled_pair()
        # Old rows with the same words, or a row that brought the checkpoint, covered an entry before List 2649.
        with (mock.patch.object(change_review, "_brought_by_another_row", return_value=True),
              mock.patch.object(change_review, "_covered", return_value=True)):
            _ = self.backfill()
        keys = change_review.entry_keys()
        self.assertIn((seen, seen_merge[:change_review.SHORT]), keys)
        self.assertIn((plain, plain_merge[:change_review.SHORT]), keys)

    def test_a_row_that_a_merge_tool_added_stays_open(self) -> None:
        """List 2649: a merge recorded by a merge tool, with no Visible line, keeps its row open for nate."""
        from scripts.production import merge_records

        _, _, plain, plain_merge = self.backfilled_pair()
        work = the_list.add(KEEPER_ID, "Work after the merge tools recorded", owner=self.unit.id, source="test", changes={})
        later = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: none — runner only", branch="later-branch")
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{later}^1", later, "integration")
        _ = change_review.add_changes(self.repo, self.doc, "integration", later)
        self.promote()
        _ = self.git("fetch", "origin", "main")
        rehearsal = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=False)
        # The rehearsal runs the write, so only the backfilled row closes; the later row stays open.
        self.assertIn("a write would close 1 row(s)", rehearsal.lines[-2])
        self.assertEqual([line.split("\t")[3] for line in rehearsal.lines[:-2] if line.split("\t")[1] == "Reviewed"],
                         [plain])
        for _ in range(2):
            _ = self.backfill()
            pending = change_review.pending(self.listing)
            self.assertTrue(any(work.id in row.get(change_review.ITEM, "") for row in pending), "the later row stays open")
            self.assertFalse(any(plain in row.get(change_review.ITEM, "") for row in pending))
        del plain_merge

    def test_a_merge_closes_the_entry_that_its_reviewer_confirmed(self) -> None:
        from scripts.production import merge_records

        for route in (list_settings.Route.SOURCE, list_settings.Route.MOVED):
            with self.subTest(route=route):
                list_settings.write_routes(list_records.folder(KEEPER_ID), {list_settings.Family.CHANGES: route})
                work = the_list.add(KEEPER_ID, "Change the runner", owner=self.unit.id, source="test", changes={})
                merged = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: none — runner only",
                                           branch=f"hidden-{route}")
                source = self.git("rev-parse", "HEAD^2")
                _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, source, f"{merged}^1",
                                                  merged, "integration")
                _ = merge_records.confirm_no_visible_change(source, work.id, "runner only", "astra")
                _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
                row, = [row for row in change_review.review_rows(self.listing) if work.id in row.get(change_review.ITEM, "")]
                self.assertEqual(row.get("Verdict"), f"works: {delivery_store.NO_VISIBLE_CHANGE}, confirmed by astra")

    def test_a_rerun_closes_a_backfill_row_that_a_stop_left_open(self) -> None:
        _, _, plain, plain_merge = self.backfilled_pair()
        # The stop came after the row write and before the close.
        _ = change_review.list_ready_rows(self.repo, self.doc, "main",
                                          selection=change_review.AddBeforePush((plain_merge,)))
        self.assertTrue(any(plain in row.get(change_review.ITEM, "") for row in change_review.pending(self.listing)))
        from scripts.production import merge_records

        rehearsal = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=False)
        self.assertIn("a write would close 1 row(s)", rehearsal.lines[-2])
        lines = self.backfill()
        self.assertIn("closed 1 row(s)", lines[-2])
        self.assertFalse(any(plain in row.get(change_review.ITEM, "") for row in change_review.pending(self.listing)))

    def test_the_unit_line_fills_the_entry_row_and_adds_no_second_row(self) -> None:
        _, merged = self.recorded_merge("Work with a unit line")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.promote()
        code, _, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        rows = [row for row in change_review.pending(self.listing) if merged[:change_review.SHORT] in row["Merged"]]
        self.assertEqual([row["Change"] for row in rows], ["Ready change"])
        self.assertTrue(rows[0].get(change_review.IMAGE), "the unit line brings its picture to the same row")

    def several_commits_merge(self, line: str, branch: str = "several-branch") -> tuple[str, str]:
        """List 6034: a merge whose first commit has the unit line; repairs with no line and a none line follow it."""
        from scripts.production import merge_records

        work = the_list.add(KEEPER_ID, "Work of several commits", owner=self.unit.id, source="test", changes={})
        trailer = f"Change-Review-Item: {work.id}"
        _ = self.git("checkout", "-b", branch)
        for message in (
                pictured_review_lines(f"checkpoint({branch}): phase 1 — The page\n\n{trailer}\n{line}"),
                f"fix(list-copy): leave the document to its own commit\n\n{trailer}",
                f"fix(console): name the owner of the page\n\n{trailer}",
                f"docs({branch}): record the review\n\n{trailer}\nChange-Review: none — the documents only"):
            _ = self.git("commit", "--allow-empty", "-m", message)
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", branch, "-m", f"Merge {branch} into integration")
        _ = self.git("push", "origin", "integration")
        merged = self.git("rev-parse", "HEAD")
        self.record_unit_commit(self.git("rev-parse", "HEAD^2"), branch)
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{merged}^1", merged, "integration")
        return work.id, merged

    def merge_rows(self, merged: str) -> list[dict[str, str]]:
        return [row for row in change_review.pending(self.listing) if merged[:change_review.SHORT] in row["Merged"]]

    def test_the_line_of_an_older_commit_is_on_the_entry_before_main_moves(self) -> None:
        """List 6034: the entry said "came with no check steps" until the scan after the push."""
        item, merged = self.several_commits_merge("Change-Review: Ready change | Read | Ready")
        written = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertEqual(len(written), 1, written)
        entry, = self.merge_rows(merged)
        self.assertEqual((entry["Change"], entry[change_review.CHECK], entry[change_review.ITEM]),
                         ("Ready change", "Read. You see: Ready", item))
        self.assertTrue(entry.get(change_review.IMAGE), "the line brings its picture")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        rows = self.merge_rows(merged)
        self.assertEqual(rows[0], entry, "the scan after the push does not change the filled entry")
        self.assertEqual([row["Change"] for row in rows].count("Ready change"), 1, rows)

    def test_a_line_that_waits_for_a_step_does_not_fill_the_entry_before_main_moves(self) -> None:
        _, merged = self.several_commits_merge("Change-Review: Ready change | Read | Ready | after restart")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        entry, = self.merge_rows(merged)
        self.assertTrue(change_review.record_entry(entry[change_review.CHECK]), entry)

    def test_a_failed_fill_does_not_stop_the_push(self) -> None:
        real = change_review.publication_changes
        failures = (change_review.ChangeReviewError("the fill failed"), staff.StaffUnreadable("the fill failed"),
                    OSError("the fill failed"), ValueError("the fill failed"))
        for number, failure in enumerate(failures):
            with self.subTest(failure=type(failure).__name__):
                item, merged = self.several_commits_merge("Change-Review: Ready change | Read | Ready", f"several-{number}")
                calls: list[int] = []

                def changes(*arguments: object, **options: object) -> object:
                    calls.append(1)
                    # The first call makes the entry of the record; the second one makes the fill.
                    if len(calls) == 2:
                        raise failure
                    return real(*arguments, **options)  # pyright: ignore[reportArgumentType]

                with mock.patch.object(change_review, "publication_changes", side_effect=changes), \
                        redirect_stderr(io.StringIO()) as printed:
                    _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
                self.assertIn("wait for the scan after the push: the fill failed", printed.getvalue())
                self.assertIn((item, merged[:change_review.SHORT]), change_review.entry_keys())
                self.promote()
                self.assertEqual(self.ready()[0], 0)
                rows = [row["Change"] for row in self.merge_rows(merged)]
                self.assertEqual((rows[0], rows.count("Ready change")), ("Ready change", 1), rows)

    def test_add_entries_fills_a_blank_entry_of_a_merge_on_main_with_its_unit_line(self) -> None:
        """List 2607: an entry with no check steps takes the Change-Review line of its commit, once, with no new row."""
        from scripts.production import merge_records

        item, merged = self.recorded_merge("Work whose scan never came")
        # An entry of a push before List 6034 has only the words of its record.
        with mock.patch.object(change_review, "_valid_unit_commits", return_value=[]):
            _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.promote()
        _ = self.git("fetch", "origin", "main")

        def rows() -> list[dict[str, str]]:
            return [row for row in change_review.pending(self.listing) if merged[:change_review.SHORT] in row["Merged"]]

        self.assertTrue(change_review.record_entry(rows()[0][change_review.CHECK]), "the entry has no check steps")
        self.assertEqual(change_review.unfilled_entries(), {(item, merged[:change_review.SHORT])})
        rehearsal = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=False)
        # The row was on the list before the run, so the report names it filled, not added.
        self.assertEqual([(line.split("\t")[0], line.split("\t")[5]) for line in rehearsal.lines[:-2]],
                         [("filled", "Ready change")])
        self.assertIn("would add 0 row(s); would fill 1 row(s)", rehearsal.lines[-2])
        self.assertTrue(change_review.record_entry(rows()[0][change_review.CHECK]), "the rehearsal writes only copies")
        for _ in range(2):
            _ = self.backfill()
            self.assertEqual([(row["Change"], row[change_review.ITEM]) for row in rows()], [("Ready change", item)])
            self.assertFalse(change_review.record_entry(rows()[0][change_review.CHECK]))
        self.assertEqual(change_review.unfilled_entries(), set())

    def test_the_entry_rehearsal_adds_the_row_of_a_record_that_the_write_saves_first(self) -> None:
        """List 2607: the rehearsal reads the records that a write would save, so it names the same rows."""
        from scripts.production import delivery_store, merge_records

        work = the_list.add(KEEPER_ID, "Work with no record", owner=self.unit.id, source="test", changes={})
        merged = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: Ready change | Read | Ready",
                                   branch="unrecorded-branch")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        rehearsal = merge_records.add_entries(self.repo, self.doc, "2000-01-01", write=False)
        self.assertEqual([(line.split("\t")[0], line.split("\t")[3]) for line in rehearsal.lines[:-2]],
                         [("added", work.id)], rehearsal.lines)
        self.assertEqual((rehearsal.missing, delivery_store.records()), ((), []), "the rehearsal saves no record")
        self.assertIn("would add 1 row(s); would fill 0 row(s)", rehearsal.lines[-2])
        self.assertIn("added 1 row(s); filled 0 row(s)", self.backfill()[-2])
        self.assertEqual([item for item, _ in change_review.entry_keys()], [work.id])
        del merged

    def test_a_fill_whose_line_image_is_gone_waits_and_the_other_rows_go_on(self) -> None:
        """List 2607: a gone line image stops only its own fill; the write adds the rows after it."""
        from scripts.production import merge_records

        gone = the_list.add(KEEPER_ID, "Work whose image is gone", owner=self.unit.id, source="test", changes={})
        gone_merge = self.merge_change(f"Change-Review-Item: {gone.id}\n"
                                       + "Change-Review: Ready change | Read | Ready | image abcdef012345",
                                       branch="gone-branch")
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{gone_merge}^1", gone_merge, "integration")
        _ = change_review.add_changes(self.repo, self.doc, "integration", gone_merge)
        later, later_merge = self.recorded_merge("Work after the gone image", branch="later-branch")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        self.assertEqual(change_review.unfilled_entries(), {(gone.id, gone_merge[:change_review.SHORT])})
        lines = self.backfill()
        self.assertIn((later, later_merge[:change_review.SHORT]), change_review.entry_keys(), lines)
        self.assertEqual(change_review.unfilled_entries(), {(gone.id, gone_merge[:change_review.SHORT])},
                         "the entry keeps no check steps until its picture comes")

    def test_a_replaced_entry_picture_stands_for_a_line_image_that_is_gone(self) -> None:
        """List 2467: a merge tool puts a new picture on the entry when the line's image is gone. The scan fills
        the entry with the line's words and that picture, and does not read the gone image again."""
        from scripts.production import merge_records

        work = the_list.add(KEEPER_ID, "Work whose image is gone", owner=self.unit.id, source="test", changes={})
        merged = self.merge_change(f"Change-Review-Item: {work.id}\n"
                                   + "Change-Review: Ready change | Read | Ready | image abcdef012345")
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, self.git("rev-parse", "HEAD^2"),
                                          f"{merged}^1", merged, "integration")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        short = merged[:change_review.SHORT]
        entry, = [row for row in change_review.pending(self.listing) if short in row["Merged"]]
        shot = self.root / "replacement.png"
        _ = shot.write_bytes(b"replacement image")
        replacement = image_store.register_change(shot)
        _ = change_review.edit_row(self.listing, entry["#"], change_review.KeepRowText(), date(2026, 12, 13), self.doc,
                                   image=replacement)
        self.promote()
        for _ in range(2):
            code, _, error = self.ready()
            self.assertEqual(code, 0)
            self.assertNotIn("abcdef012345", error)
            rows = [row for row in change_review.pending(self.listing) if short in row["Merged"]]
            self.assertEqual([(row["#"], row["Change"], row.get(change_review.IMAGE)) for row in rows],
                             [(entry["#"], "Ready change", replacement)])

    def test_a_verdict_on_the_entry_stays_when_the_unit_line_comes(self) -> None:
        _, merged = self.recorded_merge("Work with a verdict")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        entry = change_review.pending(self.listing)[-1]["#"]
        _ = change_review.record_verdict(self.listing, entry, "works", date(2026, 12, 9), self.doc)
        self.promote()
        code, _, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        short = merged[:change_review.SHORT]
        self.assertEqual([row for row in change_review.pending(self.listing) if short in row["Merged"]], [])
        reviewed = [row for row in change_review.review_rows(self.listing) if short in row.get("Merged", "")]
        self.assertEqual([row["#"] for row in reviewed], [entry])
        self.assertTrue(reviewed[0].get("Verdict", "").startswith("works"))

    def test_a_line_with_no_item_cell_covers_only_its_checkpoint_item(self) -> None:
        """Review finding 2: the other items of the merge still get their entries."""
        line = change_review.Commit("a" * 40, "work", "work\n\nChange-Review: Ready change | Read | Ready\n", (), 0)
        other = change_review.Commit("b" * 40, "more", "more\n", (), 0)
        items = {line.sha: change_review.WorkListItem("L1"), other.sha: change_review.WorkListItem("L2")}
        self.assertEqual(change_review._covered_items([line, other], items), {"L1"})  # pyright: ignore[reportPrivateUsage]

    def test_a_change_not_added_to_its_item_stops_the_push(self) -> None:
        _, merged = self.recorded_merge("Work whose list write fails")
        with mock.patch.object(change_review, "list_ready_rows", return_value=[]):
            with self.assertRaisesRegex(change_review.ChangeReviewError, "the change is not added to its item"):
                _ = change_review.add_changes(self.repo, self.doc, "integration", merged)

    def test_move_item_refuses_an_entry_and_the_unit_line_fills_it(self) -> None:
        """Opus read point 11: move-item before the unit line comes is refused, so the line fills the entry."""
        item, merged = self.recorded_merge("Work whose entry stays")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        entry = change_review.pending(self.listing)[-1]["#"]
        other = the_list.add(KEEPER_ID, "The item that asks for the entry", owner=self.unit.id, source="test", changes={})
        before = self.listing.read_bytes()
        with self.assertRaisesRegex(list_records.ListError, f"{item}: the separate item has work"):
            change_review._move_item(change_review.ReviewRowTarget(self.listing, entry),  # pyright: ignore[reportPrivateUsage]
                                     change_review.WorkListItem(item), change_review.WorkListItem(other.id))
        self.assertEqual(self.listing.read_bytes(), before)
        self.promote()
        code, _, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        short = merged[:change_review.SHORT]
        rows = [row for row in change_review.pending(self.listing) if short in row["Merged"]]
        self.assertEqual([(row["#"], row["Change"], row[change_review.ITEM]) for row in rows],
                         [(entry, "Ready change", item)])

    def test_a_re_merge_leaves_no_orphan_on_main_and_an_undone_merge_takes_back_its_entry(self) -> None:
        """Opus read point 3: "on main" comes from main for the row's own merge, never True by default."""
        from scripts.lib import build_folders
        from scripts.production import merge_records

        _, merged = self.recorded_merge("Work merged twice")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        row = change_review.pending(self.listing)[-1]
        # A re-merge of the same unit commit replaces the record, which is keyed by source and item.
        _ = self.git("checkout", "-b", "again", f"{merged}^1")
        _ = self.git("merge", "--no-ff", "-m", "Merge again", f"{merged}^2")
        again = self.git("rev-parse", "HEAD")
        _ = merge_records.record_delivery(self.repo, merge_records.DeliveryKind.MERGE, f"{merged}^2", f"{again}^1",
                                          again, "integration")
        _ = self.git("checkout", "integration")
        with mock.patch.object(build_folders, "verified_main_checkouts", return_value={"repo": self.repo}):
            self.assertFalse(change_review.merged_on_main(row["Merged"]), "the row with no record is not on main")
            self.promote()
            _ = self.git("fetch", "origin", "main")
            self.assertTrue(change_review.merged_on_main(row["Merged"]), "main has the merge, read from main")
            self.assertFalse(change_review.merged_on_main(again[:change_review.SHORT]), "main has no re-merge")
        self.assertEqual(change_review.take_back_changes([merged], self.doc), [])
        _, unpushed = self.recorded_merge("Work undone before main", "undone-branch")
        _ = change_review.add_changes(self.repo, self.doc, "integration", unpushed)
        entry = change_review.pending(self.listing)[-1]["#"]
        lines = change_review.take_back_changes([unpushed], self.doc)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(entry, lines[0])
        self.assertNotIn(entry, [pending["#"] for pending in change_review.pending(self.listing)])

    def test_an_unreadable_record_repo_does_not_decide_on_main_alone(self) -> None:
        """Opus read round 2, point 5: the host main checkouts answer when the record's repo cannot be read."""
        from dataclasses import replace

        from scripts.lib import build_folders
        from scripts.production import delivery_store

        _, merged = self.recorded_merge("Work whose record repo moved", "moved-branch")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        record, = delivery_store.records_for_merge(merged)
        delivery_store.save(replace(record, repo=str(self.repo.parent / "moved-away")))
        short = merged[:change_review.SHORT]
        # The host checkout list is cached for the process; an earlier test can leave another answer in it.
        change_review._host_main_checkouts.cache_clear()  # pyright: ignore[reportPrivateUsage]
        self.addCleanup(change_review._host_main_checkouts.cache_clear)  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(build_folders, "verified_main_checkouts", return_value={"repo": self.repo}):
            self.assertTrue(change_review.merged_on_main(short), "a host main checkout holds the merge")

    def test_a_hung_main_read_shows_not_on_main_and_reads_again_next_time(self) -> None:
        """List 2607 tip 4 review, finding 2: a git step past its time limit does not break the page."""
        _, merged = self.recorded_merge("Work whose main read hangs", "hung-branch")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        short = merged[:change_review.SHORT]
        with mock.patch.object(change_review, "_host_main_checkouts", return_value=(str(self.repo),)):
            with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 1)):
                self.assertFalse(change_review.merged_on_main(short), "a hung read is not on main")
            self.assertTrue(change_review.merged_on_main(short), "the next read answers from main")

    def test_a_recorded_row_is_on_main_only_for_its_full_merge_hash(self) -> None:
        """Opus read tip 2c, point 6: another commit with the same short hash does not put a recorded row on main."""
        _, merged = self.recorded_merge("Work whose short hash another commit shares", "shared-branch")
        short = merged[:change_review.SHORT]
        other = short + "0" * (len(merged) - len(short))
        self.assertNotEqual(other, merged)
        with mock.patch.object(change_review, "_main_commits", return_value=(other,)), \
                mock.patch.object(change_review, "_host_main_checkouts", return_value=(str(self.repo),)):
            self.assertFalse(change_review.merged_on_main(short))
        with mock.patch.object(change_review, "_main_commits", return_value=(merged,)), \
                mock.patch.object(change_review, "_host_main_checkouts", return_value=(str(self.repo),)):
            self.assertTrue(change_review.merged_on_main(short))

    def test_a_rerun_after_a_take_back_adds_the_entry_again(self) -> None:
        """Opus read tip 2b round 2: a withdrawn entry links nothing, so the rerun of the same merge adds a new one."""
        item, merged = self.recorded_merge("Work taken back, then pushed again")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        short = merged[:change_review.SHORT]
        first = change_review.pending(self.listing)[-1]["#"]
        links = [key for key in the_list.change_item_records()[item].item.reviews if key.endswith(f"/{first}")]
        self.assertEqual(len(links), 1, links)
        self.assertEqual(len(change_review.take_back_changes([merged], self.doc)), 1)
        self.assertNotIn((item, short), change_review.entry_keys())
        # List 2607 point 7: the withdrawn entry leaves its item too.
        self.assertNotIn(links[0], the_list.change_item_records()[item].item.reviews)
        written = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertEqual(len(written), 1, written)
        entry = change_review.pending(self.listing)[-1]
        self.assertNotEqual(entry["#"], first)
        self.assertEqual((entry[change_review.ITEM], entry["Merged"].split(" · ")[-1][:change_review.SHORT]), (item, short))
        self.assertIn((item, short), change_review.entry_keys())

    def test_a_scan_adds_no_second_entry_for_one_that_a_person_withdrew(self) -> None:
        """List 2607: a withdrawn wrong entry came back at the next scan after one row of its merge lost its link."""
        item, merged = self.recorded_merge("Work on a wrong item")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        entry = change_review.pending(self.listing)[-1]["#"]
        self.assertTrue(change_review.withdraw_row(self.listing, entry, r"No \| <br>", datetime.now(UTC), self.doc, off_item=True))
        before = self.listing.read_text(encoding="utf-8")
        with mock.patch.object(change_review, "merge_commits", wraps=change_review.merge_commits) as read:
            self.assertEqual(self.ready()[0], 0)
        self.assertNotIn(merged, {cast(str, call.args[1]) for call in read.call_args_list}, "the merge is not read again")
        change_review._scan_record(self.doc, "integration", ".txt").unlink()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_text(encoding="utf-8"), before, "a full scan adds no row")
        self.assertIn((item, merged[:change_review.SHORT]), change_review.entry_keys())

    def test_the_count_names_an_entry_that_was_taken_back_and_not_one_that_a_person_withdrew(self) -> None:
        """List 2607: the alert named nine wrong entries that a person had withdrawn."""
        from scripts.production import merge_records

        item, merged = self.recorded_merge("Work with an answer")
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.promote()
        _ = self.git("fetch", "origin", "main")

        def named() -> list[str]:
            result = merge_records.count(self.repo, "2000-01-01", published=change_review.entry_keys())
            return [record.item for record in result.not_added]

        entry = change_review.pending(self.listing)[-1]["#"]
        self.assertEqual(named(), [])
        self.assertTrue(change_review.withdraw_row(self.listing, entry, "Wrong item", datetime.now(UTC), self.doc))
        self.assertEqual(named(), [], "a person answered the entry")
        change_review.reopen_row(self.listing, entry, "Right item", datetime.now(UTC), self.doc)
        self.assertEqual(len(change_review.take_back_changes([merged], self.doc)), 1)
        self.assertEqual(named(), [item], "the entry is missing")

    def test_a_stale_origin_main_adds_no_entry_for_a_merge_that_main_has(self) -> None:
        """Opus read point 5: add_changes fetches origin main first, so a merge on main adds no entry."""
        item, merged = self.recorded_merge("Work that main already has")
        self.promote()
        self.assertEqual(change_review.add_changes(self.repo, self.doc, "integration", merged), [])
        self.assertNotIn((item, merged[:change_review.SHORT]), change_review.entry_keys())

    def test_add_changes_fetches_origin_main_once(self) -> None:
        """Opus read tip 2c, point 5: the main push lock holds one fetch, not one for the range and one for the rows."""
        item, merged = self.recorded_merge("Work added with one fetch")
        real = subprocess.run
        fetches: list[list[str]] = []

        def run(arguments: list[str], **options: object) -> object:
            if "fetch" in arguments:
                fetches.append(arguments)
            return real(arguments, **options)  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownVariableType]

        with mock.patch("subprocess.run", side_effect=run):
            written = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertEqual(len(written), 1, written)
        self.assertEqual(len(fetches), 1, fetches)
        self.assertIn((item, merged[:change_review.SHORT]), change_review.entry_keys())

    def test_a_push_reads_each_list_item_once_for_all_entries(self) -> None:
        """List 6000: an entry that reads the List again made a push of 22 entries hold the List locks for minutes."""
        others = [the_list.add(KEEPER_ID, f"Other work {number}", owner=self.unit.id, source="test", changes={}).id
                  for number in range(3)]
        added = [self.recorded_merge(f"Pushed work {number}", branch=f"branch-{number}") for number in range(3)]
        real = record_store.NumberedRecords.text
        reads: Counter[str] = Counter()

        def text(store: record_store.NumberedRecords, identity: str, *, sources: list[Path] | None = None,
                 path: Path | None = None) -> str:
            reads[identity] += 1
            return real(store, identity, sources=sources, path=path)

        with mock.patch.object(record_store.NumberedRecords, "text", text):
            written = change_review.add_changes(self.repo, self.doc, "integration", added[-1][1])
        self.assertEqual(len(written), 3, written)
        self.assertLessEqual({(item, merged[:change_review.SHORT]) for item, merged in added}, change_review.entry_keys())
        self.assertEqual({item: reads[item] for item in others}, dict.fromkeys(others, 1))

    def test_a_push_sees_a_link_that_another_writer_saves_between_two_entries(self) -> None:
        """List 6000: the held read looks at each file again under the locks, so the holder check stays."""
        other = the_list.add(KEEPER_ID, "Work of another writer", owner=self.unit.id, source="test", changes={})
        (first, first_merge), (second, second_merge) = [
            self.recorded_merge(f"Pushed work {number}", branch=f"branch-{number}") for number in range(2)]
        real = the_list.link_published_change
        taken: list[str] = []

        def link(destination: list_destination.ListDestination, key: str) -> None:
            real(destination, key)
            if not taken:
                owner, _, number = key.partition("/C")
                taken.append(f"{owner}/C{int(number) + 1}")
                real(list_destination.ListDestination(KEEPER_ID, other.number), taken[0])

        with (mock.patch.object(the_list, "link_published_change", side_effect=link),
              redirect_stderr(io.StringIO()) as printed,
              self.assertRaisesRegex(change_review.ChangeReviewError, f"not added to its item: {second} ")):
            _ = change_review.add_changes(self.repo, self.doc, "integration", second_merge)
        self.assertIn(f"{second}: another List item already holds {taken[0]}", printed.getvalue())
        self.assertIn((first, first_merge[:change_review.SHORT]), change_review.entry_keys())

    def test_a_failed_fetch_of_origin_main_stops_the_push(self) -> None:
        _, merged = self.recorded_merge("Work whose fetch fails")
        _ = self.git("remote", "set-url", "origin", str(self.repo.parent / "no-such-origin"))
        with self.assertRaisesRegex(change_review.ChangeReviewError, "git fetch origin main failed: .*; main did not move"):
            _ = change_review.add_changes(self.repo, self.doc, "integration", merged)

    def test_the_add_changes_command_adds_the_entry_the_push_hook_names(self) -> None:
        item, merged = self.recorded_merge("Work pushed by hand")
        code, output, error = run("add-changes", "--repo", str(self.repo), "--production", "top", "--merged", merged)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn((item, merged[:change_review.SHORT]), change_review.entry_keys())
        self.assertEqual(run("add-changes", "--repo", str(self.repo), "--production", "top")[0], 1)

    def test_a_production_with_no_change_list_stops_the_push_and_names_the_fix(self) -> None:
        """Opus read tip 2c, point 1: a missing or misspelled Change review line is no off switch."""
        item, merged = self.recorded_merge("Work for a production with no change list")
        lines = self.doc.read_text(encoding="utf-8").splitlines(keepends=True)
        _ = self.doc.write_text("".join(line.replace("- **Change review:**", "* **Change review:**") for line in lines),
                                encoding="utf-8")
        self.assertIsNone(change_review.list_path(self.doc))
        with self.assertRaisesRegex(change_review.ChangeReviewError,
                                    f"{merged[:change_review.SHORT]}: a change for an item and no change list .*main did not move. "
                                    + "Fix: give .* a '- \\*\\*Change review:\\*\\*' line"):
            _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertNotIn((item, merged[:change_review.SHORT]), change_review.entry_keys())

    def test_a_failed_item_link_stops_the_push(self) -> None:
        """Opus read point 1: a row with an empty Item cell is not on its item, so main does not move."""
        item, merged = self.recorded_merge("Work whose item link fails")
        with mock.patch.object(the_list, "link_published_change", side_effect=OSError("link refused")):
            with self.assertRaisesRegex(change_review.ChangeReviewError, f"not added to its item: {item} "):
                _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        short = merged[:change_review.SHORT]
        rows = [row for row in change_review.pending(self.listing) if short in row["Merged"]]
        self.assertEqual([change_review.ITEM in row and row[change_review.ITEM] for row in rows], [""])
        self.assertNotIn(("", short), change_review.entry_keys())
        # The rerun after the repair links the change on its item, and then main can move.
        _ = change_review.add_changes(self.repo, self.doc, "integration", merged)
        self.assertIn((item, short), change_review.entry_keys())
        rows = [row for row in change_review.pending(self.listing) if short in row["Merged"]]
        self.assertEqual([row[change_review.ITEM] for row in rows], [item], "the rerun links the same row, no second row")

    def test_add_list_ready_and_live_fill_optional_cells_in_the_pending_table(self) -> None:
        _ = self.listing.write_text("""## To review

| # | Change | Merged | Review log | How to check | Notes |
| --- | --- | --- | --- | --- | --- |
| C1 | Earlier change | 2026-11-13 | Earlier review | Read | Earlier note |
""", encoding="utf-8")
        work = the_list.add(KEEPER_ID, "Work with two changes", owner=self.unit.id, source="test", changes={})
        merged = self.merge_change(f"Change-Review-Item: {work.id}\n"
                                   + "Change-Review: Ready change | Read | Ready\n"
                                   + "Change-Review: Held change | Read | Live | after restart")
        self.promote()
        image = fixture_image()

        with self.subTest(command="add"):
            result = run("add", "--production", "top", "--repo", str(self.repo),
                         "--change", "Manual change", "--check", "Read", "--see", "Manual", "--image", image)
            self.assertEqual(result, (0, "C2\n", ""))
        with self.subTest(command="list-ready"):
            code, output, error = self.ready()
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Ready change", output)
        with self.subTest(command="live"):
            code, output, error = self.live(merged)
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Held change", output)

        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Change"], row["Review log"], row["Notes"], row[change_review.CHECK])
                          for row in rows], [
            ("Earlier change", "Earlier review", "Earlier note", "Read"),
            ("Manual change", "", "", "Read. You see: Manual"),
            ("Ready change", "", "", "Read. You see: Ready"),
            ("Held change", "", "", "Read. You see: Live"),
        ])
        self.assertEqual(rows[1][change_review.IMAGE], image)
        self.assertEqual([row[change_review.ITEM] for row in rows[1:]], ["L2", work.id, work.id])
        saved, separate = the_list.records(KEEPER_ID, include_closed=True)
        self.assertEqual((saved.id, saved.reviews), (work.id, ("top/C3", "top/C4")))
        self.assertEqual(separate.reviews, ("top/C2",))

        for source, phase, trailers, expected_rows, work_links, separate_links in (
            ("phase-work", work.id.lower(), "Change-Review: Another change | Read | Another result",
             [("Another change", work.id)], ("top/C3", "top/C4", "top/C5"), ("top/C2",)),
            ("phase-suffix", work.id.lower() + "b", "Change-Review: Phase repair | Read | Fixed",
             [("Phase repair", work.id)], ("top/C3", "top/C4", "top/C5", "top/C6"), ("top/C2",)),
            ("row-items", separate.id.lower(), f"Change-Review-Item: {work.id}\n"
             + "Change-Review: Default work | Read | Ready\n"
             + f"Change-Review: Row work | Read | Ready | item {separate.id}",
             [("Default work", work.id), ("Row work", separate.id)],
             ("top/C3", "top/C4", "top/C5", "top/C6", "top/C7"), ("top/C2", "top/C8")),
        ):
            with self.subTest(command="list-ready", source=source):
                _ = self.merge_change(trailers, branch=source)
                checkpoint = self.git("rev-parse", "HEAD^2")
                history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
                event = cast(dict[str, object], json.loads(history.read_text()))
                event["phase_id"] = phase
                _ = history.write_text(json.dumps(event) + "\n")
                self.promote()
                code, output, error = self.ready()
                self.assertEqual((code, error), (0, ""))
                for title, _ in expected_rows:
                    self.assertIn(title, output)
                self.assertEqual([(row["Change"], row[change_review.ITEM])
                                  for row in change_review.pending(self.listing)[-len(expected_rows):]], expected_rows)
                saved, other = the_list.records(KEEPER_ID, include_closed=True)
                self.assertEqual((saved.id, saved.reviews), (work.id, work_links))
                self.assertEqual(other.reviews, separate_links)

        for branch, phase, trailer, cell, inner_subject, expected in (
            ("upper-phase", work.id, "", "", "", work.id),
            ("phase-with-suffix", work.id.lower() + "park2", "", "", "", work.id),
            ("bad-cell-use-trailer", separate.id, f"Change-Review-Item: {work.id}\n", " | item L99999", "", work.id),
            ("bad-cell-use-phase", work.id.lower(), "", " | item L99999", "", work.id),
            ("inner-phase", work.id, "", "", "checkpoint(panel): Repair the panel", work.id),
            ("numeric-scope", work.id, "", "", f"feat({separate.number}): Repair the panel", separate.id),
            ("word-scope", work.id, "", "", f"feat(list): Repair List {separate.number}", work.id),
            ("missing-scope", work.id, "", "", "feat(99999): Repair the panel", work.id),
            ("manual-inner", work.id, "", "", "fix(panel): Repair the panel", work.id),
        ):
            with self.subTest(command="add" if branch == "manual-inner" else "list-ready", source=branch):
                merged = self.merge_change(f"{trailer}Change-Review: {branch} | Read | Ready{cell}",
                                           branch=branch, inner_subject=inner_subject)
                checkpoint = self.git("rev-parse", "HEAD^2")
                history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
                event = cast(dict[str, object], json.loads(history.read_text()))
                event["phase_id"] = phase
                _ = history.write_text(json.dumps(event) + "\n")
                self.promote()
                if branch == "manual-inner":
                    _ = self.git("fetch", "origin", "main")
                    code, output, warning = run("add", "--production", "top", "--repo", str(self.repo),
                                                "--merged", merged, "--change", branch, "--check", "Read",
                                                "--see", "Ready", "--image", image)
                    self.assertEqual(code, 0, warning)
                    self.assertEqual(output.strip(), change_review.pending(self.listing)[-1]["#"])
                else:
                    code, output, warning = self.ready()
                    self.assertEqual(code, 0, warning)
                    self.assertIn(branch, output)
                row = change_review.pending(self.listing)[-1]
                self.assertEqual((row["Change"], row[change_review.ITEM]), (branch, expected))
                self.assertIn(f"top/{row['#']}", list_records.load(KEEPER_ID, expected).reviews)
                if cell or branch == "missing-scope":
                    self.assertIn("L99999", warning)
                else:
                    self.assertEqual(warning, "")

        tree = self.git("rev-parse", "HEAD^{tree}")

        def commit(message: str, *parents: str) -> str:
            return self.git("commit-tree", tree, *(arg for parent in parents for arg in ("-p", parent)), "-m", message)

        for finding, title, command, expected in (
            ("F001", "Change on a side branch", "list-ready", ""),
            ("F002", "Closer outer checkpoint", "list-ready", work.id),
            ("F003", "Add by the row commit", "add", work.id),
            ("F004", "Explicit item on the inner row", "add", work.id),
            ("F001-fork", "Change before two checkpoints", "list-ready", ""),
            ("F005", "Add from main when integration lacks the row", "add", work.id),
            ("F006", "Explicit item in the supplied merge", "add", work.id),
            ("F008", "Replacement row in the supplied merge", "add", work.id),
        ):
            with self.subTest(finding=finding):
                base = self.git("rev-parse", "HEAD")
                cell = (f" | item {work.id}" if finding in ("F004", "F006")
                        else f" | item {separate.id}" if finding == "F008" else "")
                row_commit = commit(pictured_review_lines(
                    f"fix(panel): {title}\n\nChange-Review: {title} | Read | Ready{cell}"), base)
                phases: list[tuple[str, str]] = []
                if finding == "F001":
                    other = commit("Change the other unit", base)
                    tip = checkpoint = commit("Merge the side branch", other, row_commit)
                elif finding == "F002":
                    side = commit("First side change", row_commit)
                    side = commit("Second side change", side)
                    checkpoint = commit("Save the side checkpoint", side)
                    tip = commit("Merge the side changes", row_commit, checkpoint)
                elif finding == "F001-fork":
                    original = commit("Continue the original work", row_commit)
                    original = commit("Save the original checkpoint", original)
                    checkpoint = commit("Save the fork checkpoint", row_commit)
                    tip = commit("Merge the two checkpoints", original, checkpoint)
                    phases.append((original, work.id))
                elif finding == "F006":
                    checkpoint = commit("Merge the explicit row", base, row_commit)
                    duplicate = commit(pictured_review_lines(
                        f"fix(other): {title}\n\nChange-Review: {title} | Read | Other result | item {separate.id}"), base)
                    tip = commit("Merge another row with the same title", checkpoint, duplicate)
                elif finding == "F008":
                    replacement = commit(pictured_review_lines(
                        f"checkpoint(panel): {title}\n\nChange-Review: {title} | Read | Ready | item {work.id}"), row_commit)
                    tip = checkpoint = commit("Merge the replacement row", base, replacement)
                else:
                    tip = checkpoint = commit("Save the phase", row_commit)
                merge_message = f"Merge {finding} into integration"
                if finding == "F004":
                    merge_message += f"\n\nChange-Review-Item: {separate.id}"
                merge = commit(merge_message, base, tip)
                phases.append((checkpoint, separate.id if finding in ("F001", "F002", "F001-fork", "F006", "F008")
                               else work.id))
                if finding == "F002":
                    phases.append((merge, work.id))
                for sha, identity in phases:
                    self.record_unit_commit(sha, "old-branch")
                    history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{sha}.jsonl"
                    event = cast(dict[str, object], json.loads(history.read_text()))
                    event["phase_id"] = identity
                    _ = history.write_text(json.dumps(event) + "\n")
                _ = self.git("merge", "--ff-only", merge)
                _ = self.git("push", "origin", "integration")
                self.promote()
                if command == "add":
                    _ = self.git("fetch", "origin", "main")
                    if finding == "F005":
                        _ = self.git("update-ref", "refs/remotes/origin/integration", base)
                    merged = (row_commit if finding in ("F003", "F005")
                              else checkpoint if finding in ("F006", "F008") else merge)
                    code, _, warning = run("add", "--production", "top", "--repo", str(self.repo),
                                           "--merged", merged, "--change", title, "--check", "Read",
                                           "--see", "Ready", "--image", image)
                else:
                    code, _, warning = self.ready()
                if finding == "F001-fork":
                    self.assertEqual(code, 0, warning)
                else:
                    self.assertEqual((code, warning), (0, ""))
                row = change_review.pending(self.listing)[-1]
                self.assertEqual(row["Change"], title)
                item = list_records.load(KEEPER_ID, row[change_review.ITEM])
                key = f"top/{row['#']}"
                if expected:
                    self.assertEqual(item.id, expected)
                    self.assertIn(key, item.reviews)
                else:
                    self.assertNotIn(item.id, (work.id, separate.id))
                    self.assertEqual(item.reviews, (key,))
                if finding == "F001-fork":
                    self.assertEqual(len(warning.splitlines()), 1, warning)
                    self.assertIn(key, warning)
                    for phase in phases:
                        self.assertIn(phase[0][:change_review.SHORT], warning)

        for case, phase, phase_message, subject_note, merge_note, expected in (
            ("phase-trailer", "panel", f"Set up the panel\n\nChange-Review-Item: {work.id}",
             f"List {separate.number}", "", work.id),
            ("phase-review-line", "panel", pictured_review_lines(
                f"Set up the panel\n\nChange-Review: Set up the panel | Read | Ready | item {work.id}"),
             f"List {separate.number}", "", work.id),
            ("invalid-trailer-with-review-line", "panel", pictured_review_lines(
                "Set up the panel\n\nChange-Review-Item: invalid\n"
                + f"Change-Review: Set up the panel | Read | Ready | item {work.id}"),
             f"List {separate.number}", "", work.id),
            ("conflicting-trailers", "panel",
             f"Set up the panel\n\nChange-Review-Item: {work.id}\nChange-Review-Item: {separate.id}",
             "", f"List {work.number}", ""),
            ("legacy-review-line", "panel",
             f"Set up List {work.number}\n\nChange-Review: List {work.number} — Set up the panel",
             "", f"List {work.number}/{separate.number}", work.id),
            ("commit-subject", "panel", f"Set up List {work.number}", "", "", work.id),
            ("conflicting-subjects", "panel", f"Set up List {work.number}", "",
             f"List {separate.number}", ""),
            ("merge-subject", "panel", "Set up the panel", "", f"List {work.number}", work.id),
            ("ambiguous-merge-subject", "panel", "Set up the panel", "",
             f"List {work.number}/{separate.number}", ""),
            ("multiline-merge-subject", "panel", "Set up the panel", "",
             f"List {work.number}\nand List {separate.number}", ""),
            ("no-list-reference", "panel", "Set up the panel", "", "", ""),
            ("numbered-phase", work.id.lower(), "Set up the panel", f"List {separate.number}", "", work.id),
            ("record-separator-in-merge-body", "panel", "Set up the panel", "",
             f"List {work.number}\n\nReview notes\x1eend", work.id),
        ):
            with self.subTest(source=case):
                base = self.git("rev-parse", "HEAD")
                setup = commit(phase_message, base)
                subject = f"checkpoint(panel): {case} {subject_note}".rstrip()
                checkpoint = commit(pictured_review_lines(
                    f"{subject}\n\nChange-Review: {case} | Read | Ready\nChange-Review-Covers: {setup}"), setup)
                merge = commit(f"Merge {case} {merge_note}".rstrip(), base, checkpoint)
                self.record_unit_commit(checkpoint, case)
                history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
                event = cast(dict[str, object], json.loads(history.read_text()))
                event["phase_id"] = phase
                _ = history.write_text(json.dumps(event) + "\n")
                _ = self.git("merge", "--ff-only", merge)
                _ = self.git("push", "origin", "integration")
                self.promote()
                code, _, warning = self.ready()
                self.assertEqual((code, warning), (0, ""))
                rows = change_review.pending(self.listing)
                row = next(row for row in reversed(rows) if row["Change"] == case)
                if case == "conflicting-trailers":
                    # List 2467 rule 1: the line goes on neither item that the setup commit names, so each
                    # of the two items gets a text entry.
                    entry_items = {entry[change_review.ITEM] for entry in rows[rows.index(row) + 1:]}
                    self.assertEqual(entry_items, {work.id, separate.id})
                item = list_records.load(KEEPER_ID, row[change_review.ITEM])
                key = f"top/{row['#']}"
                if expected:
                    self.assertEqual(item.id, expected)
                    self.assertIn(key, item.reviews)
                else:
                    self.assertNotIn(item.id, (work.id, separate.id))
                    self.assertEqual(item.reviews, (key,))

    def test_fast_track_reasons_route_each_published_change_to_its_work_item(self) -> None:
        first = the_list.add(KEEPER_ID, "First request", owner=self.unit.id, source="test", changes={})
        second = the_list.add(KEEPER_ID, "Second request", owner=self.unit.id, source="test", changes={})
        cases = (
            ("colon", f"List item {first.number}: a change", False),
            ("rows", f"List {first.number} rows: a change", False),
            ("parentheses", f"List {first.number} (follow-up)", False),
            ("part", f"List {first.number} part 2: a change", False),
            ("range", f"Items {first.number}-{second.number}: changes", True),
            ("list", f"List {first.number}, {second.number}: changes", True),
            ("two-references", f"List {first.number} (panel) and List {second.number} (toolbar)", True),
            ("nested-reference", f"List {first.number} (with List {second.number}): repair", True),
            ("bare-item-id", f"List {first.number} (panel) and {second.id}: repair", True),
            ("bare-number", f"List {first.number} (panel), {second.number}: repair", True),
            ("number-with-note", f"List {first.number} and {second.number} (toolbar): repair", True),
            ("number-with-part", f"List {first.number} (panel), {second.number} part 2: repair", True),
            ("item-in-note", f"List {first.number} (panel: see {second.id}): repair", True),
            ("en-dash-range", f"Items {first.number}–{second.number}: repair", True),
            ("button-count", f"List {first.number} (panel) and 4 buttons: repair", False),
            ("alternative-counts", f"List {first.number} and 4 or 5 buttons: repair", False),
            ("row-count", f"List {first.number} and 4 rows: repair", False),
            ("item-with-rows", f"List {first.number} and {second.id} rows: repair", True),
            ("repeated-item", f"List {first.number} (see {first.id}): repair", False),
            ("amendment-numbers", f"List item {first.number} part 3 amendment to addition 10 (nate_style 9519358): repair",
             False),
            ("spaced-dash", f"List {first.number} - 3 tests fixed", False),
            ("description-without-colon", f"List {first.number} moves items 4 and 5", False),
            ("lowercase-in-description", f"List {first.number} follow-up for l2 cache", False),
            ("description-with-colon", f"List {first.number} moves items 4 and 5: repair", False),
            ("lowercase-in-note", f"List {first.number} (see {second.id.lower()} cache): repair", False),
            ("descending-range", f"Items {second.number}-{first.number}: repair", False),
            ("slash-separator", f"List {first.number} / {second.number}: repair", True),
            ("or-separator", f"List {first.number} or {second.number}: repair", True),
            ("plus-separator", f"List {first.number} + {second.number}: repair", True),
            ("quantity-or-more", f"List {first.number} and 4 or more buttons", False),
        )
        # Check the absence of a warning before any other reason can produce one.
        no_warning = ("description-reference", f"Repair: compare with List {first.number}", False)
        reason_items = cast(Callable[[str], change_review.FastTrackReferences],
                            getattr(change_review, "_fast_track_reason_items"))
        with_defaults = cast(Callable[[Visible, str, change_review.CheckpointWorkItem], Visible],
                             getattr(change_review, "_with_work_defaults"))
        published = {"colon", "list", "range", "descending-range"}
        unnamed = change_review.NoWorkListItem.UNNAMED
        first_item = change_review.WorkListItem(first.id)
        for case, reason, several in cases:
            if case in published:
                continue
            with self.subTest(reason=reason):
                references = ((f"{first.id}–{second.id}",) if case == "en-dash-range" else
                              (first.id, second.id) if several else (first.id,))
                self.assertEqual(reason_items(reason), references)
                self.assertEqual(change_review.fast_track_work_item(reason), unnamed if several else first_item)
                message = f"fast-track(new): {reason}\n\nFast-Track: new"
                default = with_defaults(Visible(f"{case} default", "Read", "Ready"), message, unnamed)
                self.assertEqual(default.work_item, unnamed)
                self.assertEqual(default.fallback_items, () if several else (first_item,))
                self.assertEqual(default.reason_items, references if several else ())
                if several:
                    for suffix, item in (("first", first), ("second", second)):
                        named = Visible(f"{case} {suffix}", "Read", "Ready", work_item=change_review.WorkListItem(item.id))
                        routed = with_defaults(named, message, unnamed)
                        self.assertEqual(routed.work_item, named.work_item)

        for group in ((no_warning,), tuple(row for row in cases if row[0] in published)):
            for case, reason, several in group:
                lines = f"Change-Review: {case} default | Read | Ready"
                if several:
                    lines += (f"\nChange-Review: {case} first | Read | Ready | item {first.id}"
                              f"\nChange-Review: {case} second | Read | Ready | item {second.id}")
                _ = self.git("checkout", "-b", case)
                _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines(
                    f"fast-track(new): {reason}\n\nFast-Track: new\n{lines}"))
                _ = self.git("checkout", "integration")
                _ = self.git("merge", "--no-ff", case, "-m", f"Merge {case} into integration")
            _ = self.git("push", "origin", "integration")
            self.promote()
            code, output, warning = self.ready()
            self.assertEqual(code, 0, warning)
            rows = change_review.pending(self.listing)
            for case, reason, several in group:
                with self.subTest(reason=reason):
                    default = next(row for row in rows if row["Change"] == f"{case} default")
                    if several:
                        for suffix, item in (("first", first), ("second", second)):
                            row = next(row for row in rows if row["Change"] == f"{case} {suffix}")
                            self.assertEqual(row[change_review.ITEM], item.id)
                            self.assertIn(f"top/{row['#']}", list_records.load(KEEPER_ID, item.id).reviews)
                        saved = list_records.load(KEEPER_ID, default[change_review.ITEM])
                        self.assertNotIn(saved.id, (first.id, second.id))
                        key = f"top/{default['#']}"
                        self.assertEqual(saved.reviews, (key,))
                        self.assertTrue(any(all(part in line for part in (key, first.id, second.id))
                                            for line in (output + warning).splitlines()), output + warning)
                    elif case == "description-reference":
                        saved = list_records.load(KEEPER_ID, default[change_review.ITEM])
                        self.assertNotIn(saved.id, (first.id, second.id))
                        self.assertEqual(saved.reviews, (f"top/{default['#']}",))
                        self.assertNotIn("the fast-track reason names", output + warning)
                    elif case == "descending-range":
                        saved = list_records.load(KEEPER_ID, default[change_review.ITEM])
                        self.assertNotIn(saved.id, (first.id, second.id))
                        self.assertEqual(saved.reviews, (f"top/{default['#']}",))
                        self.assertIn(f"invalid range {second.number}-{first.number}", output + warning)
                    else:
                        self.assertEqual(default[change_review.ITEM], first.id)
                        self.assertIn(f"top/{default['#']}", list_records.load(KEEPER_ID, first.id).reviews)

    def test_the_list_and_studio_show_all_three_changes_to_one_item(self) -> None:
        work = the_list.add(KEEPER_ID, "Work on the panel", owner=self.unit.id, source="test", changes={})
        titles = ("Show the panel", "Move the panel", "Resize the panel")
        _ = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: {titles[0]} | Read | Ready",
                              branch="first-change")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        first = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(first.reviews, ("top/C1",))

        _ = self.merge_change(f"Change-Review: {titles[1]} | Read | Ready | item {work.id}\n"
                              + f"Change-Review: {titles[2]} | Read | Ready",
                              branch="more-changes")
        checkpoint = self.git("rev-parse", "HEAD^2")
        history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
        event = cast(dict[str, object], json.loads(history.read_text()))
        event["phase_id"] = work.id + "more"
        _ = history.write_text(json.dumps(event) + "\n")
        self.promote()
        code, _, warning = self.ready()
        self.assertEqual((code, warning), (0, ""))

        items = the_list.records(KEEPER_ID, include_closed=True)
        self.assertEqual([item.id for item in items], [work.id])
        saved, = items
        self.assertEqual((saved.id, saved.reviews), (work.id, ("top/C1", "top/C2", "top/C3")))
        root = self.root / "links"
        detail = list_page.render_item_detail(root, list_page.ListRecord(KEEPER_ID, saved),
                                              status=change_page.DeliveryStatus(root), review_records={}).decode()
        self.assertIn("Changes · 0 of 3 closed", detail)
        for key, title in zip(saved.reviews, titles, strict=True):
            self.assertIn(f'data-studio-change="{key}"', detail)
            self.assertIn(title, detail)

    def test_list_ready_saves_both_rows_when_the_second_item_fails(self) -> None:
        create = the_list.add_change_item

        def add(title: str, *, owner: staff.StaffId, review_key: str, source: str,
                requester: staff.StaffId) -> str:
            self.assertEqual([row["Item"] for row in change_review.pending(self.listing)], ["", ""])
            if review_key == "top/C2":
                raise OSError("The List write failed.")
            return create(title, owner=owner, review_key=review_key, source=source, requester=requester)

        _ = self.merge_change("Change-Review: First | Read | First result\nChange-Review: Second | Read | Second result")
        self.promote()
        with mock.patch.object(the_list, "add_change_item", side_effect=add):
            code, _, warning = self.ready()
        self.assertEqual(code, 0, warning)
        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Change"], row["Item"]) for row in rows], [("First", "L1"), ("Second", "")])
        self.assertEqual(len(warning.splitlines()), 1)
        self.assertIn("top/C2: Item stays empty.", warning)

        unreadable = list_records.folder(KEEPER_ID) / "L900.md"
        _ = unreadable.write_text("This List item has no frontmatter.\n")
        before = self.listing.read_bytes()
        code, output, warning = self.ready()
        self.assertEqual((code, output), (0, ""))
        self.assertIn("L900", warning)
        self.assertEqual(self.listing.read_bytes(), before)
        self.assertEqual(self.ready(), (0, "", ""))

        unreadable.unlink()
        self.assertEqual(self.ready(), (0, "", ""))
        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Change"], row["Item"]) for row in rows], [("First", "L1"), ("Second", "L2")])
        self.assertEqual(list_records.load(KEEPER_ID, "L2").reviews, ("top/C2",))

    def test_list_ready_recovers_a_review_write_failure(self) -> None:
        replace_path = os.replace
        work = the_list.add(KEEPER_ID, "Work on the panel", owner=self.unit.id, source="test", changes={})
        work_path = list_records.folder(KEEPER_ID) / f"{work.id}.md"
        for failure in ("kill", "write error", "intervening List edit", "failed Review restore", "changed phase item"):
            with self.subTest(failure=failure):
                changed_phase = failure == "changed phase item"
                first_item = (the_list.add(KEEPER_ID, "Earlier phase work", owner=self.unit.id, source="test", changes={})
                              if changed_phase else work)
                trailer = "" if changed_phase else f"Change-Review-Item: {work.id}\n"
                _ = self.merge_change(trailer
                                      + f"Change-Review: First for {failure} | Read | Ready\n"
                                      + f"Change-Review: Second for {failure} | Read | Ready",
                                      branch=failure.replace(" ", "-"))
                checkpoint = self.git("rev-parse", "HEAD^2")
                history = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs" / f"{checkpoint}.jsonl"
                event = cast(dict[str, object], json.loads(history.read_text()))
                if changed_phase:
                    event["phase_id"] = first_item.id
                    _ = history.write_text(json.dumps(event) + "\n")
                self.promote()
                before = work_path.read_bytes()
                prior = list_records.load(KEEPER_ID, work.id).reviews
                review_sync_failed = False
                other_words = "Keep the other edit."

                def interrupt_review_sync(folder: Path) -> None:
                    nonlocal review_sync_failed
                    if folder == self.listing.parent and failure == "failed Review restore" and not review_sync_failed:
                        if any(f"for {failure} |" in line and f"| {work.id} |" in line
                               for line in self.listing.read_text().splitlines()):
                            review_sync_failed = True
                            raise OSError("The Review sync failed.")
                    sync_folder(folder)

                def interrupt_review_write(source: str | Path, target: str | Path, **options: int) -> None:
                    if Path(target) == self.listing:
                        if review_sync_failed:
                            raise OSError("The Review restore failed.")
                        if any(f"for {failure} |" in line and f"| {first_item.id} |" in line
                               for line in Path(source).read_text().splitlines()):
                            if failure == "kill":
                                os.kill(os.getpid(), signal.SIGKILL)
                            if failure == "intervening List edit":
                                edited = work_path.read_text().replace(work.title, other_words, 1)
                                _ = work_path.write_text(edited)
                            if failure != "failed Review restore":
                                raise OSError("The Review write failed.")
                    replace_path(source, target, **options)

                if failure == "kill":
                    environment = dict(os.environ)

                    def ready_child() -> int:
                        with (mock.patch.dict(os.environ, environment, clear=True),
                              mock.patch.object(os, "replace", side_effect=interrupt_review_write)):
                            code, output, warning = self.ready()
                        print(output + warning)
                        return code

                    with ForkChildren() as children:
                        result = children.start(ready_child).result()
                    self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)
                elif failure in ("write error", "changed phase item"):
                    with mock.patch.object(os, "replace", side_effect=interrupt_review_write):
                        _, output, warning = self.ready()
                    self.assertIn("The Review write failed.", output + warning)
                    with self.subTest(check="rollback"):
                        self.assertEqual(work_path.read_bytes(), before)
                    if changed_phase:
                        pending = [row for row in change_review.pending(self.listing)
                                   if row["Change"].endswith(f"for {failure}")]
                        self.assertEqual([(row["Change"], row[change_review.ITEM]) for row in pending],
                                         [(f"First for {failure}", ""), (f"Second for {failure}", "")])
                        event["phase_id"] = work.id
                        _ = history.write_text(json.dumps(event) + "\n")
                elif failure == "intervening List edit":
                    with mock.patch.object(os, "replace", side_effect=interrupt_review_write):
                        _, output, warning = self.ready()
                    self.assertIn("The Review write failed.", output + warning)
                    saved = list_records.load(KEEPER_ID, work.id)
                    self.assertEqual(saved.title, other_words)
                    with self.subTest(check="rollback"):
                        self.assertEqual(saved.reviews, prior)
                else:
                    with (mock.patch.object(os, "replace", side_effect=interrupt_review_write),
                          mock.patch.object(change_review, "sync_folder", side_effect=interrupt_review_sync)):
                        _, output, warning = self.ready()
                    self.assertIn("The Review sync failed.", output + warning)
                    self.assertIn("The Review restore failed.", output + warning)

                code, _, warning = self.ready()
                self.assertEqual((code, warning), (0, ""))
                rows = [row for row in change_review.pending(self.listing) if row["Change"].endswith(f"for {failure}")]
                self.assertEqual([(row["Change"], row[change_review.ITEM]) for row in rows],
                                 [(f"First for {failure}", work.id), (f"Second for {failure}", work.id)])
                saved = list_records.load(KEEPER_ID, work.id)
                self.assertEqual(saved.reviews, (*prior, *(f"top/{row['#']}" for row in rows)))
                if failure == "intervening List edit":
                    self.assertEqual(saved.title, other_words)
                if changed_phase:
                    self.assertEqual(list_records.load(KEEPER_ID, first_item.id).reviews, ())
                after = self.listing.read_bytes(), work_path.read_bytes()
                self.assertEqual(self.ready(), (0, "", ""))
                self.assertEqual((self.listing.read_bytes(), work_path.read_bytes()), after)

    def test_list_ready_and_live_keep_images_and_report_a_missing_image(self) -> None:
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        merged = self.merge_change(f"Change-Review: First | Read | First result | image {identity}\n"
            + f"Change-Review: Held | Read | Later result | after restart | image {identity}\n"
            + "Change-Review: Missing | Read | Missing result | image abcdef012345")
        self.promote()
        code, output, errors = self.ready()
        self.assertEqual(code, 0)
        self.assertIn("image abcdef012345 is unavailable", errors)
        self.assertEqual(output.count("| C"), 1)
        self.assertEqual([row[change_review.IMAGE] for row in change_review.pending(self.listing)], [identity])
        self.assertEqual(self.live(merged)[0], 0)
        self.assertEqual(change_review.pending(self.listing)[-1][change_review.IMAGE], identity)

    def test_a_scan_reads_again_only_a_merge_whose_rows_are_not_all_written(self) -> None:
        """List 2607: a merge with every row written is not read again; a change that waits for its image is.

        List 2467: the second scan does not report the refused image again.
        """
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        work = the_list.add(KEEPER_ID, "Work on the panel", owner=self.unit.id, source="test", changes={})
        done = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: Done | Read | Done result | image {identity}",
                                 branch="done-branch")
        waits = self.merge_change("Change-Review: Waits | Read | Waits result | image abcdef012345", branch="waits-branch")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        with mock.patch.object(change_review, "merge_commits", wraps=change_review.merge_commits) as read:
            code, output, errors = self.ready()
        self.assertEqual(code, 0)
        self.assertNotIn("| C", output)
        self.assertNotIn("image abcdef012345 is unavailable", errors)
        merges = {cast(str, call.args[1]) for call in read.call_args_list}
        self.assertIn(waits, merges)
        self.assertNotIn(done, merges)

    def test_a_refused_image_is_reported_once_and_its_row_comes_when_the_image_does(self) -> None:
        """List 2467: a scan reports a refused image one time; a later scan writes the row when the image is back."""
        merged = self.merge_change("Change-Review: Waits | Read | Waits result | image abcdef012345")
        self.promote()
        code, output, errors = self.ready()
        self.assertEqual(code, 0)
        self.assertNotIn("| C", output)
        self.assertEqual(errors.count("image abcdef012345 is unavailable"), 1)
        code, output, errors = self.ready()
        self.assertEqual((code, output), (0, ""))
        self.assertNotIn("image abcdef012345 is unavailable", errors)
        found = image_store.change_image

        def restored(root: Path, identity: str) -> str:
            return "/changes/abcdef012345/shot.png" if identity == "abcdef012345" else found(root, identity)

        with mock.patch.object(image_store, "change_image", side_effect=restored):
            code, output, _ = self.ready()
        self.assertEqual(code, 0)
        self.assertEqual(output.count("| C"), 1)
        self.assertEqual([(row["Change"], row[change_review.IMAGE]) for row in change_review.pending(self.listing)],
                         [("Waits", "abcdef012345")])
        self.assertIn(merged[:7], change_review.pending(self.listing)[0]["Merged"])

    def test_two_stopped_scans_then_a_short_scan_add_each_change_one_time(self) -> None:
        """List 2607: a scan that stops at its limit keeps its place; the next scan goes on from the next merge."""
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        names = ("Oldest", "Middle", "Newest")
        for name in names:
            _ = self.merge_change(f"Change-Review: {name} | Read | {name} result | image {identity}",
                                  branch=f"{name.lower()}-branch")
        self.promote()

        def changes() -> list[str]:
            return [row["Change"] for row in change_review.pending(self.listing)]

        limits: list[change_review.ScanLimit] = []
        for added, over in ((["Oldest"], [False, True, True]), (["Oldest", "Middle"], [False, True])):
            limit = change_review.ScanLimit(0.0)
            with mock.patch.object(change_review.ScanLimit, "over", side_effect=over):
                _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
            self.assertEqual(changes(), added)
            limits.append(limit)
        self.assertEqual([(limit.read, limit.recorded, limit.left) for limit in limits], [(1, 1, 2), (1, 1, 1)])
        last = change_review.ScanLimit(float("inf"))
        _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=last)
        self.assertEqual(changes(), list(names))
        self.assertEqual((last.read, last.left), (1, 0))

    def test_a_stopped_scan_still_reads_the_merges_of_its_run(self) -> None:
        """astra P1-2 (List 2467): older merges use up the limit; the merge of this run gets its row in this run."""
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        merges = [self.merge_change(f"Change-Review: {name} | Read | {name} result | image {identity}",
                                    branch=f"{name.lower()}-branch") for name in ("Oldest", "Middle", "Newest")]
        self.promote()
        limit = change_review.ScanLimit(0.0, frozenset({merges[-1]}))
        _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Newest"])
        self.assertEqual((limit.read, limit.left), (1, 2))

    def test_an_unreadable_list_leaves_a_merge_of_the_run_incomplete(self) -> None:
        """List 2467 rule 1: the pair check cannot read the List, so the merge of this run is not finished."""
        merged = self.merge_change("Change-Review: Panel | Read | Panel result")
        work = the_list.add(KEEPER_ID, "Panel", owner=self.unit.id, source="test", changes={})
        text_merge = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: none — panel internals",
                                       branch="internals")
        self.promote()
        list_records.folder(KEEPER_ID).mkdir(parents=True, exist_ok=True)
        _ = (list_records.folder(KEEPER_ID) / "L900.md").write_text("This List item has no frontmatter.\n")
        limit = change_review.ScanLimit(float("inf"), frozenset({merged}))
        _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
        self.assertTrue(any("cannot read the List to check entries" in problem for problem in limit.incomplete),
                        limit.incomplete)

        (list_records.folder(KEEPER_ID) / "L900.md").unlink()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Item"] for row in change_review.pending(self.listing) if text_merge[:8] in row["Merged"]],
                         [work.id])

    def test_a_scan_reads_the_merges_of_its_run_before_older_merges(self) -> None:
        """List 2607 (morty): the limit can cut only older work, so the first read goes to the merge of this run."""
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        merges = [self.merge_change(f"Change-Review: {name} | Read | {name} result | image {identity}",
                                    branch=f"{name.lower()}-branch") for name in ("Oldest", "Middle", "Newest")]
        self.promote()
        limit = change_review.ScanLimit(0.0, frozenset({merges[-1]}))
        with mock.patch.object(change_review.ScanLimit, "over", side_effect=[False, True, True]):
            _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Newest"])
        self.assertEqual((limit.read, limit.left), (1, 2))

    def test_a_scan_commits_and_records_the_merges_of_its_run_before_older_merges(self) -> None:
        """List 2607 harden (sdlc 12-11): a kill after this point keeps the merges of this run; older merges follow."""
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"fixture image")
        identity = image_store.register_change(shot)
        names = ("Oldest", "Middle", "Newest")
        merges = [self.merge_change(f"Change-Review: {name} | Read | {name} result | image {identity}",
                                    branch=f"{name.lower()}-branch") for name in names]
        self.promote()
        seen: list[tuple[list[str], int]] = []
        limit = change_review.ScanLimit(float("inf"), frozenset({merges[-1]}))
        limit.published = lambda: seen.append(([row["Change"] for row in change_review.pending(self.listing)],
                                                limit.recorded))
        _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
        self.assertEqual(seen, [(["Newest"], 1)])
        self.assertEqual(sorted(row["Change"] for row in change_review.pending(self.listing)), sorted(names))
        self.assertEqual((limit.read, limit.recorded, limit.left), (3, 3, 0))

    def test_list_ready_and_live_copy_images_page_ids_without_removing_the_sources(self) -> None:
        images = self.root / "links" / image_store.IMAGES_FOLDER
        single = self.root / "single.png"
        before = self.root / "before.png"
        after = self.root / "after.png"
        for path, content in ((single, b"single image"), (before, b"before image"), (after, b"after image")):
            _ = path.write_bytes(content)
        first = image_store.register_file(single, images, "One image")
        pair = image_store.register_file(after, images, "A pair", before=before)
        merged = self.merge_change(f"Change-Review: First | Read | First result | image {first['id']}\n"
            + f"Change-Review: Held | Read | Later result | after restart | image {pair['id']}")
        self.promote()
        code, output, errors = self.ready()
        self.assertEqual((code, errors), (0, ""))
        self.assertNotIn("no image", output)
        self.assertEqual(len(change_review.pending(self.listing)), 1)
        code, output, errors = self.live(merged)
        self.assertEqual((code, errors), (0, ""))
        self.assertNotIn("no image", output)
        rows = change_review.pending(self.listing)
        self.assertEqual(len(rows), 2)
        for row, source, expected in zip(rows, (first, pair), (single, after), strict=True):
            with self.subTest(row=row["#"]):
                identity = row[change_review.IMAGE]
                self.assertNotEqual(identity, source["id"])
                self.assertTrue(image_store.change_image(self.root / "links", identity))
                folder = self.root / "links" / image_store.CHANGE_FOLDER / identity
                record = image_store.read_record(folder)
                self.assertEqual((folder / record["file"]).read_bytes(), expected.read_bytes())
                original = images / source["id"]
                self.assertEqual(image_store.read_record(original), source)
                self.assertEqual((original / source["file"]).read_bytes(), expected.read_bytes())
        assert "before" in pair
        self.assertEqual((images / pair["id"] / pair["before"]).read_bytes(), before.read_bytes())

    def test_a_manual_table_row_covers_the_text_entry_for_its_item_and_merge(self) -> None:
        work = the_list.add(KEEPER_ID, "Panel", owner=self.unit.id, source="test", changes={})
        merged = self.merge_change(f"Change-Review-Item: {work.id}\nChange-Review: none — panel internals")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        image = fixture_image()
        code, _, error = run("add", "--production", "top", "--repo", str(self.repo), "--merged", merged,
                             "--change", "No visible change: Panel internals.", "--check", "Read", "--see", "Ready",
                             "--item", work.id, "--image", image)
        self.assertEqual(code, 0, error)
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)],
                         ["No visible change: Panel internals."])

        with self.subTest(row="withdrawn from the item"):
            self.assertTrue(change_review.withdraw_row(self.listing, "C1", "Wrong panel", datetime.now(UTC),
                                                       self.doc, off_item=True))
            _ = self.merge_change(f"Change-Review: New panel | Read | Open | image {image}", branch="new-panel")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["New panel"])

        with self.subTest(row="joined add requests"):
            joined = fixture_image()
            code, _, error = run("add", "--production", "top", "--repo", str(self.repo), "--merged", merged,
                                 "--change", "Window", "--check", "Read", "--see", "Open",
                                 "--item", work.id, "--image", joined)
            self.assertEqual(code, 0, error)
            request = next(row["Add request"] for row in change_review.pending(self.listing) if row["Change"] == "Window")
            _ = self.listing.write_text(self.listing.read_text().replace(request, "a" * 32 + ", " + request))
            _ = self.merge_change(f"Change-Review: Frame | Read | Blue | image {joined}", branch="frame")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            self.assertNotIn("Frame", [row["Change"] for row in change_review.pending(self.listing)])

    def test_a_manual_picture_on_an_item_covers_other_merges_only_on_its_list(self) -> None:
        list_settings.write_routes(list_records.folder(KEEPER_ID), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        work = the_list.add(KEEPER_ID, "Panel", owner=self.unit.id, source="test", changes={})
        other = the_list.add(KEEPER_ID, "Title", owner=self.unit.id, source="test", changes={})
        image, separate = fixture_image(), fixture_image()
        earlier = self.merge_change("Change-Review: none — setup", branch="setup")
        self.promote()
        _ = self.git("fetch", "origin", "main")
        code, _, error = run("add", "--production", "top", "--repo", str(self.repo), "--merged", earlier,
                             "--change", "Panel", "--check", "Read", "--see", "Ready", "--item", work.id, "--image", image)
        self.assertEqual(code, 0, error)
        _ = self.merge_change(f"Change-Review-Item: {other.id}\n"
                              + f"Change-Review: Title | Read | Left | image {image}\n"
                              + f"Change-Review: Border | Read | Right | image {image}")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Panel"])
        limit = change_review.ScanLimit(float("inf"))
        _ = change_review.list_ready_rows(self.repo, self.doc, "integration", limit=limit)
        self.assertEqual(limit.read, 0)

        with self.subTest(picture="No manual row"):
            _ = self.merge_change(f"Change-Review-Item: {other.id}\n"
                                  + f"Change-Review: Size | Read | Large | image {separate}\n"
                                  + f"Change-Review: Color | Read | Red | image {separate}", branch="colors")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            self.assertCountEqual([row["Change"] for row in change_review.pending(self.listing)], ["Panel", "Size", "Color"])

    def test_list_ready_covers_a_line_whose_images_page_picture_is_approved(self) -> None:
        images = self.root / "links" / image_store.IMAGES_FOLDER
        saved = datetime(2026, 11, 20, 17, tzinfo=UTC).timestamp()
        identities: dict[str, str] = {}
        for name, answer in (("approved", image_store.APPROVED_ANSWER), ("held", image_store.APPROVED_ANSWER),
                             ("feedback", "your image is not approved. The feedback follows.")):
            shot = self.root / f"{name}.png"
            _ = shot.write_bytes(f"{name} image".encode())
            record = image_store.register_file(shot, images, name)
            answers = image_store.new_answers(record)
            answers["attempts"] = {"review:1": {"message": f"{image_store.ANSWER_PREFIX}{answer}\nWords.",
                                                "answered": [], "recipients": ["unit"], "confirmed": ["unit"]}}
            image_store.write_answers(images, answers)
            shutil.rmtree(images / record["id"])
            os.utime(images / f".review-link-image-answers-{record['id']}.json", (saved, saved))
            identities[name] = record["id"]
        _ = self.merge_change(f"Change-Review: Approved | Read | Result | image {identities['approved']}\n"
            + f"Change-Review: Held | Read | Later | after restart | image {identities['held']}\n"
            + f"Change-Review: Feedback | Read | Result | image {identities['feedback']}")
        self.promote()
        code, output, errors = self.ready()
        self.assertEqual(code, 0)
        for name in ("approved", "held"):
            self.assertIn(f"covered: image {identities[name]} approved 2026-11-20", output)
        self.assertIn(f"image {identities['feedback']} is unavailable", errors)
        self.assertEqual(change_review.pending(self.listing), [])

    def test_list_ready_covers_a_checkpoint_that_the_merge_of_an_edited_row_brought(self) -> None:
        _ = self.listing.write_text("""## To review

| # | Change | Merged | Review log | How to check | Notes |
| --- | --- | --- | --- | --- | --- |
""", encoding="utf-8")
        _ = self.git("checkout", "-b", "unit-a")
        _ = self.git("commit", "--allow-empty", "-m",
                     pictured_review_lines("checkpoint(unit-a): change\n\nChange-Review: First words | Read | Result"))
        self.record_unit_commit(self.git("rev-parse", "HEAD"), "unit-a")
        _ = self.git("checkout", "-b", "other", "integration")
        _ = self.git("merge", "--no-ff", "unit-a", "-m", "Merge unit-a into other")
        brought = self.git("rev-parse", "HEAD")
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", "unit-a", "-m", "Merge unit-a into integration")
        _ = self.git("merge", "--no-ff", "other", "-m", "Merge other into integration")
        _ = self.git("push", "origin", "integration")
        self.promote()
        with self.listing.open("a", encoding="utf-8") as listing:
            _ = listing.write(f"| C1 | Edited words | 2026-11-13 · {brought[:8]} | | Read | |\n")
        code, _, errors = self.ready()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Edited words"])

    def test_a_separate_promotion_makes_the_source_clone_add_each_row_once(self) -> None:
        merged = self.merge_change("Change-Review: First | Read | First result\n"
                                   + "Change-Review: Second | Read | Second result")
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_bytes(), before)
        self.assertNotEqual(self.git("rev-parse", "origin/main"), merged)
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        rows = change_review.pending(self.listing)[-2:]
        self.assertEqual([row["Change"] for row in rows], ["First", "Second"])
        self.assertEqual([row["Merged"].split(" · ")[1] for row in rows], [merged[:8], merged[:8]])
        self.assertEqual([row["Producer"] for row in rows], [self.unit.id, self.unit.id])
        written = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_bytes(), written)

        with self.subTest(merge_branch="local-merge-gate"):
            local = self.branch_unit("local", "local", "local-unit", "local.md")
            _ = self.merge_change("Change-Review: Local | Read | Local result", branch="local-unit")
            checkpoint = self.git("rev-parse", "HEAD^2")
            _ = self.git("commit", "--amend", "-m", f"Merge commit '{checkpoint}' into local-merge-gate")
            merged = self.git("rev-parse", "HEAD")
            _ = self.git("push", "--force", "origin", "integration")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            rows = change_review.pending(self.listing)[-3:]
            self.assertEqual([row["Change"] for row in rows], ["First", "Second", "Local"])
            self.assertEqual(rows[-1]["Merged"].split(" · ")[1], merged[:8])
            self.assertEqual(rows[-1]["Producer"], local.id)

        with self.subTest(subject="queue(7): queued change", identity="run record"):
            other_doc = self.root / "other.md"
            _ = other_doc.write_text("# Other\n")
            queued = recorded_unit("other", "queued", self.root / "queued", other_doc)
            _ = self.git("checkout", "-b", "queued-change")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("queue(7): queued change\n\nChange-Review: Queued | Read | Queue result"))
            checkpoint = self.git("rev-parse", "HEAD")
            history = self.root / "history/runs/queued.jsonl"
            history.parent.mkdir(parents=True, exist_ok=True)
            _ = history.write_text(json.dumps({"schema_version": 1, "event_type": "checkpoint",
                "checkpoint_commit": checkpoint, "owner_staff_id": queued.id,
                "working_dir": str(self.root / "queued"), "timestamp_epoch": 1}) + "\n")
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", "queued-change", "-m", "Merge delivery")
            _ = self.git("push", "origin", "integration")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            row = change_review.pending(self.listing)[-1]
            self.assertEqual(row["Change"], "Queued")
            self.assertEqual(row["Producer"], queued.id)
            assert isinstance(queued.parent, staff.ReportsTo)
            self.assertEqual(row["Production"], queued.parent.id)
            written = self.listing.read_bytes()
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual(self.listing.read_bytes(), written)

        with self.subTest(identity="recorded during publication"):
            _ = self.git("checkout", "-b", "queued-again")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("queue(7): another change\n\nChange-Review: Queued again | Read | Queue result"))
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", "queued-again", "-m", "Merge old-branch into integration")
            merged = self.git("rev-parse", "HEAD")
            _ = self.git("push", "origin", "integration")
            self.promote()
            change_review.record_merge_producer(change_review.KnownMergeProducer(merged, queued.id))
            before = self.listing.read_bytes()
            _ = change_review.list_ready(self.repo, self.doc, "integration",
                known_producer=change_review.KnownMergeProducer(merged, queued.id))
            self.assertEqual(list((self.root / "history/review_producers").glob("*.json")), [])
            _ = self.listing.write_bytes(before)
            self.assertEqual(self.ready()[0], 0)
            row = change_review.pending(self.listing)[-1]
            self.assertEqual(row["Change"], "Queued again")
            self.assertEqual(row["Producer"], queued.id)
            self.assertEqual(row["Production"], queued.parent.id)

        with self.subTest(history="partial last line"):
            partial = self.root / "history/runs/partial.jsonl"
            _ = partial.write_text('{"schema_version": 1, "event_type": "checkpoint",')
            before = self.listing.read_bytes()
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual(self.listing.read_bytes(), before)

        for owner_record in ("fixed", "legacy-session", "inner-unrecorded"):
            with self.subTest(owner_record=owner_record, checkpoint="repair after the visible checkpoint"):
                branch = f"repair-{owner_record}"
                _ = self.git("checkout", "-b", branch)
                _ = self.git("commit", "--allow-empty", "-m",
                             pictured_review_lines(f"checkpoint(unrelated-slug): visible change\n\nChange-Review: {branch} | Read | Proof"))
                if owner_record == "inner-unrecorded":
                    _ = self.git("checkout", "-b", f"side-{branch}")
                    _ = self.git("commit", "--allow-empty", "-m",
                                 pictured_review_lines(f"checkpoint(other): visible change\n\nChange-Review: side-{branch} | Read | Other result"))
                    _ = self.git("checkout", branch)
                    _ = self.git("merge", "--no-ff", f"side-{branch}", "-m", "Merge another unit")
                _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines("fix: repair\n\nChange-Review: none — fixture repair"))

                tip = self.git("rev-parse", "HEAD")
                history = self.root / f"history/runs/{branch}.jsonl"
                owner = ({"main_agent": {"session_id": self.unit.current_session}} if owner_record == "legacy-session"
                         else {"owner_staff_id": self.unit.id})
                _ = history.write_text(json.dumps({"schema_version": 1, "event_type": "checkpoint",
                    "checkpoint_commit": tip, **owner}) + "\n")
                _ = self.git("checkout", "integration")
                _ = self.git("merge", "--no-ff", branch, "-m", "Merge delivery")
                _ = self.git("push", "origin", "integration")
                self.promote()
                self.assertEqual(self.ready()[0], 0)
                rows = change_review.pending(self.listing)
                row = (next(row for row in rows if row["Change"] == branch)
                       if owner_record == "inner-unrecorded" else rows[-1])
                self.assertEqual(row["Change"], branch)
                self.assertEqual(row["Producer"], "" if owner_record == "legacy-session" else self.unit.id)
                if owner_record == "inner-unrecorded":
                    row = next(row for row in rows if row["Change"] == f"side-{branch}")
                    self.assertEqual(row["Producer"], "")
                    self.assertEqual(row["Production"], unit_lookup.doc_owner(self.doc, staff.snapshot()).id)

        with self.subTest(destination="main"):
            _ = self.git("checkout", "-b", "direct")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("checkpoint(old-branch): direct\n\nChange-Review: Direct | Read | Ready"))
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", "direct", "-m", "Merge direct into integration")
            _ = self.git("push", "origin", "HEAD:main")
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)].count("Direct"), 1)
            written = self.listing.read_bytes()
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual(self.listing.read_bytes(), written)
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)].count("Direct"), 1)

    def test_a_second_scan_of_an_unregistered_unit_adds_no_row_or_staff_note(self) -> None:
        _ = self.merge_change("Change-Review: First | Read | First result\n"
                              + "Change-Review: Second | Read | Second result\n"
                              + "Change-Review: Restarted | Open | New service | after restart", branch="unregistered")
        self.promote()
        code, output, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        notes = [line for line in output.splitlines() if line.startswith("change review: no staff row")]
        self.assertEqual(notes, ["change review: no staff row for unit unregistered; Producer stays empty"])
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["First", "Second"])
        written = self.listing.read_bytes()
        code, output, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("change review: no staff row", output)
        self.assertEqual(self.listing.read_bytes(), written)

    def test_an_edited_change_row_covers_its_merge_on_the_next_scan(self) -> None:
        _ = self.merge_change("Change-Review: Original words | Read | Result")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        _ = change_review.edit_row(self.listing, "C1", Visible("Edited words", "Read", "Result"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C1"))
        written = self.listing.read_bytes()
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Edited words"])
        self.assertEqual(self.listing.read_bytes(), written)

    def test_an_edited_row_covers_only_its_units_checkpoint_in_a_shared_merge(self) -> None:
        other = self.branch_unit("other", "other-unit", "other-branch", "other-plan.md")
        _ = self.git("checkout", "-b", "old-branch")
        for branch, words in (("other-branch", "Other change"), ("old-branch", "Original words")):
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines(f"checkpoint({branch}): visible change\n\nChange-Review: {words} | Read | Result"))
            self.record_unit_commit(self.git("rev-parse", "HEAD"), branch)
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", "old-branch", "-m", "Merge both units into integration")
        merged = self.git("rev-parse", "HEAD")
        _ = self.git("push", "origin", "integration")
        self.promote()
        _ = change_review.append_rows(self.listing, pictured_changes([Visible("Edited words", "Read", "Result")]),
                                      date(2026, 11, 7), merged[:8], self.doc,
                                      producers=[self.unit.id], record=staff.snapshot())
        code, output, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("C2", output)
        self.assertEqual([(row["Change"], row["Producer"]) for row in change_review.pending(self.listing)],
                         [("Edited words", self.unit.id), ("Other change", other.id)])
        written = self.listing.read_bytes()
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual(self.listing.read_bytes(), written)

    def test_positional_pairing_orders_ready_and_held_changes_for_each_producer(self) -> None:
        other = staff.StaffId("other-producer")
        for second_step in ("restart", "deploy"):
            with self.subTest(second_step=second_step):
                changes = [pictured_publication(change_review.PublicationChange(item, change_review.UnresolvedSource(), producer, "checkpoint", ""))
                           for producer, item in (
                               (self.unit.id, Visible("First held", "Read", "Result", change_review.AfterStep("restart"))),
                               (other, Visible("Other held", "Read", "Result", change_review.AfterStep("deploy"))),
                               (self.unit.id, Visible("First ready", "Read", "Result")),
                               (self.unit.id, Visible("Second ready", "Read", "Result")),
                               (self.unit.id, Visible("Second held", "Read", "Result", change_review.AfterStep(second_step))),
                           )]
                self.listing.unlink(missing_ok=True)
                edited = [Visible(f"Edited words {index}", "Read", "Result") for index in range(4)]
                record = staff.snapshot()
                _ = change_review.append_rows(self.listing, pictured_changes(edited), date(2026, 11, 7), "abcdef12", self.doc,
                                              producers=[other, self.unit.id, self.unit.id, self.unit.id], record=record)
                _ = change_review.append_rows(self.listing, pictured_changes(changes), date(2026, 11, 7), "abcdef123456", self.doc,
                                              record=record, repo=self.repo, merge_changes=changes)
                expected = ["Second held"] if second_step == "restart" else ["First held", "Second held"]
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)],
                                 [item.change for item in edited] + expected)

    def test_positional_pairing_requires_known_producers_but_text_matching_does_not(self) -> None:
        for producer, row_producer in ((self.unit.id, ""), (change_review.UnknownProducer(), self.unit.id),
                                      (change_review.UnknownProducer(), "")):
            with self.subTest(producer=producer, row_producer=row_producer):
                change = pictured_publication(change_review.PublicationChange(Visible("Original words", "Read", "Result"),
                    change_review.UnresolvedSource(), producer, "checkpoint", ""))
                self.listing.unlink(missing_ok=True)
                record = staff.snapshot()
                _ = change_review.append_rows(self.listing, pictured_changes([Visible("Edited words", "Read", "Result")]),
                                              date(2026, 11, 7), "abcdef12", self.doc,
                                              producers=[staff.StaffId(row_producer)], record=record)
                added = change_review.append_rows(self.listing, pictured_changes([change]), date(2026, 11, 7), "abcdef12", self.doc,
                                                  record=record, repo=self.repo, merge_changes=[change])
                self.assertEqual(len(added), 1)
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)],
                                 ["Edited words", "Original words"])
                self.assertEqual(change_review.append_rows(self.listing, pictured_changes([change]), date(2026, 11, 7), "abcdef12", self.doc,
                                                          record=record, repo=self.repo, merge_changes=[change]), [])

    def test_one_line_in_two_commits_of_a_merge_adds_one_row(self) -> None:
        """List 2607: C2358 and C2359 were one line from two commits of merge 5132fa86."""
        first = pictured_publication(change_review.PublicationChange(
            Visible("Same line", "Read", "Result", work_item=change_review.WorkListItem("L1")),
            change_review.UnresolvedSource(), self.unit.id, "first", ""))
        changes = [first, replace(first, checkpoint="second")]
        added = change_review.append_rows(self.listing, pictured_changes(changes), date(2026, 11, 7), "abcdef12", self.doc,
                                          record=staff.snapshot(), repo=self.repo, merge_changes=changes)
        self.assertEqual(len(added), 1)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Same line"])

    def test_one_line_for_two_items_in_one_merge_adds_a_row_for_each_item(self) -> None:
        """List 2607 tip 5 review, finding 1: the item is part of the line's key, so no item loses its row."""
        first = pictured_publication(change_review.PublicationChange(
            Visible("Same line", "Read", "Result", work_item=change_review.WorkListItem("L1")),
            change_review.UnresolvedSource(), self.unit.id, "first", ""))
        second = replace(first, item=replace(first.item, work_item=change_review.WorkListItem("L2")), checkpoint="second")
        unnamed = [replace(first, item=replace(first.item, work_item=change_review.NoWorkListItem.UNNAMED), checkpoint=sha)
                   for sha in ("third", "fourth")]
        changes = [first, second, *unnamed]
        added = change_review.append_rows(self.listing, pictured_changes(changes), date(2026, 11, 7), "abcdef12", self.doc,
                                          record=staff.snapshot(), repo=self.repo, merge_changes=changes)
        self.assertEqual(len(added), 4)

    def test_text_matching_reserves_its_row_before_an_edited_row_covers_another_change(self) -> None:
        earlier = self.merge_change("Change-Review: First | Read | First result\n"
                              + "Change-Review: Second | Read | Second result")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        _ = change_review.edit_row(self.listing, "C1", Visible("Edited first", "Read", "First result"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C1"))
        written = self.listing.read_bytes()
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Edited first", "Second"])
        self.assertEqual(self.listing.read_bytes(), written)

        with self.subTest(words="Two titles with different pictures"):
            producer = self.branch_unit("titles", "titles", "titles", "titles.md")
            first, second = fixture_image(), fixture_image()
            merged = self.merge_change(f"Change-Review: Title | Read | Left | image {first}\n"
                                       + f"Change-Review: Title | Read | Right | image {second}\n"
                                       + "Change-Review: Caption | Read | Below", branch="titles")
            self.promote()
            _ = change_review.append_rows(self.listing, [Visible("Title", "Read", "Right", image=second),
                                                         Visible("Title", "Read", "Left", image=first)],
                                          date(2026, 11, 7), merged[:8], self.doc,
                                          producers=[producer.id, producer.id], record=staff.snapshot())
            before_scan = self.listing.read_bytes()
            self.assertEqual(self.ready()[0], 0)
            self.assertCountEqual([row["Change"] for row in change_review.pending(self.listing)],
                                  ["Edited first", "Second", "Title", "Title", "Caption"])

        with self.subTest(cover="A manual row has the first picture"):
            _ = self.listing.write_bytes(before_scan)
            code, _, error = run("add", "--production", "top", "--repo", str(self.repo), "--merged", earlier,
                                 "--change", "Overview", "--check", "Read", "--see", "Left", "--image", first)
            self.assertEqual(code, 0, error)
            _ = change_review.list_ready(self.repo, self.doc, "integration", review_list=self.listing)
            self.assertCountEqual([row["Change"] for row in change_review.pending(self.listing)],
                                  ["Edited first", "Second", "Title", "Title", "Overview", "Caption"])

    def test_one_edited_row_leaves_the_second_change_of_its_merge_uncovered(self) -> None:
        merged = self.merge_change("Change-Review: First | Read | First result\n"
                                   + "Change-Review: Second | Read | Second result")
        self.promote()
        _ = change_review.append_rows(self.listing, pictured_changes([Visible("First", "Read", "First result")]),
                                      date(2026, 11, 7), merged[:8], self.doc,
                                      producers=[self.unit.id], record=staff.snapshot())
        _ = change_review.edit_row(self.listing, "C1", Visible("Edited first", "Read", "First result"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C1"))
        code, output, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("C2", output)
        self.assertEqual([(row["#"], row["Change"]) for row in change_review.pending(self.listing)],
                         [("C1", "Edited first"), ("C2", "Second")])
        written = self.listing.read_bytes()
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual(self.listing.read_bytes(), written)

    def test_an_edited_ready_row_does_not_cover_an_earlier_held_change_during_live(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart\n"
                                   + "Change-Review: Plain | Read | Ready")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Plain"])
        _ = change_review.edit_row(self.listing, "C1", Visible("Edited plain", "Read", "Ready"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C1"))
        code, output, error = self.live(merged)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("C2", output)
        self.assertEqual([(row["#"], row["Change"]) for row in change_review.pending(self.listing)],
                         [("C1", "Edited plain"), ("C2", "Restarted")])
        _ = change_review.edit_row(self.listing, "C2", Visible("Edited restart", "Open", "New service"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C2"))
        written = self.listing.read_bytes()
        self.assertEqual(self.live(merged), (0, "", ""))
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual(self.listing.read_bytes(), written)

    def test_an_edited_second_step_row_does_not_hide_the_first_step_change(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart\n"
                                   + "Change-Review: Deployed | Open | New build | after deploy")
        self.promote()
        self.assertEqual(self.live(merged, "deploy")[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Deployed"])
        _ = change_review.edit_row(self.listing, "C1", Visible("Edited deploy", "Open", "New build"),
                                   date(2026, 11, 7), self.doc, image=fixture_row_image(self.listing, "C1"))
        code, output, error = self.live(merged, "restart")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("C2", output)
        self.assertEqual([(row["#"], row["Change"]) for row in change_review.pending(self.listing)],
                         [("C1", "Edited deploy"), ("C2", "Restarted")])

    def test_a_row_without_this_merge_hash_does_not_cover_different_words(self) -> None:
        earlier = self.git("rev-parse", "HEAD")
        _ = self.merge_change("Change-Review: New change | Read | New result")
        self.promote()
        for merged in ("", earlier[:8]):
            with self.subTest(merged=merged):
                self.listing.unlink(missing_ok=True)
                _ = change_review.append_rows(self.listing, pictured_changes([Visible("Unrelated words", "Read", "Old result")]),
                                              date(2026, 11, 7), merged, self.doc, record=staff.snapshot())
                self.assertEqual(self.ready()[0], 0)
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)],
                                 ["Unrelated words", "New change"])

    def test_live_adds_only_the_held_line_once_after_main_promotion(self) -> None:
        merged = self.merge_change("Change-Review: Plain | Read | Ready\n"
                                   + "Change-Review: Restarted | Open | New service | after restart")
        self.promote()
        for layout in ("not-imported", "imported", "later-side-checkpoint"):
            with self.subTest(layout=layout):
                if layout == "imported":
                    _ = self.git("checkout", "-b", "outside-integration", "main")
                    _ = self.git("commit", "--allow-empty", "-m", "Independent outside work")
                    _ = self.git("merge", "--no-ff", "integration", "-m", "Import published work")
                    _ = self.git("push", "origin", "outside-integration")
                    _ = self.git("checkout", "integration")
                    outside_doc = self.production_checkout("outside-integration") / "outside.md"
                    _ = outside_doc.write_text("# Outside\n"
                        + f"- **Change review:** `{self.root / 'change-review - outside.md'}`\n")
                    _ = recorded_showrunner("outside", outside_doc)
                elif layout == "later-side-checkpoint":
                    _ = self.git("checkout", "-b", "later-side", "old-branch")
                    _ = self.git("commit", "--allow-empty", "-m",
                                 pictured_review_lines("checkpoint(old-branch): later phase\n\nChange-Review: none — fixture continuation"))
                    _ = self.git("merge", "--no-ff", "later-side", "-m", "Merge later phase",
                                 cwd=self.root / "outside-integration")
                    _ = self.git("push", "origin", "outside-integration")
                    _ = self.git("checkout", "integration")
                _ = self.listing.write_text(change_review.skeleton(self.listing, self.doc, change_review.today()))
                code, output, error = self.ready()
                self.assertEqual((code, error), (0, ""))
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Plain"])
                notices = [line for line in output.splitlines() if "restart" in line]
                self.assertEqual(len(notices), 1)
                self.assertIn(merged[:8], notices[0])
                self.assertIn(f"live --merged {merged[:8]}", notices[0])
                self.assertIn(f"--repo {self.repo}", notices[0])
                self.assertIn("--production top", notices[0])
                self.assertEqual(self.live(merged)[0], 0)
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Plain", "Restarted"])
                written = self.listing.read_bytes()
                self.assertEqual(self.live(merged)[0], 0)
                self.assertEqual(self.ready()[0], 0)
                self.assertEqual(self.listing.read_bytes(), written)

    def test_the_live_command_uses_tools_outside_the_production_repository(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart")
        self.promote()
        code, output, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        notice, = output.splitlines()
        command = shlex.split(notice.split("; run ", 1)[1])
        self.assertTrue(Path(command[0]).is_file(), command[0])
        self.assertTrue(Path(command[1]).is_file(), command[1])
        self.assertFalse((self.repo / "scripts").exists())
        self.assertIn(merged[:8], command)

    def test_live_releases_only_the_named_step_once(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart\n"
                                   + "Change-Review: Deployed | Open | New build | after deploy")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.live(merged, "restart")[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Restarted"])
        written = self.listing.read_bytes()
        self.assertEqual(self.live(merged, "restart"), (0, "", ""))
        self.assertEqual(self.listing.read_bytes(), written)
        self.assertEqual(self.live(merged, "deploy")[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Restarted", "Deployed"])
        written = self.listing.read_bytes()
        code, output, error = self.live(merged, "other")
        self.assertEqual(code, 1)
        self.assertEqual(len((output + error).splitlines()), 1)
        self.assertEqual(self.listing.read_bytes(), written)

    def test_live_without_a_merge_refuses_without_scanning(self) -> None:
        _ = self.merge_change("Change-Review: Plain | Read | Ready")
        self.promote()
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        code, output, error = run("live", "--repo", str(self.repo), "--production", "top", "--step", "restart")
        self.assertEqual(code, 1)
        self.assertEqual(len((output + error).splitlines()), 1)
        self.assertEqual(self.listing.read_bytes(), before)

    def test_a_scan_omits_the_note_for_an_already_listed_restart(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart")
        self.promote()
        self.assertEqual(self.live(merged)[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Restarted"])
        written = self.listing.read_bytes()
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertEqual(self.listing.read_bytes(), written)

    def test_a_child_without_a_list_uses_the_root_list_and_keeps_its_credit(self) -> None:
        _ = self.git("branch", "child-integration")
        child_doc = self.production_checkout("child-integration") / "child.md"
        _ = child_doc.write_text("# Child\n")
        child_unit = recorded_unit("child", "child-unit", self.root / "child-unit", child_doc, plan="child-unit.md")
        _ = recorded_showrunner("child", child_doc, parent="top")
        _ = self.enterContext(mock.patch.object(showrunners, "timer_docs", return_value={"top": self.doc, "child": child_doc}))
        _ = self.merge_change("Change-Review: Child result | Read | Attached", branch="child-unit")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        row, = change_review.pending(self.listing)
        self.assertEqual(row["Change"], "Child result")
        self.assertEqual(row["Producer"], child_unit.id)
        self.assertIn("  Production: child\n", change_review.describe(row) + "\n")

    def hand_merged_base(self) -> tuple[Path, dict[str, staff.StaffRow]]:
        """Two hand merges on integration, then a child production that branches from them."""
        units: dict[str, staff.StaffRow] = {}
        units["top"] = recorded_showrunner("top", self.doc)
        base = (("cables-fix", "fix(cables): draw the cable\n\nChange-Review: Cable | Read | Drawn",
                 "merge(cables): a cable stays drawn (1234567)"),
                ("chain-b", "checkpoint(triggers): phase 2\n\nChange-Review: Fires | Read | Fired",
                 "merge(chain-b): trigger fires survive (7654321)"))
        for branch, message, subject in base:
            _ = self.git("checkout", "-b", branch, "integration")
            _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines(message))
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", branch, "-m", subject)
        _ = self.git("checkout", "-b", "praxis", "integration")
        _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines("checkpoint(praxis): phase 1\n\nChange-Review: Door | Read | Opened"))
        _ = self.git("branch", "child-integration", "integration")
        child_checkout = self.production_checkout("child-integration")
        child_doc = child_checkout / "child.md"
        _ = child_doc.write_text(f"# Child\n- **Change review:** `{self.listing}`\n")
        units["praxis"] = recorded_unit("child", "praxis", self.root / "praxis", child_doc, plan="praxis.md")
        units["child"] = recorded_showrunner("child", child_doc, parent="top")
        _ = self.enterContext(mock.patch.object(showrunners, "timer_docs",
                                                return_value={"top": self.doc, "child": child_doc}))
        _ = self.git("merge", "--no-ff", "praxis", "-m", "Merge praxis phase 1 (abcdef0) into child-integration",
                     cwd=child_checkout)
        change_review.record_merge_producer(change_review.KnownMergeProducer(
            self.git("rev-parse", "HEAD", cwd=child_checkout), units["praxis"].id))
        _ = self.git("checkout", "integration")
        _ = self.git("push", "origin", "integration", "child-integration", "child-integration:main")
        return child_doc, units

    def test_a_child_scan_skips_the_merges_its_parent_made_before_the_fork(self) -> None:
        child_doc, units = self.hand_merged_base()
        _ = self.git("merge", "--ff-only", "child-integration")
        _ = self.git("checkout", "-b", "parent-change")
        _ = self.git("commit", "--allow-empty", "-m",
                     pictured_review_lines("fix(parent): light\n\nChange-Review: Light | Read | On"))
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", "parent-change", "-m", "Hand merge the light")
        _ = self.git("push", "origin", "HEAD:main")
        _ = change_review.list_ready(self.repo, child_doc, "child-integration")
        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Change"], row["Producer"], row["Production"]) for row in rows],
                         [("Door", units["praxis"].id, units["child"].id)])

        _ = change_review.list_ready(self.repo, self.doc, "integration")
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Door", "Cable", "Fires", "Light"])

    def test_a_parent_writes_the_child_merge_that_both_branches_share(self) -> None:
        child_doc, units = self.hand_merged_base()
        _ = self.git("push", "origin", "child-integration:integration")
        _ = change_review.list_ready(self.repo, child_doc, "child-integration")
        _ = change_review.list_ready(self.repo, self.doc, "integration")
        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Producer"], row["Production"]) for row in rows if row["Change"] == "Door"],
                         [(units["praxis"].id, units["child"].id)])

    def test_a_hand_merge_row_names_the_merging_production_and_no_producer(self) -> None:
        child_doc, units = self.hand_merged_base()
        _ = change_review.list_ready(self.repo, self.doc, "integration")
        rows = change_review.pending(self.listing)
        self.assertEqual([(row["Change"], row["Producer"], row["Production"]) for row in rows],
                         [("Cable", "", units["top"].id), ("Fires", "", units["top"].id)])

        with self.subTest(integration="advances before the child scans"):
            _ = self.git("push", "origin", "child-integration:integration")
            _ = change_review.list_ready(self.repo, child_doc, "child-integration")
            _ = change_review.list_ready(self.repo, self.doc, "integration")
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)].count("Door"), 1)

        with self.subTest(integration="advances when the child has a separate list and loses its branch"):
            _ = self.git("push", "--force", "origin", "integration")
            self.listing.unlink()
            change_review._scan_record(self.doc, "integration", ".txt").unlink()  # pyright: ignore[reportPrivateUsage]
            child_list = self.root / "change-review - child.md"
            _ = child_doc.write_text(child_doc.read_text().replace(str(self.listing), str(child_list)))
            _ = change_review.list_ready(self.repo, self.doc, "integration")
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Cable", "Fires"])
            _ = self.git("push", "origin", "child-integration:integration", ":child-integration")
            _ = change_review.list_ready(self.repo, self.doc, "integration")
            self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Cable", "Fires", "Door"])

    def test_the_parent_scan_adds_its_own_merges_after_a_child_scan(self) -> None:
        child_doc, _ = self.hand_merged_base()
        _ = change_review.list_ready(self.repo, child_doc, "child-integration")
        added = change_review.list_ready(self.repo, self.doc, "integration")
        self.assertEqual([change_review.row_id(row) for row in added], ["C2", "C3"])
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Door", "Cable", "Fires"])
        before = self.listing.read_bytes()
        self.assertEqual(change_review.list_ready(self.repo, self.doc, "integration"), [])
        self.assertEqual(self.listing.read_bytes(), before)

    def test_a_parent_scan_keeps_an_unreadable_descendant_document_in_scope(self) -> None:
        _ = self.git("branch", "unreadable-child")
        child_doc = self.production_checkout("unreadable-child") / "child.md"
        _ = recorded_showrunner("unreadable-child", child_doc, parent="top")
        _ = self.merge_change("Change-Review: Parent result | Read | Ready")
        self.promote()
        for state in ("missing", "invalid UTF-8"):
            with self.subTest(state=state):
                if state == "invalid UTF-8":
                    _ = child_doc.write_bytes(b"\xff")
                if self.listing.exists():
                    self.listing.unlink()
                code, _, error = self.ready()
                self.assertEqual((code, error), (0, ""))
                self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Parent result"])

    def test_a_parent_keeps_its_merges_before_a_descendant_with_a_separate_list_forks(self) -> None:
        child_doc, units = self.hand_merged_base()
        child_list = self.root / "change-review - child.md"
        _ = child_doc.write_text(child_doc.read_text().replace(str(self.listing), str(child_list)))
        _ = self.git("branch", "middle")
        middle_doc = self.production_checkout("middle") / "middle.md"
        _ = middle_doc.write_text("# Middle\n")
        middle = recorded_showrunner("middle", middle_doc, parent="top")
        original = staff.snapshot()
        for depth in ("child", "grandchild"):
            for wrapped in (False, True):
                with self.subTest(depth=depth, wrapped=wrapped):
                    child = replace(units["child"],
                        parent=staff.ReportsTo(middle.id if depth == "grandchild" else units["top"].id),
                        doc=(staff.WrappedDoc(remote.local_machine(), child_doc) if wrapped
                             else staff.LiveDoc(remote.local_machine(), child_doc)))
                    record = replace(original, rows=tuple(child if row.id == child.id else row for row in original.rows))
                    _ = self.listing.write_text(change_review.skeleton(self.listing, self.doc, change_review.today()))
                    _ = child_list.write_text(change_review.skeleton(child_list, child_doc, change_review.today()))
                    _ = change_review.list_ready(self.repo, self.doc, "integration", record=record)
                    self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Cable", "Fires"])
                    _ = change_review.list_ready(self.repo, child_doc, "child-integration",
                                                 review_list=child_list, record=record)
                    self.assertEqual([row["Change"] for row in change_review.pending(child_list)], ["Door"])

    def test_a_child_scan_excludes_parent_and_sibling_merges(self) -> None:
        child_doc, _ = self.hand_merged_base()
        child_list = self.root / "change-review - child.md"
        sibling_list = self.root / "change-review - sibling.md"
        _ = child_doc.write_text(child_doc.read_text().replace(str(self.listing), str(child_list)))
        _ = self.git("checkout", "-b", "sibling-unit", "integration")
        _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines("review(sibling): result\n\nChange-Review: Sibling | Read | Separate"))
        _ = self.git("branch", "sibling-integration", "integration")
        sibling_checkout = self.production_checkout("sibling-integration")
        sibling_doc = sibling_checkout / "sibling.md"
        _ = sibling_doc.write_text(f"# Sibling\n- **Change review:** `{sibling_list}`\n")
        _ = recorded_showrunner("sibling", sibling_doc, parent="top")
        _ = self.git("merge", "--no-ff", "sibling-unit", "-m", "Hand merge sibling", cwd=sibling_checkout)
        _ = self.git("push", "origin", "sibling-integration")
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", "sibling-integration", "-m", "Hand merge a sibling import",
                     cwd=child_doc.parent)
        _ = self.git("push", "origin", "child-integration", "child-integration:main")
        _ = change_review.list_ready(self.repo, child_doc, "child-integration", review_list=child_list)
        self.assertEqual([row["Change"] for row in change_review.pending(child_list)], ["Door"])
        self.assertFalse(self.listing.exists())
        self.assertFalse(sibling_list.exists())

    def hand_review_merge(self, line: str, *, covered: bool = False, day: str = "2026-11-17T12:00:00Z") -> tuple[str, str, str]:
        """Merge a review commit with an optional repair into the private production."""
        _ = self.git("checkout", "-b", "review-unit", "integration")
        subject = "review(rear_patch_panel): fit the panel"
        environment = {"GIT_AUTHOR_DATE": day, "GIT_COMMITTER_DATE": day}
        with mock.patch.dict(os.environ, environment):
            _ = self.git("commit", "--allow-empty", "-m", f"{subject}\n\n{line}")
            commit = self.git("rev-parse", "HEAD")
            if covered:
                _ = self.git("commit", "--allow-empty", "-m", "review(rear_patch_panel): repair\n\n"
                    + f"Change-Review: Repaired | Read | Fits | image {self.review_image()}\nChange-Review-Covers: {commit}")
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", "review-unit", "-m", "Hand merge a panel review")
            merged = self.git("rev-parse", "HEAD")
            _ = self.git("push", "origin", "integration")
            self.promote()
        return merged, commit, subject

    def review_image(self) -> str:
        """Register an image in the private review store."""
        return fixture_image()

    def test_list_ready_refuses_an_imageless_historical_visible_line(self) -> None:
        merged, commit, subject = self.hand_review_merge("Change-Review: Historical | Read | Proof",
                                                        day="2026-11-13T12:00:00Z")
        code, output, error = self.ready()
        self.assertEqual((code, output), (0, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"{merged[:8]}: {commit[:8]} {subject}:", error)
        self.assertIn("has no image", error)
        self.assertFalse(self.listing.exists())

    def test_live_refuses_an_imageless_historical_visible_line(self) -> None:
        merged, commit, subject = self.hand_review_merge("Change-Review: Historical | Read | Proof | after restart",
                                                        day="2026-11-13T12:00:00Z")
        code, output, error = self.live(merged)
        self.assertEqual((code, output), (0, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"{merged[:8]}: {commit[:8]} {subject}:", error)
        self.assertIn("has no image", error)
        self.assertFalse(self.listing.exists())

    def test_a_hand_merged_review_subject_adds_its_valid_line(self) -> None:
        _ = self.hand_review_merge(f"Change-Review: Panel | Read | Fits | image {self.review_image()}")
        code, _, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Panel"])

    def test_a_scan_reports_a_malformed_review_line_without_a_row(self) -> None:
        line = ("Change-Review: A closed Rounded Box jack panel is exactly as wide as its content, "
                + "with no empty space at the right | image 441ca2002a27")
        merged, commit, subject = self.hand_review_merge(line)
        code, output, error = self.ready()
        self.assertEqual((code, output), (0, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"{merged[:8]}: {commit[:8]} {subject}:", error)
        self.assertIn("needs three parts", error)
        self.assertFalse(self.listing.exists())

    def test_a_scan_reports_a_missing_review_image_without_a_row(self) -> None:
        merged, commit, subject = self.hand_review_merge("Change-Review: Panel | Read | Fits")
        code, output, error = self.ready()
        self.assertEqual((code, output), (0, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"{merged[:8]}: {commit[:8]} {subject}:", error)
        self.assertIn("has no image", error)
        self.assertFalse(self.listing.exists())

    def test_a_scan_silences_a_covered_bad_review_line(self) -> None:
        _ = self.hand_review_merge("Change-Review: Panel | image 441ca2002a27", covered=True)
        code, _, error = self.ready()
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Repaired"])

    def test_a_scan_does_not_report_a_commit_without_a_review_line(self) -> None:
        _ = self.hand_review_merge("")
        self.assertEqual(self.ready(), (0, "", ""))
        self.assertFalse(self.listing.exists())

    def test_a_returned_change_gets_a_new_row_for_a_later_checkpoint_with_the_same_words(self) -> None:
        first = self.merge_change("Change-Review: Same words | Read | First result")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        _ = change_review.record_verdict(self.listing, "C1", "returned — words", date(2026, 11, 6), self.doc)
        _ = self.branch_unit("repair", "repair", "repair-branch", "repair.md")
        second = self.merge_change("Change-Review: Same words | Read | Fixed result", branch="repair-branch")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        snapshot = change_review.review_snapshot(self.listing)
        self.assertEqual([(row["#"], row["Change"]) for row in snapshot.pending], [("C2", "Same words")])
        self.assertEqual(snapshot.pending[0]["Merged"].split(" · ")[1], second[:8])
        self.assertEqual([(row["#"], row["Verdict"]) for row in snapshot.reviewed], [("C1", "returned — words")])
        self.assertEqual(snapshot.reviewed[0]["Merged"].split(" · ")[1], first[:8])
        written = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_bytes(), written)
        _ = self.git("branch", "first-scan", first)
        _ = self.git("push", "origin", "first-scan")
        self.assertEqual(self.ready("--merge-branch", "first-scan")[0], 0)
        self.assertEqual(self.listing.read_bytes(), written)

    def test_a_reviewed_row_without_a_merged_cell_covers_its_words(self) -> None:
        _ = self.merge_change("Change-Review: Older | Read | Already checked")
        self.promote()
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_bytes(), before)

    def test_readiness_uses_the_moved_history_and_number(self) -> None:
        _ = self.merge_change("Change-Review: Older | Read | Already checked\n"
                              + "Change-Review: Next change | Read | New proof")
        self.promote()
        _ = self.listing.write_text(LIST)
        record = staff.snapshot()
        owner = unit_lookup.doc_owner(self.doc, record)
        target = change_review.list_file("renamed")
        _ = change_review.rename_list("top", "renamed", lambda: staff.rename(owner.id, "renamed"))
        rows = change_review.list_ready_rows(self.repo, self.doc, "integration", record=record,
                                             review_list=self.listing)
        self.assertFalse(self.listing.exists())
        self.assertEqual([(row.list_path, change_review.row_id(row.markdown)) for row in rows], [(target, "C81")])
        snapshot = change_review.review_snapshot(target)
        self.assertEqual(snapshot.reviewed[0]["Change"], "Older")
        self.assertEqual([row["Change"] for row in snapshot.pending].count("Next change"), 1)

    def test_live_refuses_a_merge_outside_main_without_a_list_write(self) -> None:
        merged = self.merge_change("Change-Review: Restarted | Open | New service | after restart")
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        self.assertEqual(self.live(merged), (1, "", f"{merged} is not on origin/main; no row added. "
                         + "A change goes on the list only when the user can check it now. "
                         + "If it just landed, run git fetch and retry.\n"))
        self.assertEqual(self.listing.read_bytes(), before)

    def test_readiness_reports_a_detached_production_checkout(self) -> None:
        _ = self.listing.write_text(LIST)
        _ = self.git("checkout", "--detach")
        self.assertEqual(self.ready(), (1, "", f"{self.repo}: the Git checkout has a detached HEAD\n"))
        self.assertEqual(self.listing.read_text(), LIST)

    def test_a_reviewed_line_does_not_hide_another_line_from_the_same_merge(self) -> None:
        merged = self.merge_change("Change-Review: Already checked | Read | Seen\n"
                                   + "Change-Review: Still new | Read | New")
        self.promote()
        _ = change_review.append_rows(self.listing, pictured_changes([Visible("Already checked", "Read", "Seen")]),
                                      date(2026, 11, 6), merged[:8], self.doc, record=staff.snapshot())
        _ = change_review.record_verdict(self.listing, "C1", "works", date(2026, 11, 6), self.doc)
        self.assertEqual(self.ready()[0], 0)
        snapshot = change_review.review_snapshot(self.listing)
        self.assertEqual([row["Change"] for row in snapshot.pending], ["Still new"])
        self.assertEqual([row["Change"] for row in snapshot.reviewed], ["Already checked"])
        self.assertEqual(len(change_review.review_rows(self.listing)), 2)

    def test_merges_before_the_scan_date_do_not_add_rows(self) -> None:
        _ = self.merge_change("Change-Review: Old | Read | History", day="2026-10-15T12:00:00Z")
        self.promote()
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(self.listing.read_bytes(), before)

    def test_a_merge_early_on_the_scan_date_adds_its_row(self) -> None:
        _ = self.merge_change("Change-Review: Early | Read | Ready", day="2026-11-06T00:00:01Z")
        self.promote()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Early"])

    def test_a_failed_fetch_leaves_the_list_unchanged(self) -> None:
        _ = self.merge_change("Change-Review: Ready | Read | Result")
        self.promote()
        _ = self.listing.write_text(LIST)
        before = self.listing.read_bytes()
        _ = self.git("remote", "set-url", "origin", str(self.root / "missing-origin"))
        code, output, error = self.ready()
        self.assertEqual(code, 0)
        self.assertEqual(len((output + error).splitlines()), 1)
        self.assertEqual(self.listing.read_bytes(), before)

    def test_two_readiness_calls_share_the_list_lock_without_duplicate_rows(self) -> None:
        _ = self.merge_change("Change-Review: Concurrent | Read | One row")
        self.promote()
        arguments = ["list-ready", "--repo", str(self.repo), "--production", "top"]
        environment = os.environ.copy()
        directory = self.listing.parent.stat()
        guard = LauncherHangGuard("readiness list contention")

        def ready(announcement: int) -> int:
            real_flock = fcntl.flock

            def observe_lock(descriptor: int, operation: int) -> None:
                target = os.fstat(descriptor)
                if operation == fcntl.LOCK_EX and (target.st_dev, target.st_ino) == (directory.st_dev, directory.st_ino):
                    try:
                        real_flock(descriptor, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        _ = os.write(announcement, b"blocked")
                        os.close(announcement)
                    else:
                        raise AssertionError("The parent must hold the list lock.")
                    fcntl.flock = real_flock
                real_flock(descriptor, operation)

            with mock.patch.object(fcntl, "flock", observe_lock):
                return run_review_child(arguments, environment)

        with ForkChildren() as children:
            descriptor = os.open(self.listing.parent, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                processes: list[ForkChild] = []
                for _ in range(2):
                    reader, writer = children.pipe()
                    processes.append(children.start(lambda writer=writer: ready(writer),
                                                    close_fds=(descriptor,), pass_fds=(writer,)))
                    self.assertEqual(select.select([reader], [], [], guard.remaining())[0], [reader],
                                     "readiness did not reach the list lock")
                    announcement = os.read(reader, 7)
                    if not announcement:
                        result = processes[-1].result(timeout=guard.remaining())
                        self.fail("readiness ended before the list lock: " + result.stdout + result.stderr)
                    self.assertEqual(announcement, b"blocked")
                self.assertTrue(all(process.is_alive() for process in processes))
            finally:
                os.close(descriptor)
            for child in processes:
                process = child.result(timeout=guard.remaining())
                output, error = process.stdout, process.stderr
                self.assertEqual(process.returncode, 0, output + error)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Concurrent"])

    def test_foreign_production_and_child_handoff_rows_keep_their_lists(self) -> None:
        _ = self.git("branch", "other-integration")
        other_checkout = self.production_checkout("other-integration")
        other_doc = other_checkout / "other.md"
        shared_list = self.root / "change-review - root.md"
        _ = other_doc.write_text(f"# Other\n- **Change review:** `{shared_list}`\n")
        _ = recorded_unit("other", "foreign", self.root / "foreign", other_doc, plan="foreign.md")
        root_doc = self.production_checkout("main") / "root.md"
        _ = root_doc.write_text("# Root\n")
        _ = recorded_showrunner("root", root_doc)
        _ = recorded_showrunner("top", self.doc, parent="root")
        _ = recorded_showrunner("other", other_doc, parent="root")
        _ = self.doc.write_text(self.doc.read_text().replace(str(self.listing), str(shared_list)))
        self.listing = shared_list
        _ = self.git("checkout", "-b", "foreign")
        foreign_changes = (("foreign", "Foreign", ""),
                           ("unmatched-foreign-checkpoint", "Foreign unmatched",
                            "\nChange-Review: Foreign held | Read | Restarted other | after restart"))
        for branch, change, held in foreign_changes:
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines(f"checkpoint({branch}): other\n\nChange-Review: {change} | Read | Other{held}"))
            self.record_unit_commit(self.git("rev-parse", "HEAD"), branch)
        _ = self.git("merge", "--no-ff", "foreign", "-m", "Merge foreign into other-integration", cwd=other_checkout)
        _ = self.git("push", "origin", "other-integration")
        foreign_merge = self.git("rev-parse", "HEAD", cwd=other_checkout)
        _ = self.git("checkout", "-b", "fast-forward-import", "integration")
        _ = self.git("merge", "--ff-only", "other-integration")
        _ = self.git("push", "origin", "fast-forward-import", "other-integration:main")
        _ = self.git("checkout", "integration")
        fast_forward_list = self.root / "change-review - fast-forward.md"
        _ = fast_forward_list.write_text(change_review.skeleton(fast_forward_list, self.doc, change_review.today()))
        before = fast_forward_list.read_bytes()
        selections = (change_review.ReadinessScan(), change_review.CompletedStep(foreign_merge, "restart"))
        for selection in selections:
            with self.subTest(fast_forward=selection):
                if isinstance(selection, change_review.CompletedStep):
                    with self.assertRaisesRegex(change_review.ChangeReviewError, "no change waits"):
                        _ = change_review.list_ready(self.repo, self.doc, "fast-forward-import",
                                                    review_list=fast_forward_list, selection=selection)
                else:
                    self.assertEqual(change_review.list_ready(
                        self.repo, self.doc, "fast-forward-import", review_list=fast_forward_list), [])
                self.assertEqual(fast_forward_list.read_bytes(), before)
        _ = self.git("merge", "--no-ff", "other-integration", "-m", "Merge imported checkpoints into integration")
        _ = self.git("branch", "child-integration")
        child_checkout = self.production_checkout("child-integration")
        child_doc = child_checkout / "child.md"
        _ = child_doc.write_text("# Child\n- **Kind:** style\n")
        child_unit = recorded_unit("child", "child-unit", self.root / "child-unit", child_doc, plan="child-unit.md")
        child = recorded_showrunner("child", child_doc, parent="top")
        _ = self.git("checkout", "-b", "child-unit")
        _ = self.git("commit", "--allow-empty", "-m", pictured_review_lines("checkpoint(child-unit): handoff\n\nChange-Review: Child | Read | Attached"))
        self.record_unit_commit(self.git("rev-parse", "HEAD"), "child-unit")
        _ = self.git("merge", "--no-ff", "child-unit", "-m", "Merge child unit into child-integration", cwd=child_checkout)
        _ = self.git("push", "origin", "child-integration")
        _ = self.git("checkout", "integration")
        _ = self.git("merge", "--no-ff", "child-integration", "-m", "Merge child hand-off into integration")
        merged = self.merge_change("Change-Review: Own | Read | Top result\n"
                                   + "Change-Review: Own held | Read | Restarted result | after restart")
        self.promote()
        _ = self.enterContext(mock.patch.object(showrunners, "timer_docs", return_value={
            "root": root_doc, "top": self.doc, "other": other_doc, "child": child_doc}))
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual([row["Change"] for row in change_review.pending(self.listing)], ["Child", "Own"])
        parent = unit_lookup.doc_owner(self.doc, staff.snapshot())
        self.assertEqual([row["Production"] for row in change_review.pending(self.listing)], [child.id, parent.id])
        isolated_list = self.root / "change-review - top-only.md"
        _ = change_review.list_ready(self.repo, self.doc, "integration", review_list=isolated_list)
        self.assertEqual([row["Change"] for row in change_review.pending(isolated_list)], ["Child", "Own"])
        self.assertEqual(run("list-ready", "--repo", str(self.repo), "--production", "other")[0], 0)
        rows = change_review.pending(self.listing)
        self.assertEqual([row["Change"] for row in rows], ["Child", "Own", *(item[1] for item in foreign_changes)])
        other = unit_lookup.doc_owner(other_doc, staff.snapshot())
        self.assertEqual([row["Production"] for row in rows], [child.id, parent.id, other.id, other.id])
        before = self.listing.read_bytes()
        self.assertEqual(self.ready()[0], 0)
        self.assertEqual(run("list-ready", "--repo", str(self.repo), "--production", "other")[0], 0)
        self.assertEqual(self.listing.read_bytes(), before)
        _ = self.git("merge", "--no-ff", "origin/main", "-m", "Merge main after publication", cwd=other_checkout)
        _ = self.git("push", "origin", "other-integration")
        cases = ((self.listing, ["Child", "Own", *(item[1] for item in foreign_changes)], merged[:8]),
                 (isolated_list, ["Child", "Own"], merged))
        for review_list, expected, checkpoint in cases:
            with self.subTest(review_list=review_list):
                before = review_list.read_bytes()
                self.assertEqual(change_review.list_ready(
                    self.repo, self.doc, "integration", review_list=review_list), [])
                self.assertEqual(review_list.read_bytes(), before)
                released = change_review.list_ready(
                    self.repo, self.doc, "integration", review_list=review_list,
                    selection=change_review.CompletedStep(checkpoint, "restart"))
                self.assertEqual(len(released), 1)
                rows = change_review.pending(review_list)
                self.assertEqual([row["Change"] for row in rows], [*expected, "Own held"])
                self.assertEqual(rows[-1]["Producer"], self.unit.id)
                self.assertEqual(rows[-1]["Production"], parent.id)


        with self.subTest(checkpoint="queue commit in a child hand-off"):
            _ = self.git("checkout", "child-unit")
            _ = self.git("commit", "--allow-empty", "-m",
                         pictured_review_lines("queue(7): child change\n\nChange-Review: Child queued | Read | Attached queue"))
            _ = self.git("merge", "--no-ff", "child-unit", "-m", "Merge delivery", cwd=child_checkout)
            inner = self.git("rev-parse", "HEAD", cwd=child_checkout)
            change_review.record_merge_producer(change_review.KnownMergeProducer(inner, child_unit.id))
            _ = self.git("checkout", "integration")
            _ = self.git("merge", "--no-ff", "child-integration", "-m", "Merge hand-off")
            _ = self.git("push", "origin", "integration", "child-integration")
            self.promote()
            self.assertEqual(self.ready()[0], 0)
            row = change_review.pending(self.listing)[-1]
            self.assertEqual(row["Change"], "Child queued")
            self.assertEqual(row["Producer"], child_unit.id)
            self.assertEqual(row["Production"], child.id)
            before = self.listing.read_bytes()
            self.assertEqual(self.ready()[0], 0)
            self.assertEqual(self.listing.read_bytes(), before)


class MergedAddTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    path: Path = Path()
    merged: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "list-state")}))
        self.repo, self.merged, second = origin_commits(self.root)
        self.path = self.root / "change-review.md"
        _ = self.path.write_text(LIST, encoding="utf-8")
        _ = subprocess.run(["git", "-C", str(self.repo), "switch", "-qc", "side", second],
                           capture_output=True, text=True, check=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "Side change"],
                           capture_output=True, text=True, check=True)

    def add(self, *options: str) -> tuple[int, str, str]:
        return run_with_image("add", "--repo", str(self.repo), "--production", DOC, "--list", str(self.path),
                   "--change", "Ready change", "--check", "Read", "--see", "The change", "--image", fixture_image(), *options)

    def test_add_accepts_an_ancestor_of_origin_main(self) -> None:
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(self.add("--merged", self.merged), (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        self.assertEqual(row["Change"], "Ready change")
        self.assertEqual(row["Merged"], f"2026-11-13 16:20 · {self.merged}")

    def assert_merge_refused(self, merged: str) -> None:
        before = self.path.read_bytes()
        self.assertEqual(self.add("--merged", merged), (1, "",
            f"{merged} is not on origin/main; no row added. "
            + "A change goes on the list only when the user can check it now. "
            + "If it just landed, run git fetch and retry.\n"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_add_refuses_a_commit_on_a_side_branch(self) -> None:
        side = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assert_merge_refused(side)

    def test_add_refuses_an_unknown_hash(self) -> None:
        self.assert_merge_refused("f" * 40)

    def test_add_without_merged_does_not_require_a_repository(self) -> None:
        self.repo = self.root / "not-a-repository"
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(self.add(), (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        self.assertEqual(row["Change"], "Ready change")
        self.assertEqual(row["Merged"], "2026-11-13 16:20")


class JoinListsTests(unittest.TestCase):
    root: Path = Path()
    source: Path = Path()
    target: Path = Path()
    links: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.links = self.root / "links"
        self.enterContext(mock.patch.dict(os.environ, {
            "STAFF_FILE": str(self.root / "staff.json"), "CHANGE_REVIEW_DIR": str(self.root),
            "REVIEW_LINKS_ROOT": str(self.links), "NEXT_STATE_DIR": str(self.root / "next"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "records"), scratch.HOLDS_ENV: str(self.root / "holds.json"),
        }))
        self.source, self.target = (change_review.list_file(name) for name in ("before", "after"))
        _ = self.source.write_text("""---
date_created: "[[2026-11-01]]"
productions:
  - "/shared.md"
  - "/old.md"
showrunner: before
---

# before showrunner: changes to review

## To review

| # | Change | Merged | How to check | Image |
| --- | --- | --- | --- | --- |
| C1 | First | 2026-11-01 | Read | |
| C9 | Same \\| words | 2026-11-02 | Old check | |

## Reviewed

| # | Change | Verdict | Date |
| --- | --- | --- | --- |
| C40 | Closed duplicate | works | 2026-11-03 |
""")
        log = review_events.encode((review_events.ReviewLog(datetime.fromisoformat("2026-11-04T12:00:00+00:00"),
                                                          "nate", "Read the new check"),))
        _ = self.target.write_text("""---
productions:
  - "/new.md"
  - "/shared.md"
showrunner: after
---

# after showrunner: changes to review

## To review

| # | Change | Image | Urgency | Review log | Producer |
| --- | --- | --- | --- | --- | --- |
| C1 | New change | | after C2 | | unbound-producer |
| C2 | Same \\| words | c15e81cb1cdd | | """ + log + """ | |
| C4 | Closed duplicate | | | | |
| C41 | Same \\| words | | | | |

## Reviewed

| # | Change | Verdict | Date |
| --- | --- | --- | --- |
| C3 | Reviewed in the new list | fine | 2026-11-04 |
""")

    def save_json(self, path: Path, content: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(content) + "\n")

    def read_json(self, path: Path) -> object:
        return cast(object, json.loads(path.read_text()))

    def unrouted_alert(self, row: str) -> Path:
        key = hashlib.sha256(json.dumps(["after", row, "No staff record for unbound-producer"]).encode()).hexdigest()
        return self.links / change_routing.UNROUTED_FOLDER / (key + ".json")

    def seed_review_state(self) -> None:
        self.save_json(change_routing.delivery_path(self.links, self.source, "C1"), {"waiting_why": "old state"})
        self.save_json(change_routing.delivery_path(self.links, self.source, "C9"), {"waiting_why": "duplicate"})
        pending: change_page.StoredDeliveryIntent = {"attempt": "new-attempt", "state": "pending", "recipients": []}
        self.save_json(change_routing.delivery_path(self.links, self.target, "C1"), {"validation": pending})
        self.save_json(change_routing.delivery_path(self.links, self.target, "C2"),
                       {"question": {"question_id": "1234", "text": "Which check?", "delivery": None}})
        cleanup = change_review.PendingVerdictCleanup.for_row(self.links, self.target, "C3")
        replace(cleanup, verdict="fine").save()
        page = change_page.ReviewPage(self.target, self.root / "new.md", ("C1", "C2", "C4"), "original-token")
        status = change_page.DeliveryStatus(self.links)
        closeout = status.closeout_path(page, "C1")
        self.save_json(closeout, {"review_list": str(self.target), "row": "C1", "messages": ["kept"]})
        _ = status.review_save_receipt(page, "C1").write_text("new-attempt\n")
        self.save_json(self.links / "abc123" / change_page.MANIFEST,
                       {"review_list": str(self.target), "production": str(page.production),
                        "rows": list(page.rows), "token": page.token})
        self.save_json(self.links / "console" / change_page.BROWSER_MANIFEST, {"token": "browser", "initial": "after/C1"})
        self.save_json(self.links / "console" / console.SEEN_NAME, {"review": ["before/C1", "after/C1", "after/C2"]})
        self.save_json(self.unrouted_alert("C1"), {"sent": True, "last_try": 23})
        self.save_json(review_later.path(), {"before/C1": "old", "after/C1": "new", "after/C2": "duplicate"})
        self.save_json(urgency.queue_state_path("change-before"), {"current": "C1", "ended": {"C9": "old"}})
        self.save_json(urgency.queue_state_path("change-after"), {"current": "C1", "ended": {"C1": "new"}})
        self.save_json(urgency.queue_state_path("next-user"), {"current": "C1", "source": "change-after"})
        self.save_json(scratch.holds_file(), {"/folder": {"task": "row:after-C2"}})

    def test_join_keeps_destination_numbers_and_remaps_each_store(self) -> None:
        self.seed_review_state()
        other = change_review.list_file("other")
        _ = other.write_text(self.target.read_text().replace("after C2", "after after/C1"))
        old_bytes = self.source.read_bytes()
        code, output, error = run("join-lists", "--from", "before", "--to", "after")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Rows kept: 3. Dropped: 3. Renumbered: 1. Held: 0.", output)
        self.assertFalse(self.source.exists())
        self.assertEqual([path.read_bytes() for path in self.root.glob(self.source.name + ".backup-*")], [old_bytes])

        snapshot = change_review.review_snapshot(self.target)
        self.assertEqual([row["#"] for row in snapshot.pending], ["C42", "C2", "C1"])
        self.assertEqual([row["#"] for row in snapshot.reviewed], ["C4", "C3"])
        self.assertEqual(snapshot.pending[1]["How to check"], "Old check")
        self.assertEqual(snapshot.pending[2]["Urgency"], "after C2")
        self.assertIn("Read the new check", snapshot.pending[1]["Review log"])
        self.assertIn('# after showrunner: changes to review', snapshot.text)
        self.assertIn('showrunner: after\n', snapshot.text)
        self.assertEqual(snapshot.text.count('"/shared.md"'), 1)
        self.assertIn('"/old.md"', snapshot.text)
        self.assertIn('"/new.md"', snapshot.text)

        self.assertEqual(self.read_json(change_routing.delivery_path(self.links, self.target, "C42")),
                         {"waiting_why": "old state"})
        self.assertFalse(change_routing.delivery_path(self.links, self.source, "C1").exists())
        self.assertFalse(change_routing.delivery_path(self.links, self.source, "C9").exists())
        slots = change_routing.delivery_slots(change_routing.delivery_path(self.links, self.target, "C1"))
        self.assertEqual([intent.attempt for intent in slots.intents()], ["new-attempt"])
        duplicate = change_routing.delivery_slots(change_routing.delivery_path(self.links, self.target, "C2"))
        self.assertEqual(duplicate.waiting_why, "duplicate")
        self.assertIsInstance(duplicate.question, delivery_state.OpenQuestion)
        cleanup = change_review.PendingVerdictCleanup.for_row(self.links, self.target, "C3")
        self.assertEqual(change_review.PendingVerdictCleanup.load(cleanup.intent), replace(cleanup, verdict="fine"))
        page = change_page.page_at(self.links, "/abc123/changes.html")
        self.assertEqual((page.rows, page.review_list), (("C1", "C2", "C4"), self.target))
        self.assertEqual(page.token, "original-token")
        status = change_page.DeliveryStatus(self.links)
        self.assertEqual(status.closeout_fields(page, "C1"),
                         {"review_list": str(self.target), "row": "C1", "messages": ["kept"]})
        self.assertEqual(status.review_save_receipt(page, "C1").read_text(), "new-attempt\n")
        self.assertEqual(self.read_json(self.links / "console" / console.SEEN_NAME),
                         {"review": ["after/C42", "after/C1", "after/C2"]})
        self.assertFalse(self.unrouted_alert("C42").exists())
        self.assertEqual(self.read_json(self.unrouted_alert("C1")), {"sent": True, "last_try": 23})
        self.assertEqual(self.read_json(review_later.path()), {"after/C42": "old", "after/C1": "new", "after/C2": "duplicate"})
        self.assertFalse(urgency.queue_state_path("change-before").exists())
        self.assertEqual(self.read_json(urgency.queue_state_path("change-after")),
                         {"current": "C42", "ended": {"C2": "old", "C1": "new"}})
        self.assertEqual(self.read_json(urgency.queue_state_path("next-user")),
                         {"current": "C1", "source": "change-after"})
        self.assertEqual(self.read_json(scratch.holds_file()), {"/folder": {"task": "row:after-C2"}})
        self.assertEqual(change_review.pending(other)[0]["Urgency"], "after after/C1")

    def test_join_dry_run_reports_remaps_without_changing_files(self) -> None:
        self.seed_review_state()
        before = {path: path.read_bytes() if path.is_file() else None for path in self.root.rglob("*")}
        code, output, error = run("join-lists", "--from", "before", "--to", "after", "--dry-run")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([line for line in output.splitlines() if line.startswith(("keep ", "drop ", "renumber ", "join "))], [
            "renumber before/C1 -> after/C42",
            "join before/C9 -> after/C2",
            "join before/C40 -> after/C4",
            "drop after/C2 -> after/C2",
            "drop after/C4 -> after/C4",
            "drop after/C41 -> after/C2",
        ])
        self.assertIn("Rows kept: 3. Dropped: 3. Renumbered: 1. Held: 0.\n", output)
        self.assertIn(str(change_routing.delivery_path(self.links, self.target, "C42")), output)
        self.assertEqual({path: path.read_bytes() if path.is_file() else None for path in self.root.rglob("*")}, before)

    def test_join_holds_a_reviewed_duplicate_and_keeps_the_original_open(self) -> None:
        _ = change_review.record_verdict(self.target, "C2", "fine", date(2026, 11, 5), self.root / "new.md")
        cleanup = change_review.PendingVerdictCleanup.for_row(self.links, self.target, "C2")
        replace(cleanup, verdict="fine").save()
        delivery = change_routing.delivery_path(self.links, self.target, "C2")
        intent: change_page.StoredDeliveryIntent = {"attempt": "verdict-attempt", "state": "pending", "recipients": []}
        self.save_json(delivery, {"verdict": intent})

        for options in (("--dry-run",), ()):
            code, output, error = run("join-lists", "--from", "before", "--to", "after", *options)
            self.assertEqual((code, error), (0, ""))
            self.assertIn('held before/C9 ("") and after/C2 ("fine")\n', output)
            self.assertIn("join before/C9 -> after/C41\n", output)
            self.assertIn("Rows kept: 3. Dropped: 2. Renumbered: 1. Held: 1.\n", output)
        snapshot = change_review.review_snapshot(self.target)
        self.assertEqual([row["#"] for row in snapshot.pending], ["C42", "C41", "C1"])
        self.assertEqual(snapshot.pending[1]["How to check"], "Old check")
        self.assertEqual(snapshot.pending[1]["Review log"], "")
        row = next(row for row in snapshot.reviewed if row["#"] == "C2")
        self.assertEqual((row["Change"], row["Verdict"], row["Date"]), ("Same | words", "fine", "2026-11-05"))
        self.assertIn("Read the new check", row["Review log"])
        self.assertEqual(change_review.PendingVerdictCleanup.load(cleanup.intent), replace(cleanup, verdict="fine"))
        slots = change_routing.delivery_slots(delivery, strict=True)
        self.assertEqual([item.attempt for item in slots.intents()], ["verdict-attempt"])

    def test_join_holds_a_reviewed_duplicate_and_keeps_both_verdicts(self) -> None:
        _ = change_review.record_verdict(self.target, "C4", "still broken", date(2026, 11, 6), self.root / "new.md")

        code, output, error = run("join-lists", "--from", "before", "--to", "after")
        self.assertEqual((code, error), (0, ""))
        self.assertIn('held before/C40 ("works") and after/C4 ("still broken")\n', output)
        self.assertIn("Rows kept: 3. Dropped: 2. Renumbered: 2. Held: 1.\n", output)
        verdicts = [(row["#"], row["Verdict"], row["Date"]) for row in change_review.review_snapshot(self.target).reviewed
                    if row["Change"] == "Closed duplicate"]
        self.assertEqual(verdicts, [("C43", "works", "2026-11-03"), ("C4", "still broken", "2026-11-06")])

    def test_join_drops_a_duplicate_that_is_still_to_review(self) -> None:
        code, output, error = run("join-lists", "--from", "before", "--to", "after")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("drop after/C2 -> after/C2\n", output)
        self.assertIn("Rows kept: 3. Dropped: 3. Renumbered: 1. Held: 0.\n", output)
        snapshot = change_review.review_snapshot(self.target)
        self.assertEqual([row["#"] for row in snapshot.pending], ["C42", "C2", "C1"])
        self.assertEqual([row["#"] for row in snapshot.reviewed], ["C4", "C3"])
        self.assertIn("Read the new check", snapshot.pending[1]["Review log"])

    def test_join_carries_cells_from_a_dropped_duplicate(self) -> None:
        _ = self.target.write_text(self.target.read_text().replace(
            "| after C2 |", "| |").replace("| c15e81cb1cdd | |", "| c15e81cb1cdd | after C1 |"))
        for options in (("--dry-run",), ()):
            code, output, error = run("join-lists", "--from", "before", "--to", "after", *options)
            self.assertEqual((code, error), (0, ""))
            self.assertEqual([line for line in output.splitlines() if line.startswith("carry ")], [
                "carry image after/C2 -> after/C2",
                "carry urgency after/C2 -> after/C2",
                "carry review log after/C2 -> after/C2",
            ])
        row = change_review.review_snapshot(self.target).pending[1]
        self.assertEqual((row["#"], row["Image"], row["Urgency"]), ("C2", "c15e81cb1cdd", "after C1"))

    def test_join_preserves_a_nonempty_image_cell(self) -> None:
        _ = self.source.write_text(self.source.read_text().replace("| Old check | |", "| Old check | 123456789abc |"))

        code, output, error = run("join-lists", "--from", "before", "--to", "after")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("drop after/C2 -> after/C2\n", output)
        self.assertNotIn("carry image", output)
        self.assertEqual(change_review.review_snapshot(self.target).pending[1]["Image"], "123456789abc")

    def test_join_restores_list_and_delivery_files_if_the_staff_rename_fails(self) -> None:
        self.seed_review_state()
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        def fail_rename() -> None:
            self.assertFalse(self.source.exists())
            self.assertIn("| C1 | New change |", self.target.read_text())
            raise OSError("staff rename failed")

        with self.assertRaisesRegex(OSError, "staff rename failed"):
            change_review.rename_list("before", "after", fail_rename)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*")
                          if path.is_file() and not path.name.endswith(".lock")}, before)


class ChangeIdentityTests(unittest.TestCase):
    root: Path = Path()
    path: Path = Path()
    doc: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        register_list_keeper()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CHANGE_REVIEW_DIR": str(self.root), "REVIEW_LINKS_ROOT": str(self.root / "links"),
            "SHOWRUNNER_STATE_DIR": str(self.root / "list-state"),
            "NEXT_STATE_DIR": str(self.root / "next"), copy_record.ROOT_ENV: str(self.root / "scratch"),
            scratch.HOLDS_ENV: str(self.root / "holds.json")})))
        self.path = self.root / "change-review - natedev.md"
        top_doc = self.root / "top.md"
        self.doc = self.root / "child.md"
        for document in (top_doc, self.doc):
            _ = document.write_text(f"- **Change review:** `{self.path}`\n")
        top = fixture_member("showrunner", name="natedev", doc=staff.LiveDoc(remote.local_machine(), top_doc))
        child = fixture_member("showrunner", name="sdlc", parent=top.id,
                               doc=staff.LiveDoc(remote.local_machine(), self.doc))
        unit = fixture_member("unit", name="unit-board", parent=child.id)
        _ = self.path.write_text("---\nshowrunner: natedev\n---\n## To review\n\n"
            + "| # | Change | How to check | Production | Producer | Merged |\n"
            + "| --- | --- | --- | --- | --- | --- |\n"
            + f"| C1 | Unit change | Read it | {child.id} | {unit.id} | 2026-11-01 |\n"
            + "| C2 | Own change | Read it | | | 2026-11-02 |\n" + change_review.BODY[change_review.BODY.index("## Reviewed"):])

    def test_show_uses_the_unit_parent_and_the_list_owner_without_changing_queue_keys(self) -> None:
        before = self.path.read_bytes()
        queue = change_review.change_queue(self.path, self.doc)
        self.assertEqual([(entry.key, entry.item["#"]) for entry in queue.entries], [("C1", "sdlc/C1")])
        whole = change_review.change_queue(self.path, change_review.WholeReviewList.ALL_ROWS)
        self.assertEqual([entry.item["#"] for entry in whole.entries], ["sdlc/C1", "natedev/C2"])
        with mock.patch.object(change_review, "production_doc", return_value=self.doc):
            code, output, error = run("show", "--production", "sdlc", "--list", str(self.path))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.splitlines()[0], "Unit change")
        self.assertIn("  --row sdlc/C1", output.splitlines())
        self.assertEqual(self.path.read_bytes(), before)

    def test_verdict_accepts_both_forms_and_keeps_the_stored_row_identity(self) -> None:
        before = self.path.read_bytes()
        for identity in ("sdlc/C1", "natedev/C1"):
            for explicit in (False, True):
                with self.subTest(identity=identity, explicit=explicit):
                    _ = self.path.write_bytes(before)
                    arguments = ["verdict", "--production", "sdlc", "--row", identity, "--verdict", "works"]
                    if explicit:
                        arguments.extend(("--list", str(self.path)))
                    code, output, error = run(*arguments)
                    self.assertEqual((code, output, error), (0, "sdlc/C1 landed\n", ""))
                    self.assertEqual(change_review.review_rows(self.path)[-1]["#"], "C1")
                    self.assertNotIn("sdlc/C1", self.path.read_text())
                    self.assertEqual(run(*arguments), (0,
                        f"sdlc/C1 already has this verdict ({change_review.today()}); the list is unchanged\n"
                        + "sdlc/C1 landed\n", ""))

    def test_verdict_resolves_the_displayed_id_from_the_selected_legacy_list(self) -> None:
        legacy = self.root / "legacy-review.md"
        _ = self.path.rename(legacy)
        _ = self.doc.write_text(f"- **Change review:** `{legacy}`\n")
        selected = change_review.scope_list(self.doc)
        queue = change_review.change_queue(selected, self.doc)
        self.assertEqual(queue.entries[0].item["#"], "sdlc/C1")
        self.assertEqual(run("verdict", "--production", "sdlc", "--row", "sdlc/C1", "--verdict", "works"),
                         (0, "sdlc/C1 landed\n", ""))
        self.assertEqual(change_review.review_rows(legacy)[-1]["#"], "C1")
        self.assertFalse(self.path.exists())

    def test_qualified_verdict_skips_an_unrelated_list_with_invalid_utf8(self) -> None:
        broken = self.root / "change-review - unrelated.md"
        _ = broken.write_bytes(b"\xff")
        code, output, error = run("verdict", "--production", "sdlc", "--row", "sdlc/C1", "--verdict", "works")
        self.assertEqual((code, output), (0, "sdlc/C1 landed\n"))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"change review: {broken}:", error)
        self.assertEqual(change_review.review_rows(self.path)[-1]["#"], "C1")
        self.assertEqual(broken.read_bytes(), b"\xff")

    def test_mark_important_resolves_the_selected_legacy_list_for_the_current_showrunner(self) -> None:
        legacy = self.root / "legacy-review.md"
        _ = self.path.rename(legacy)
        _ = self.doc.write_text(f"- **Change review:** `{legacy}`\n")
        session = next(member.current_session for member in staff.snapshot().rows if member.name == "sdlc")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": session}):
            code, output, error = run("mark-important", "--row", "sdlc/C1")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("C1", output)
        row = next(item for item in change_review.pending(legacy) if item["#"] == "C1")
        self.assertEqual(urgency.parse_cell(row[change_review.URGENCY])[0].level, urgency.USER)
        self.assertFalse(self.path.exists())

    def test_a_repeated_number_refuses_an_ambiguous_display_id(self) -> None:
        other = self.root / "change-review - earlier.md"
        _ = other.write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(change_review.ChangeReviewError, "matches several lists"):
            _ = change_review.resolve_row("sdlc/C1", production="sdlc")
        target = change_review.resolve_row("sdlc/C1", review_list=self.path)
        self.assertEqual((target.path, target.row), (self.path, "C1"))

    def test_add_keeps_the_legacy_prerequisite_identity_relative_to_the_receiving_list(self) -> None:
        legacy = self.root / "legacy-review.md"
        rows = self.path.read_text().replace("| C1 |", "| C41 |")
        _ = self.path.write_text(rows)
        _ = legacy.write_text(rows)
        _ = self.doc.write_text(f"- **Change review:** `{legacy}`\n")
        code, output, error = run_with_image("add", "--production", "sdlc", "--repo", str(self.root),
                                  "--change", "After the legacy row", "--check", "Read", "--see", "Text",
                                  "--urgency", "blocks", "--after", "sdlc/C41")
        self.assertEqual((code, output), (0, "C42\n"), error)
        added = next(row for row in change_review.pending(self.path) if row["#"] == "C42")
        self.assertEqual(urgency.parse_cell(added[change_review.URGENCY])[1], "legacy-review/C41")
        self.assertEqual(legacy.read_text(), rows)
        queue = change_review.change_queue(legacy, self.doc)
        keys = {entry.key: entry.after for entry in queue.entries}
        self.assertIn("C41", keys)
        self.assertIn("natedev/C41", keys)
        self.assertEqual(keys["natedev/C42"], "C41")
        ordered = [entry.key for entry in urgency.queue_order(queue.entries, queue.name)]
        self.assertLess(ordered.index("C41"), ordered.index("natedev/C42"))

    def test_row_edits_and_prerequisites_accept_the_responsible_showrunner_id(self) -> None:
        for action, arguments in (("edit", ("--change", "Edited", "--check", "Read", "--see", "Text")),
                                  ("mark-important", ()), ("set-kind", ("--kind", "Read only"))):
            with self.subTest(action=action):
                code, _, error = run_with_image(action, "--production", "sdlc", "--list", str(self.path),
                                     "--row", "sdlc/C1", *arguments)
                self.assertEqual((code, error), (0, ""))
                self.assertIn("C1", [row["#"] for row in change_review.pending(self.path)])
                self.assertNotIn("sdlc/C1", self.path.read_text())
        code, output, error = run_with_image("add", "--production", "sdlc", "--list", str(self.path),
                                  "--change", "After it", "--check", "Read", "--see", "Text", "--after", "sdlc/C1")
        self.assertEqual((code, output, error), (0, "C3\n", ""))
        self.assertIn("after C1", change_review.pending(self.path)[-1]["Urgency"])


def _moved_log_keys(item: list_records.ListItem, old: str, new: str) -> list_records.ListItem:
    """Return the item with one review key moved in its review link log events."""
    def moved(entry: list_records.ItemChange) -> list_records.ItemChange:
        if not isinstance(event := entry.what, list_records.ReviewLinksChanged):
            return entry
        return replace(entry, what=list_records.ReviewLinksChanged(
            event.action, tuple(new if key == old else key for key in event.keys)))
    return replace(item, log=tuple(map(moved, item.log)))


class ActionTest(unittest.TestCase):
    """add, show, verdict and list-path, on a Hana-shaped list and on a list not yet written."""

    path: Path = Path()
    fresh: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=os.environ["CHANGE_REVIEW_DIR"])
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            copy_record.ROOT_ENV: str(root / "scratch"),
            scratch.HOLDS_ENV: str(root / "holds.json"),
            "SHOWRUNNER_STATE_DIR": str(root / "list-state"),
            "CHANGE_REVIEW_DIR": str(root),
        })))
        self.path = root / "change-review.md"
        _ = self.path.write_text(LIST, encoding="utf-8")
        self.fresh = root / "change-review" / "change-review - natedev.md"

    def moved_work(self) -> list_records.ListItem:
        list_settings.write_routes(list_records.folder(KEEPER_ID), {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        original = self.path.read_bytes()
        self.addCleanup(lambda: self.assertEqual(self.path.read_bytes(), original))
        return the_list.add(KEEPER_ID, "Check the panel", owner=staff.StaffId(DEMO_ID), source="test", changes={})

    def test_resume_item_request(self) -> None:
        from contextvars import Context

        work = self.moved_work()
        line = replace(GRID, image=fixture_image(), work_item=change_review.WorkListItem(work.id))
        merge = "b" * 40
        request = "a" * 32
        def publish(request_id: str) -> list[str]:
            return change_review.append_rows(self.path, [line, line], change_review.today(), merge, PRODUCTION,
                producers=[staff.StaffId(DEMO_ID)] * 2, record=staff.snapshot(), request_id=request_id,
                automatic_image="same-shot", bind_items=True)

        save = the_list.save_item
        def stop(store: record_store.NumberedRecords, item: list_records.ListItem) -> None:
            if len(item.reviews) == 2:
                raise OSError("second save")
            save(store, item)

        with mock.patch.object(the_list, "save_item", new=stop), self.assertRaisesRegex(OSError, "second save"):
            _ = publish(request)
        first, = list_records.load(KEEPER_ID, work.id).reviews
        edited = replace(line, change="Use the blue panel")
        _ = change_review.edit_row(self.path, first, edited, change_review.today(), PRODUCTION)
        before = list_records.load(KEEPER_ID, work.id)
        rows = Context().run(publish, "f" * 32)
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(tuple(map(change_review.row_id, rows)), saved.reviews)
        self.assertEqual(saved.reviews, (first, first + "-2"))
        self.assertEqual(list_records.item_reports(saved), (before.report,
            list_records.ListReport(list_records.ReportKind.CHANGE, first + "-2", line.change, request)))
        for i, key in enumerate(saved.reviews, 1):
            details = cast(new_records.ChangeDetails, saved.record_details[key])
            self.assertEqual((details["merge"], details["request"], details.get("entry")), (merge, request, i))
        self.assertEqual(replace(saved, reviews=before.reviews, later_reports=before.later_reports,
                                 record_details=before.record_details), before)
        with self.assertRaisesRegex(change_review.ChangeReviewError, "already saved"):
            _ = Context().run(publish, request)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        self.assertEqual(run("clear-item", "--list", str(self.path), "--item", work.id, "--row", first)[0], 0)
        self.assertEqual(change_review.unbound_rows([self.path], merge), [first])

    def test_add_prints_the_key_that_edit_accepts(self) -> None:
        work = self.moved_work()
        selection = ("--production", DOC, "--list", str(self.path))
        code, output, error = run_with_image("add", *selection, "--change", "Show the panel", "--check", "Open the page",
                                             "--see", "The panel", "--item", work.id)
        self.assertEqual(code, 0, error)
        key = output.strip()
        self.assertEqual(list_records.load(KEEPER_ID, work.id).reviews, (key,))
        code, _, error = run_with_image("edit", *selection, "--row", key, "--change", "Show the blue panel",
                                        "--check", "Open the page", "--see", "The blue panel")
        self.assertEqual(code, 0, error)
        self.assertEqual(item_changes.cells(list_records.load(KEEPER_ID, work.id), key)["Change"], "Show the blue panel")

    def test_commit_entry_number(self) -> None:
        work = self.moved_work()
        image = fixture_image()
        line = f"{SEE} | image {image}"
        message = f"Test the panel\n\nChange-Review-Item: {work.id}\n{line}\n{line}"
        commit = change_review.Commit("f" * 40, "Test the panel", message, (), 0)
        record = staff.snapshot()
        first, second = change_review.publication_changes([commit], PRODUCTION, record=record,
            known_producer=staff.StaffId(DEMO_ID), recorded_producers={})
        merge = "b" * 40
        for selected in ([second], [first, second]):
            _ = change_review.append_rows(self.path, selected, change_review.today(), merge, PRODUCTION,
                record=record, bind_items=True, merge_changes=[first, second])
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual([(saved.record_details[key].get("entry"), saved.record_details[key].get("request"))
                          for key in saved.reviews], [(2, commit.sha), (1, commit.sha)])
        self.assertEqual([report.submission_scope for report in list_records.item_reports(saved)], [commit.sha] * 2)

        merge = "c" * 40
        first = replace(first, item=replace(first.item, change="Show the panel"))
        second = replace(second, item=replace(second.item, change="Hide the panel"))

        def publish(selection: list[change_review.PublicationChange]) -> list[str]:
            return change_review.append_rows(self.path, selection, change_review.today(), merge, PRODUCTION,
                record=record, bind_items=True, merge_changes=[first, second])

        folder = change_routing.review_root() / ".change-publication"
        # The tests of this module share one review root.
        earlier_journals = set(folder.glob("*.json"))
        with (mock.patch.object(the_list, "save_item", side_effect=OSError("before save")),
              self.assertRaisesRegex(OSError, "before save")):
            _ = publish([first, second])
        journal, = set(folder.glob("*.json")) - earlier_journals
        later, = publish([second])
        partial = cast(dict[str, object], json.loads(journal.read_text()))
        self.assertNotIn("complete", partial)
        changed = replace(first, item=replace(first.item, change="Open the panel"))
        earlier, = publish([changed])
        base = change_review.row_id(earlier)
        self.assertEqual(change_review.row_id(later), base + "-2")
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual([item_changes.cells(saved, key)["Change"] for key in (base, base + "-2")],
                         ["Open the panel", "Hide the panel"])
        self.assertEqual(set(folder.glob("*.json")) - earlier_journals, {journal})
        completed = cast(dict[str, object], json.loads(journal.read_text()))
        self.assertIs(completed.pop("complete"), True)
        self.assertEqual(completed["reported_warnings"], partial["reported_warnings"])
        self.assertEqual([binding["row"] for binding in cast(list[dict[str, str]], completed["bindings"])],
                         [base, base + "-2"])
        self.assertEqual(publish([changed]), [])
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        self.assertEqual(list(map(change_review.row_id, publish([first, second]))), [base, base + "-2"])
        self.assertEqual(set(folder.glob("*.json")), earlier_journals)

    def test_second_line_of_a_moved_merge(self) -> None:
        """A merge from before the move can still get its next line, and a line that the item holds gets no second row."""
        work = self.moved_work()
        # No commit has this hash, so the words show which line the change covers.
        merge = "b" * 40
        key = item_changes.row_key(self.path, "C4136")
        _ = item_changes.save(self.path, work.id, "Open the panel", {"request": "", "listing": self.path.name,
            "merge": merge[:8], "live": "2026-12-21 13:58", "check": "Open", "image": "", "production": DEMO_ID,
            "producer": DEMO_ID, "urgency": "", "from_record": False}, False, key=key)
        store = list_records.item_store(KEEPER_ID)
        with store.locked():
            held = list_records.load(KEEPER_ID, work.id)
            # The move gives a change from a table no entry number.
            details = {name: value for name, value in held.record_details[key].items() if name != "entry"}
            the_list.save_item(store, replace(held, record_details={**held.record_details, key: details}))
        image = fixture_image()
        lines = "\n".join(f"Change-Review: {words} | Open | Panel | image {image}" for words in ("Open the panel", "Hide the panel"))
        commit = change_review.Commit("f" * 40, "Test the panel", f"Test the panel\n\nChange-Review-Item: {work.id}\n{lines}", (), 0)
        record = staff.snapshot()
        changes = change_review.publication_changes([commit], PRODUCTION, record=record,
            known_producer=staff.StaffId(DEMO_ID), recorded_producers={})
        live: dict[str, Visible] = {}

        def publish() -> list[str]:
            return change_review.append_rows(self.path, changes, change_review.today(), merge, PRODUCTION,
                record=record, bind_items=True, merge_changes=changes, live=live)

        added, = publish()
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual([item_changes.cells(saved, name)["Change"] for name in saved.reviews],
                         ["Open the panel", "Hide the panel"])
        self.assertEqual(live.keys(), {"C4136", change_review.row_id(added)})
        self.assertEqual(publish(), [])
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)

    def test_a_second_add_of_one_merge_names_the_row(self) -> None:
        work = self.moved_work()
        line = replace(GRID, image=fixture_image(), work_item=change_review.WorkListItem(work.id))

        def publish(request: str) -> list[str]:
            return change_review.append_rows(self.path, [line], change_review.today(), "b" * 40, PRODUCTION,
                producers=[staff.StaffId(DEMO_ID)], record=staff.snapshot(), request_id=request, bind_items=True)

        row, = publish("a" * 32)
        saved = list_records.load(KEEPER_ID, work.id)
        with self.assertRaisesRegex(change_review.ChangeReviewError,
                                    f"{change_review.row_id(row)} already holds that change from merge b"):
            _ = publish("c" * 32)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        _ = change_review.withdraw_row(self.path, change_review.row_id(row), "Wrong panel", datetime.now(UTC), PRODUCTION)
        with self.assertRaisesRegex(change_review.ChangeReviewError, "the add request is already saved"):
            _ = publish("a" * 32)
        self.stopped_publication(change_review.row_id(row), "a" * 32)
        self.assertEqual(list(map(change_review.row_id, publish("a" * 32))), [change_review.row_id(row)])

    def stopped_publication(self, key: str, request: str) -> None:
        """Save the journal of a publication that wrote its row and stopped before its end."""
        journal = change_routing.review_root() / ".change-publication" / "stopped.json"
        _ = journal.write_text(json.dumps({"bindings": [{"row": key, "entry": 1, "request": request,
                                                         "merged": "b" * 40, "image": ""}], "reported_warnings": []}))

    def test_a_withdrawn_entry_does_not_answer_a_record_of_another_item(self) -> None:
        wrong = self.moved_work()
        right = the_list.add(KEEPER_ID, "Check the menu", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        def publish(*items: list_records.ListItem) -> list[str]:
            changes = [change_review.PublicationChange(Visible("Show the panel", delivery_store.ENTRY_CHECK, "Panel",
                from_record=True, work_item=change_review.WorkListItem(item.id)), change_review.UnresolvedSource(),
                staff.StaffId(DEMO_ID), "a" * 40, "", entry=number) for number, item in enumerate(items, 1)]
            return list(map(change_review.row_id, change_review.append_rows(self.path, changes, change_review.today(),
                "b" * 40, PRODUCTION, record=staff.snapshot(), bind_items=True, merge_changes=changes)))

        key, = publish(wrong)
        _ = change_review.withdraw_row(self.path, key, "Wrong item", datetime.now(UTC), PRODUCTION)
        item_changes.transfer(self.path, key, right.id)
        self.assertEqual(publish(wrong), [])
        item_changes.transfer(self.path, key, wrong.id)
        self.stopped_publication(key, "a" * 40)
        self.assertEqual(publish(right, wrong), [key.replace(wrong.id, right.id)])
        self.assertEqual(publish(right, wrong), [])
        self.assertEqual(item_changes.cells(list_records.load(KEEPER_ID, wrong.id), key)["Verdict"], change_review.WITHDRAWN)

    def test_a_scan_adds_a_change_again_after_a_take_back_and_not_after_a_person_withdrew_it(self) -> None:
        work = self.moved_work()
        line = Visible("Show the panel", delivery_store.ENTRY_CHECK, "Panel", from_record=True,
                       work_item=change_review.WorkListItem(work.id))
        change = change_review.PublicationChange(line, change_review.UnresolvedSource(), staff.StaffId(DEMO_ID),
                                                 "a" * 40, "", pair_source="a" * 40, entry=1)

        def publish(entry: change_review.PublicationChange = change) -> tuple[list[str], set[str]]:
            live: dict[str, Visible] = {}
            settled: list[change_review.PublicationChange] = []
            rows = change_review.append_rows(self.path, [entry], change_review.today(), "b" * 40, PRODUCTION, live=live,
                record=staff.snapshot(), bind_items=True, merge_changes=[entry], settled=settled)
            self.assertEqual(settled, [entry])
            return [change_review.row_id(row) for row in rows], set(live)

        (key,), _ = publish()
        # The edited words no longer match the words of the commit.
        _ = change_review.edit_row(self.path, key, replace(line, change="Show the new panel"), change_review.today(), PRODUCTION)
        _ = change_review.withdraw_row(self.path, key, "Wrong panel", datetime.now(UTC), PRODUCTION)
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(publish(), ([], set()))
        self.assertEqual(publish(replace(change, entry_fill=True)), ([], set()))
        self.stopped_publication(key, "a" * 40)
        self.assertEqual(publish(), ([], set()))
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        change_review.reopen_row(self.path, key, "Right panel", datetime.now(UTC), PRODUCTION)
        self.assertEqual(change_review.remove_changes("b" * 40, PRODUCTION), [key])
        self.assertEqual(publish(), ([key + "-2"], {key + "-2"}))
        self.assertEqual(publish(), ([], {key + "-2"}))
        change_review.reopen_row(self.path, key, "Right panel", datetime.now(UTC), PRODUCTION)
        _ = change_review.withdraw_row(self.path, key, "Wrong panel", datetime.now(UTC), PRODUCTION)
        self.assertEqual(publish(), ([], {key + "-2"}))

    def test_withdrawn_publication_retry(self) -> None:
        work = self.moved_work()
        path = self.path.with_name("change-review - linus.md")
        merge = "ab17f51a"
        stamp = "2026-12-21 13:58"
        merged = f"{stamp} · {merge}"
        line = Visible("Show the panel", delivery_store.ENTRY_CHECK, "Panel", from_record=True,
                       work_item=change_review.WorkListItem(work.id))
        key = item_changes.row_key(path, "C4136")
        _ = item_changes.save(path, work.id, line.change, {"request": "", "listing": path.name, "merge": merge,
            "live": stamp, "check": line.how(), "image": "", "production": DEMO_ID, "producer": DEMO_ID,
            "urgency": "", "from_record": True, "withdrawn": True,
            "verdict": {"words": change_review.WITHDRAWN, "date": "2026-12-21"}}, False, key=key)
        journal = change_routing.review_root() / ".change-publication" / "previous.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text(json.dumps({"bindings": [{"row": "C4136", "entry": 0, "request": "",
            "merged": merged, "image": ""}], "reported_warnings": []}))

        def publish() -> str:
            change = change_review.PublicationChange(line, change_review.UnresolvedSource(), staff.StaffId(DEMO_ID),
                                                     "a" * 40, "", entry=1)
            row, = change_review.append_rows(path, [change], change_review.today(), merge, PRODUCTION,
                                              record=staff.snapshot(), bind_items=True, merge_changes=[change])
            return change_review.row_id(row)

        before = the_list.change_item_records()
        self.assertEqual(publish(), "C4136")
        self.assertEqual(the_list.change_item_records(), before)
        completed = cast(dict[str, object], json.loads(journal.read_text()))
        self.assertIs(completed.get("complete"), True)
        self.assertEqual(completed["bindings"], [{"row": "C4136", "entry": 0, "request": "",
                                                  "merged": merged, "image": ""}])
        native = publish()
        self.assertEqual(change_review.remove_changes(merge, PRODUCTION), [native])
        self.assertEqual(publish(), native + "-2")
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(item_changes.cells(saved, native)["Verdict"], change_review.WITHDRAWN)
        self.assertEqual(saved.reviews, (key, native, native + "-2"))

    def test_dated_fault_history(self) -> None:
        work = self.moved_work()
        words = "not works: The light stays off."
        verdict: new_records.ChangeVerdict = {"words": words, "date": "2026-12-01"}
        stamp = datetime.now(UTC).replace(microsecond=0)
        for action in ("reopen", "withdraw", "timed"):
            key = item_changes.save(self.path, work.id, action, {"request": action, "listing": self.path.name,
                "merge": "", "live": "2026-11-30", "check": "Check.", "image": "", "production": DEMO_ID,
                "producer": DEMO_ID, "urgency": "", "from_record": False, "verdict": verdict}, False)["#"]
            if action == "timed":
                change_review.record_review_log(self.path, key, words, PRODUCTION, "nate", event_time=stamp)
            row = item_changes.cells(list_records.load(KEEPER_ID, work.id), key)
            if action == "withdraw":
                self.assertTrue(change_review.withdraw_row(self.path, key, "Old", stamp, PRODUCTION))
            else:
                for _ in range(2):
                    change_review.reopen_linked_fault(self.path, row, PRODUCTION)
            saved = list_records.load(KEEPER_ID, work.id)
            self.assertEqual(saved.record_details[key].get("earlier_verdicts"), [verdict])
            cells = item_changes.cells(saved, key)
            events = review_events.decode(cells["Review log"])
            if action == "withdraw":
                prior, withdrawal = events
                self.assertEqual((prior.time, prior.who), (stamp, withdrawal.who))
            else:
                prior, = events
                self.assertEqual(change_review.current_verdict(cells).words, words)
                self.assertEqual(change_review.linked_verdict_words(cells), words)
            if action == "timed":
                self.assertEqual((prior.time, prior.who, prior.words), (stamp, "nate", words))
            else:
                self.assertGreaterEqual(prior.time, stamp)
                self.assertEqual(prior.words, f"Previous verdict (2026-12-01) — {words}")

    def test_item_validation_retry(self) -> None:
        work = self.moved_work()
        attempt = "current"
        validation: new_records.ChangeValidation = {"attempt": attempt, "feedback": "Check again.", "state": "sent",
                                                   "recipients": [DEMO_ID]}
        key = item_changes.save(self.path, work.id, "Check the light", {"request": "first", "listing": self.path.name,
            "merge": "", "live": "2026-12-22", "check": "Check the light.", "image": "", "production": DEMO_ID,
            "producer": DEMO_ID, "urgency": "", "from_record": False, "validation": validation}, False)["#"]
        root = Path(os.environ["REVIEW_LINKS_ROOT"])
        delivery = change_routing.delivery_path(root, self.path, key)
        delivery.parent.mkdir(parents=True, exist_ok=True)
        _ = delivery.write_text(json.dumps({"validation": {**validation, "attempt": "old"}}))
        batch = self.path.parent / "batch.json"
        entry = {"list": str(self.path), "production": DOC, "op": "verdict", "row": key, "verdict": "works"}
        _ = batch.write_text(json.dumps([entry | {"validation": "old"}]))
        before = list_records.load(KEEPER_ID, work.id)
        self.assertIsInstance(change_review.save_verdict(self.path, key, "works", PRODUCTION, validation_id="old"),
                              change_review.VerdictRefused)
        with self.assertRaisesRegex(change_review.ChangeReviewError, "does not match"):
            _ = change_review.batch(batch)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), before)
        words = "not works: No light."
        review_later.save(key, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))

        def check() -> change_review.VerdictSaved | change_review.VerdictRefused:
            return change_review.save_verdict(self.path, key, words, PRODUCTION, validation_id=attempt)

        with (mock.patch.object(the_list, "save_change_text", side_effect=OSError("before save")),
              self.assertRaisesRegex(OSError, "before save")):
            _ = check()
        self.assertEqual(list_records.load(KEEPER_ID, work.id), before)
        with (mock.patch.object(review_later, "cleared", side_effect=OSError("after save")),
              self.assertRaisesRegex(OSError, "after save")):
            _ = check()
        self.assertIn(key, review_later.times())
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(saved.record_details[key].get("validation"),
                         {**validation, "completed_validation": attempt, "result": words})
        self.assertIsNone(item_changes.pending_validation(cast(new_records.ChangeDetails, saved.record_details[key])))
        self.assertIn("No light.", item_changes.cells(saved, key)["Review log"])
        event, = review_events.decode(item_changes.cells(saved, key)["Review log"])
        self.assertEqual(event.feedback_request_id, change_review.LIST_VERDICT_MARK + attempt)

        result = check()
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertEqual(check(), result)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        self.assertNotIn(key, review_later.times())
        self.assertIsNone(delivery_state.read_fields(delivery)["validation"])
        conflict = change_review.save_verdict(self.path, key, "works", PRODUCTION, validation_id=attempt)
        self.assertIsInstance(conflict, change_review.VerdictRefused)
        self.assertIn(words, cast(change_review.VerdictRefused, conflict).reason)

        def next_check(item: list_records.ListItem, key: str) -> list_records.ListItem:
            details = cast(new_records.ChangeDetails, item.record_details[key]).copy()
            assert "validation" in details
            details["earlier_validations"] = [details["validation"]]
            details["validation"] = {**validation, "attempt": "next"}
            return replace(item, record_details={**item.record_details, key: details})

        item_changes.edit_change(self.path, key, next_check)
        review_later.save(key, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))
        before = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(check(), result)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), before)
        self.assertIn(key, review_later.times())
        _ = batch.write_text(json.dumps([entry | {"validation": "next", "verdict": words}]))
        self.assertEqual(change_review.batch(batch), result.lines)
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertEqual(change_review.batch(batch), result.lines)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)
        self.assertNotIn(key, review_later.times())

    def test_resume_batch_reports(self) -> None:
        from contextvars import Context

        work = self.moved_work()
        line = replace(GRID, image=fixture_image(), work_item=change_review.WorkListItem(work.id))
        rows = change_review.append_rows(self.path, [line, line, line, line], change_review.today(), "", PRODUCTION,
            producers=[staff.StaffId(DEMO_ID)] * 4, record=staff.snapshot(), request_id="e" * 32, bind_items=True)
        first, second, third, fourth = map(change_review.row_id, rows)
        validation = {"attempt": "current", "state": "sent", "feedback": "Read.", "recipients": [DEMO_ID]}
        def seed(item: list_records.ListItem, key: str) -> list_records.ListItem:
            details = {**item.record_details[key], "validation": validation}
            return replace(item, record_details={**item.record_details, key: details})
        for key in (third, fourth):
            item_changes.edit_change(self.path, key, seed)
            # A check that waits always has its delivery file.
            delivery = change_routing.delivery_path(change_routing.review_root(), self.path, key)
            delivery.parent.mkdir(parents=True, exist_ok=True)
            _ = delivery.write_text(json.dumps({"validation": validation}))
            review_later.save(key, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))
        batch = self.path.parent / "batch.json"
        entry = {"list": str(self.path), "production": DOC, "op": "verdict"}
        _ = batch.write_text(json.dumps([entry | {"row": first, "verdict": "not works: Red."},
                                        entry | {"row": second, "verdict": "not works: Blue."},
                                        entry | {"row": third, "verdict": "works", "validation": "current"},
                                        entry | {"row": fourth, "verdict": "works", "validation": "current"}]))
        file_report = the_list.file_change_verdict_report
        def stop(identity: str, key: str, words: str, *, title: str, keyed_verdict: bool = False
                 ) -> list_destination.ListDestination | investigation.NoListDestination:
            if key == first:
                raise OSError("first report")
            return file_report(identity, key, words, title=title, keyed_verdict=keyed_verdict)
        clear = review_later.cleared

        @contextmanager
        def interrupt(key: str) -> Generator[None]:
            if key == third:
                raise OSError("validation stopped")
            with clear(key):
                yield

        with (mock.patch.object(the_list, "file_change_verdict_report", new=stop),
              mock.patch.object(review_later, "cleared", new=interrupt),
              self.assertRaisesRegex(change_review.ChangeReviewError, "first report")):
            _ = change_review.batch(batch)
        partial = list_records.load(KEEPER_ID, work.id)

        def check_faults(item: list_records.ListItem) -> None:
            for key, words in ((first, "not works: Red."), (second, "not works: Blue.")):
                event, = review_events.decode(item_changes.cells(item, key)["Review log"])
                self.assertEqual(event.words, words)
                self.assertTrue(event.feedback_request_id.startswith(change_review.LIST_VERDICT_MARK))
                self.assertEqual(list_records.change_verdicts(item, key), ())

        check_faults(partial)
        self.assertIn(third, review_later.times())
        self.assertNotIn(fourth, review_later.times())
        completed = {**validation, "completed_validation": "current", "result": "works"}
        for key in (third, fourth):
            self.assertEqual(partial.record_details[key].get("validation"), completed)
            self.assertEqual(change_review.linked_verdict_for_attempt(item_changes.cells(partial, key), "current"), "works")
        _ = Context().run(change_review.batch, batch)
        saved = list_records.load(KEEPER_ID, work.id)
        self.assertNotIn(third, review_later.times())
        self.assertEqual(saved.record_details[third].get("validation"), completed)
        check_faults(saved)
        _ = Context().run(change_review.batch, batch)
        self.assertEqual(list_records.load(KEEPER_ID, work.id), saved)

    def test_add_retry_keeps_the_original_staff_requester(self) -> None:
        caller = fixture_member("producer", name="change-caller")
        retry_caller = fixture_member("producer", name="change-retry-caller")
        arguments = ("add", "--production", DOC, "--list", str(self.path), "--change", "New change",
                     "--check", "Read", "--see", "Result", "--request-id", "b" * 32, "--image", fixture_image())
        with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": caller.current_session}),
              mock.patch.object(the_list, "add_change_item", side_effect=OSError("The List write failed."))):
            status, _, warning = run(*arguments)
        self.assertEqual(status, 0)
        self.assertIn("The List write failed.", warning)
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": retry_caller.current_session}):
            self.assertEqual(run(*arguments), (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        item = list_records.load(KEEPER_ID, row[change_review.ITEM])
        self.assertEqual(item.requested_by, caller.id)
        self.assertEqual(next(the_list.log_field_changes(item))["requested_by"], caller.id)

    def test_add_refuses_an_unresolved_staff_session_before_publication(self) -> None:
        before = self.path.read_bytes()
        arguments = ("add", "--production", DOC, "--list", str(self.path), "--change", "New change",
                     "--check", "Read", "--see", "Result", "--image", fixture_image())
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": str(UUID(int=1))}):
            result = run(*arguments)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(the_list.records(KEEPER_ID), [])
        self.assertEqual(result, (1, "", "The Change-Review session has no staff row.\n"))

    def test_add_and_edit_hold_a_draft_and_store_the_revision(self) -> None:
        for action in ("add", "edit"):
            with self.subTest(action=action):
                command = (action, "--production", DOC, "--list", str(self.path),
                           "--change", "Keep the icons visible", "--see", "Both icons stay visible.")
                if action == "edit":
                    command += ("--row", "C76")
                before = self.path.read_bytes()
                code, _, errors = run_with_image(*command, "--check", "Read /tmp/icons.png.")
                self.assertEqual(code, 1)
                self.assertIn("Revise the change draft. omit-file-path: /tmp/icons.png", errors)
                self.assertEqual(self.path.read_bytes(), before)
                code, _, errors = run_with_image(*command, "--check", "Open the panel.")
                self.assertEqual(code, 0, errors)
                self.assertIn("Keep the icons visible", self.path.read_text())

    def test_a_fixed_rule_refusal_of_a_change_is_its_one_refusal(self) -> None:
        command = ("add", "--production", DOC, "--list", str(self.path), "--image", fixture_image(),
                   "--change", "Keep the icons visible", "--see", "Both icons stay visible.")
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with mock.patch.object(review, "review_question", return_value=refused) as reader:
            code, _, errors = run(*command, "--check", "Read /tmp/icons.png.")
            self.assertEqual(code, 1)
            self.assertIn("omit-file-path: /tmp/icons.png", errors)
            self.assertIn("Name the panel.", errors)
            code, _, errors = run(*command, "--check", "Open the panel.")
            self.assertEqual(code, 0, errors)
            reader.assert_called_once()

    def test_change_add_accepts_a_repeat_after_model_feedback(self) -> None:
        command = ("add", "--production", DOC, "--list", str(self.path), "--image", fixture_image(),
                   "--change", "Keep the icons visible", "--see", "Both icons stay visible.")
        check = "Open the panel."
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with mock.patch.object(review, "review_question", return_value=refused) as reader:
            for retry in (check, "Open the layout panel."):
                with self.subTest(retry=retry):
                    original = self.path.read_bytes()
                    reader.reset_mock()
                    code, _, errors = run(*command, "--check", check)
                    self.assertEqual(code, 1)
                    self.assertIn("Name the panel.", errors)
                    self.assertEqual(self.path.read_bytes(), original)
                    code, output, errors = run(*command, "--check", retry)
                    self.assertEqual(code, 0, errors)
                    reader.assert_called_once()
                    row = next(row for row in change_review.pending(self.path) if row["#"] == output.strip())
                    self.assertIn(retry, row[change_review.CHECK])

    def test_change_add_refusals_use_the_explicit_request_id_and_keep_the_review_key(self) -> None:
        command = ("add", "--production", DOC, "--list", str(self.path),
                   "--change", "Keep the icons visible", "--see", "Both icons stay visible.")
        original = self.path.read_bytes()
        refused = review.QuestionReviewFailed("", ("Name the panel.",))
        with mock.patch.object(review, "review_question", return_value=refused) as reader:
            request = "a" * 32
            code, _, errors = run_with_image(*command, "--check", "Open the panel.", "--request-id", request)
            self.assertEqual(code, 1)
            self.assertIn("Name the panel.", errors)
            self.assertIn(f"Repeat the add with --request-id {request}.", errors)
            other = "1" * 32
            code, _, errors = run_with_image(*command, "--check", "Open the other panel.", "--request-id", other)
            self.assertEqual(code, 1)
            self.assertIn(f"Repeat the add with --request-id {other}.", errors)
            self.assertEqual(self.path.read_bytes(), original)
            code, _, errors = run_with_image(*command, "--check", "Open the layout panel.", "--request-id", request)
            self.assertEqual(code, 0, errors)
            keys = [cast(review.QuestionKey, call.args[0]) for call in reader.call_args_list]
        expected = review.QuestionKey(f"change/{self.path.resolve()}/add", "")
        self.assertEqual(keys, [expected, expected])
        self.assertEqual([key.refusal_scope for key in keys], [request, other])
        self.assertIn("Open the layout panel.", self.path.read_text())

    def test_add_requires_an_image_and_adds_the_image_column_to_a_list(self) -> None:
        original = """## To review

| # | Change | Merged |
| --- | --- | --- |
"""
        _ = self.path.write_text(original, encoding="utf-8")
        arguments = ("add", "--production", DOC, "--repo", str(self.path.parent), "--list", str(self.path),
                     "--change", "Manual change", "--check", "Read", "--see", "Result")
        code, output, error = run(*arguments)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("a visible row requires an image", error)
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

        image = fixture_image()
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(run(*arguments, "--image", image), (0, "C1\n", ""))
        row, = change_review.pending(self.path)
        self.assertRegex(row.pop(change_review.ADD_REQUEST), r"^[0-9a-f]{32}$")
        self.assertEqual(row, {"#": "C1", "Change": "Manual change", "Merged": "2026-11-13 16:20",
                               change_review.PRODUCTION: DEMO_ID, change_review.PRODUCER: "", change_review.IMAGE: image,
                               change_review.ITEM: "L1"})

    def test_add_saves_the_linked_closed_item_and_keeps_it_on_verdict(self) -> None:
        item = the_list.add(KEEPER_ID, "Original request", owner=staff.StaffId(DEMO_ID), source="test",
                            changes={"state": list_records.ItemState.WORKING})
        _ = the_list.link(KEEPER_ID, item.id, ("natedev/C1",), source="test")
        item = the_list.close(KEEPER_ID, item.id, "Finished", source="test")
        _ = self.fresh.parent.mkdir()
        code, output, error = run_with_image(
            "add", "--production", DOC, "--list", str(self.fresh),
            "--change", "Manual change", "--check", "Read", "--see", "The result.")
        self.assertEqual((code, output, error), (0, "C1\n", ""))
        self.assertEqual(change_review.pending(self.fresh)[0][change_review.ITEM], item.id)
        linked = list_records.load(KEEPER_ID, item.id)
        self.assertEqual(linked.reviews, ("natedev/C1",))
        self.assertEqual(linked, item)
        _ = change_review.record_verdict(self.fresh, "C1", "works", ADD_TIME.date(), PRODUCTION)
        self.assertEqual(change_review.review_snapshot(self.fresh).reviewed[0][change_review.ITEM], item.id)
        self.assertEqual(list_records.load(KEEPER_ID, item.id), linked)

    def test_cli_failed_verdict_saves_its_words_on_the_item_in_the_row(self) -> None:
        code, output, error = run_with_image(
            "add", "--production", DOC, "--list", str(self.path),
            "--change", "Manual change", "--check", "Read", "--see", "The result.")
        self.assertEqual((code, output, error), (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        item = the_list.close(KEEPER_ID, row[change_review.ITEM], "Finished", source="test")
        words = "The shield is missing."
        arguments = ("verdict", "--production", DOC, "--list", str(self.path), "--row", "C81")
        with mock.patch.object(the_list, "file_change_verdict_report", side_effect=OSError("The List write failed.")):
            self.assertEqual(run(*arguments, "--verdict", f"not works: {words}"), (1, "", "The List write failed.\n"))
        self.assertIn(row, change_review.pending(self.path))
        code, _, error = run(*arguments, "--verdict", f"not works: {words}")
        self.assertEqual((code, error), (0, ""))
        saved, = the_list.records(KEEPER_ID, include_closed=True)
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "change-review/C81", words)
        self.assertEqual((saved.id, saved.state, saved.closed, saved.report),
                         (item.id, item.state, item.closed, report))
        self.assertEqual(saved.log[-1].what, list_records.ChangeVerdict(report.evidence_key, words))
        reviewed = change_review.review_snapshot(self.path).reviewed[0]
        self.assertEqual((reviewed[change_review.ITEM], reviewed["Verdict"]), (item.id, f"not works: {words}"))
        code, output, error = run(*arguments, "--verdict", f"not works: {words}")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("already has this verdict", output)
        self.assertEqual(list_records.load(KEEPER_ID, item.id), saved)

    def test_cli_failed_verdict_skips_the_closed_item_after_unlink(self) -> None:
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", "Manual change", "--check", "Read", "--see", "Result"),
                         (0, "C81\n", ""))
        identity = change_review.pending(self.path)[-1][change_review.ITEM]
        _ = the_list.unlink(KEEPER_ID, identity, ("change-review/C81",), source="test")
        closed = the_list.close(KEEPER_ID, identity, "Finished", source="test")
        verdict = "not works: The shield is missing."

        code, _, error = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C81", "--verdict", verdict)

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(list_records.load(KEEPER_ID, identity), closed)
        reviewed = change_review.review_snapshot(self.path).reviewed[0]
        self.assertEqual((reviewed.get(change_review.ITEM, ""), reviewed["Verdict"]), ("", verdict))

    def test_add_never_reads_a_list_number_from_the_row_title(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        title = f"List {item.number} rows in the report"
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", title, "--check", "Read", "--see", "Result"), (0, "C81\n", ""))
        self.assertEqual(change_review.pending(self.path)[-1]["Item"], "L2")

    def test_cli_failed_verdict_follows_a_manual_link_move(self) -> None:
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", "Manual change", "--check", "Read", "--see", "Result"),
                         (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        key = "change-review/C81"
        old = row[change_review.ITEM]
        _ = the_list.close(KEEPER_ID, old, "Finished", source="test")
        current = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, current.id, (key,), source="test")
        closed = list_records.load(KEEPER_ID, old)

        words = "The shield is missing."
        code, _, error = run("verdict", "--production", DOC, "--list", str(self.path),
                             "--row", "C81", "--verdict", f"not works: {words}")

        self.assertEqual((code, error), (0, ""))
        item = list_records.load(KEEPER_ID, current.id)
        self.assertEqual((item.reviews, item.state), ((key,), current.state))
        self.assertEqual(item.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
        self.assertEqual(list_records.load(KEEPER_ID, old), closed)
        reviewed = change_review.review_snapshot(self.path).reviewed[0]
        self.assertEqual((reviewed[change_review.ITEM], reviewed["Verdict"]), (current.id, f"not works: {words}"))

    def test_cli_failed_verdict_uses_the_open_item_with_a_legacy_duplicate_link(self) -> None:
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", "Manual change", "--check", "Read", "--see", "Result"),
                         (0, "C81\n", ""))
        key = "change-review/C81"
        old = change_review.pending(self.path)[-1][change_review.ITEM]
        _ = the_list.close(KEEPER_ID, old, "Finished", source="test")
        old_path = list_records.folder(KEEPER_ID) / f"{old}.md"
        old_bytes = old_path.read_bytes()
        current = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, current.id, (key,), source="test")
        _ = old_path.write_bytes(old_bytes)
        closed = list_records.load(KEEPER_ID, old)
        self.assertEqual(closed.reviews, (key,))

        words = "The shield is missing."
        code, _, error = run("verdict", "--production", DOC, "--list", str(self.path),
                             "--row", "C81", "--verdict", f"not works: {words}")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(list_records.load(KEEPER_ID, old), closed)
        self.assertEqual(list_records.load(KEEPER_ID, current.id).report,
                         list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
        reviewed = change_review.review_snapshot(self.path).reviewed[0]
        self.assertEqual((reviewed[change_review.ITEM], reviewed["Verdict"]), (current.id, f"not works: {words}"))

    def test_batch_failed_verdict_follows_the_review_link_after_all_rows_pass_checks(self) -> None:
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", "Manual change", "--check", "Read", "--see", "Result"),
                         (0, "C81\n", ""))
        key = "change-review/C81"
        original = change_review.pending(self.path)[-1][change_review.ITEM]
        current = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        current = the_list.link(KEEPER_ID, current.id, (key,), source="test")
        old_item = list_records.load(KEEPER_ID, original)
        words = "The shield is missing."
        verdict = f"not works: {words}"
        entry = {"op": "verdict", "production": DOC, "list": str(self.path), "row": "C81", "verdict": verdict}
        stale = entry | {"row": "C76", "verdict": "works", "validation": "old-check"}
        batch = self.path.parent / "batch.json"
        before = self.path.read_bytes()
        _ = batch.write_text(json.dumps([entry, stale]), encoding="utf-8")

        code, output, error = run("batch", "--file", str(batch))

        self.assertEqual((code, output), (1, ""))
        self.assertIn("batch item 1: this row has no open question", error)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list_records.load(KEEPER_ID, current.id), current)

        _ = batch.write_text(json.dumps([entry]), encoding="utf-8")
        code, _, error = run("batch", "--file", str(batch))
        self.assertEqual((code, error), (0, ""))
        saved = list_records.load(KEEPER_ID, current.id)
        self.assertEqual(saved.report, list_records.ListReport(list_records.ReportKind.CHANGE, key, words))
        self.assertEqual(saved.log[-1].what, list_records.ChangeVerdict(key, words))
        self.assertEqual(saved.reviews, (key,))
        self.assertEqual(list_records.load(KEEPER_ID, original), old_item)
        reviewed = change_review.review_snapshot(self.path).reviewed[0]
        self.assertEqual((reviewed[change_review.ITEM], reviewed["Verdict"]), (current.id, verdict))

        code, output, error = run("batch", "--file", str(batch))
        self.assertEqual((code, error), (0, ""))
        self.assertIn("already has this verdict", output)
        self.assertEqual(list_records.load(KEEPER_ID, current.id), saved)

    def test_add_and_backfill_ignore_a_list_number_in_a_change_trailer(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        title = f"List {item.number} rows in the report"
        sha = self.reference_commit(repo, "Report rows", f"Change-Review: {title} | Read | Result", head)
        self.assert_add_and_backfill_create_a_new_item(repo, sha, title)

    def test_add_and_backfill_ignore_a_shared_image_on_another_change(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        image = fixture_image()
        own = self.reference_commit(repo, "Own change", f"Change-Review: Own change | Read | Result | image {image}", head)
        other = self.reference_commit(repo, "Other change",
                                      f"List {item.number}\n\nChange-Review: Other change | Read | Result | image {image}", head)
        merge = self.reference_commit(repo, "Merge work", "", own, other)
        self.assert_add_and_backfill_create_a_new_item(repo, merge, "Own change", image=image)

    def test_add_ignores_a_commit_reference_that_backfill_proposes(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        sha = self.reference_commit(repo, "Own change", f"List {item.number}", head)
        self.assert_add_and_backfill_create_a_new_item(repo, sha, "Own change", proposal=f"List {item.number} (commit text)")

    def assert_add_and_backfill_create_a_new_item(self, repo: Path, sha: str, title: str, *, image: str = "",
                                                  proposal: str = "") -> None:
        _ = subprocess.run(["git", "-C", str(repo), "push", "origin", f"{sha}:refs/heads/main"], check=True, capture_output=True)
        self.assertEqual(run("add", "--production", DOC, "--list", str(self.path), "--repo", str(repo), "--merged", sha,
                             "--change", title, "--check", "Read", "--see", "Result", "--image", image or fixture_image()),
                         (0, "C81\n", ""))
        row = change_review.pending(self.path)[-1]
        self.assertEqual(row["Item"], "L2")
        text = self.path.read_text()
        _ = self.path.write_text(text.replace(" | L2 | ", " |  | "))
        item = list_records.load(KEEPER_ID, "L2")
        _ = the_list.unlink(KEEPER_ID, item.id, ("change-review/C81",), source="test")
        code, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
        self.assertEqual((code, error), (0, ""))
        self.assertIn(f"change-review | {title} | no verdict | {proposal or 'new item'}", output.splitlines())

    def test_add_keeps_the_row_when_the_item_edit_fails(self) -> None:
        args = ("add", "--production", DOC, "--list", str(self.path), "--change", "Change",
                "--check", "Read", "--see", "Result", "--request-id", "a" * 32, "--image", fixture_image())
        with mock.patch.object(change_review, "sync_folder", side_effect=OSError("The item edit failed.")):
            code, output, warning = run(*args)
        self.assertEqual((code, output), (0, "C81\n"))
        self.assertEqual(change_review.pending(self.path)[-1]["Item"], "")
        self.assertEqual(len(warning.splitlines()), 1)
        self.assertIn("change-review/C81: Item stays empty.", warning)
        with self.subTest(check="rollback"):
            self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])
        self.assertEqual(run(*args), (0, "C81\n", ""))
        rows = change_review.pending(self.path)
        self.assertEqual([row["#"] for row in rows if row["Change"] == "Change"], ["C81"])
        item, = the_list.records(KEEPER_ID, include_closed=True)
        self.assertEqual(item.reviews, ("change-review/C81",))
        self.assertEqual(rows[-1][change_review.ITEM], item.id)

    def test_add_reuses_the_item_with_a_direct_reverse_link(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("change-review/C81",), source="test")
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                        "--change", "New change", "--check", "Read", "--see", "Result"), (0, "C81\n", ""))
        self.assertEqual(change_review.pending(self.path)[-1]["Item"], item.id)
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 1)

        item = the_list.close(KEEPER_ID, item.id, "Finished", source="test")
        repo, _, head = origin_commits(self.path.parent)
        fast_track = self.reference_commit(
            repo, f"fast-track(demo): List {item.number}: Keep the work together", "Fast-Track: demo", head)
        legacy_track = self.reference_commit(
            repo, f"fast-track(demo): List item {item.number}: Keep the two changes together", "Fast-Track: demo", fast_track)
        fixed_track = self.reference_commit(repo, "fast-track(demo): Recorded work", f"Fast-Track: demo\n"
                                            + f"Change-Review-Item: {item.id}", legacy_track)
        row_track = self.reference_commit(repo, "One row overrides the work item", f"Change-Review-Item: L99\n"
                                          + f"Change-Review: Change C86 | Read | Result | item {item.id}", fixed_track)
        _ = subprocess.run(["git", "-C", str(repo), "push", "origin", f"{row_track}:refs/heads/main"],
                           check=True, capture_output=True)
        for row, arguments in (("C82", ("--item", item.id)),
                               ("C83", ("--repo", str(repo), "--merged", fast_track)),
                               ("C84", ("--repo", str(repo), "--merged", legacy_track)),
                               ("C85", ("--repo", str(repo), "--merged", fixed_track)),
                               ("C86", ("--repo", str(repo), "--merged", row_track))):
            with self.subTest(row=row):
                self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), *arguments,
                                                "--change", f"Change {row}", "--check", "Read", "--see", "Result"),
                                 (0, f"{row}\n", ""))
                self.assertEqual(change_review.pending(self.path)[-1][change_review.ITEM], item.id)
        saved, = the_list.records(KEEPER_ID, include_closed=True)
        self.assertEqual(saved.reviews, ("change-review/C81", "change-review/C82", "change-review/C83",
                                        "change-review/C84", "change-review/C85", "change-review/C86"))
        self.assertEqual((saved.state, saved.closed, saved.unread_since), (item.state, item.closed, item.unread_since))

    def test_add_reuses_a_review_link_created_after_a_join(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        args = ("add", "--production", DOC, "--check", "Read", "--see", "Result")
        self.assertEqual(run_with_image(*args, "--list", str(source), "--change", "Same change"), (0, "C1\n", ""))
        _ = target.write_text(source.read_text().replace("| C1 |", "| C2 |"))
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        item = the_list.add(KEEPER_ID, "New work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        item = the_list.link(KEEPER_ID, item.id, ("linus/C3",), source="test")
        self.assertEqual(run_with_image(*args, "--list", str(target), "--change", "New change"), (0, "C3\n", ""))
        row = change_review.pending(target)[-1]
        self.assertEqual((row["#"], row[change_review.ITEM]), ("C3", item.id))
        self.assertEqual(list_records.load(KEEPER_ID, item.id), item)
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 2)

        with self.subTest(join="unverified", destination="different item"):
            _ = self.path.write_text('---\njoined_rows:\n  - "change-review/C81 C76"\n---\n' + LIST)
            holder = the_list.add(KEEPER_ID, "Original holder", owner=staff.StaffId(DEMO_ID), source="test", changes={})
            holder = the_list.link(KEEPER_ID, holder.id, ("change-review/C81",), source="test")
            before = the_list.records(KEEPER_ID, include_closed=True)
            code, output, error = run_with_image(*args, "--list", str(self.path), "--change", "Named change",
                                                 "--item", item.id)
            self.assertEqual((code, output), (0, "C81\n"))
            self.assertIn(f"{item.id}: another List item already holds change-review/C81", error)
            self.assertEqual(change_review.pending(self.path)[-1][change_review.ITEM], "")
            self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), before)

    def test_add_preserves_older_links_for_an_unverified_join(self) -> None:
        older = [the_list.add(KEEPER_ID, title, owner=staff.StaffId(DEMO_ID), source="test", changes={})
                 for title in ("Old work", "Other old work")]
        original = {item.id: (list_records.folder(KEEPER_ID) / f"{item.id}.md").read_text() for item in older}
        named_item = ("--item", older[0].id)
        for named, holders in (((), older), (named_item, older[:1]), (named_item, [])):
            with self.subTest(named=named, holders=len(holders)):
                _ = self.path.write_text('---\njoined_rows:\n  - "change-review/C81 C76"\n---\n' + LIST)
                expected: dict[str, tuple[str, ...]] = {}
                for item in older:
                    keys = ("change-review/C81", f"another/C{item.number}") if item in holders else ()
                    expected[item.id] = keys
                    encoded = json.dumps(json.dumps(keys))
                    path = list_records.folder(KEEPER_ID) / f"{item.id}.md"
                    _ = path.write_text(original[item.id].replace('reviews: "[]"', f"reviews: {encoded}"))
                    self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, keys)
                code, output, warning = run_with_image("add", "--production", DOC, "--list", str(self.path),
                                                       "--change", "New work", "--check", "Read", "--see", "Result", *named)
                self.assertEqual((code, output), (0, "C81\n"))
                self.assertIn("Item stays empty. Cannot verify the existing List link for change-review/C81", warning)
                row = change_review.pending(self.path)[-1]
                self.assertEqual(row[change_review.ITEM], "")
                for item in older:
                    self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, expected[item.id])
                self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 2)

    def test_add_restores_a_displaced_link_when_the_new_item_write_fails(self) -> None:
        item = the_list.add(KEEPER_ID, "Old work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        key = "change-review/C76"
        _ = the_list.link(KEEPER_ID, item.id, (key,), source="test")
        record = list_records.folder(KEEPER_ID) / f"{item.id}.md"
        before = record.read_bytes()
        with mock.patch.object(the_list, "_save", side_effect=OSError("The List write failed.")):
            with self.assertRaisesRegex(OSError, "The List write failed."):
                _ = the_list.add_change_item("New work", owner=staff.StaffId(DEMO_ID), review_key=key,
                                             source="test")
            self.assertEqual(record.read_bytes(), before)
            code, output, warning = run_with_image("add", "--production", DOC, "--list", str(self.path),
                                                   "--change", "New work", "--check", "Read", "--see", "Result")
        self.assertEqual((code, output), (0, "C81\n"))
        self.assertIn("change-review/C81: Item stays empty. The List write failed.", warning)
        self.assertEqual(change_review.pending(self.path)[-1][change_review.ITEM], "")
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 1)

    def test_move_item_moves_both_links_and_preserves_saved_work(self) -> None:
        producer = fixture_member("producer", name="review-keeper", runtime_id=KEEPER_ID)
        showrunner = staff.snapshot().rows_by_id[staff.StaffId(DEMO_ID)]
        answered = ("verdict", "answer", "studio verdict", "row verdict", "row answer", "answer field")
        for scenario in ("open", "closed", "words", "non-producer", "write failure", "external review",
                         "read", *answered, "two item cells", "third holder", "explicit external list",
                         "saved external link", "source restore failure", "tracked external list",
                         "invalid review"):
            with self.subTest(scenario=scenario):
                work = the_list.add(KEEPER_ID, "Original work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
                if scenario in ("closed", "studio verdict"):
                    _ = the_list.close(KEEPER_ID, work.id, "Finished", source="test")
                    work = the_list.mark_read(KEEPER_ID, work.id, source="nate")
                code, output, error = run_with_image("add", "--production", DOC, "--list", str(self.path),
                                                     "--change", f"Change for {scenario}", "--check", "Read",
                                                     "--see", "Result")
                self.assertEqual((code, error), (0, ""))
                row = output.strip()
                separate = change_review.pending(self.path)[-1][change_review.ITEM]
                if scenario == "words":
                    _ = the_list.update(KEEPER_ID, separate, {"latest_status": "Keep my words."}, source="nate")
                paths = [self.path, *(list_records.folder(KEEPER_ID) / f"{item}.md" for item in (work.id, separate))]
                key = f"change-review/{row}"
                expected_row: dict[str, str] = {}
                valid_review = self.path.read_bytes()
                answer_key = "f" * 32
                answer_words = "Keep the panel visible."
                if scenario == "read" or scenario in answered:
                    if scenario in ("answer", "answer field"):
                        change_review.record_review_log(self.path, row, "Question: Is the row ready?", PRODUCTION)
                        change_review.record_review_log(self.path, row, "Answer: The row is ready.", PRODUCTION, "demo")
                        change_review.record_review_log(self.path, row, "Marked read", PRODUCTION)
                        image = fixture_row_image(self.path, row)
                        _ = the_list.save_image_answer(KEEPER_ID, separate, answer_key, answer_words,
                                                       image_id=image, approved=True)
                        saved_item = list_records.load(KEEPER_ID, separate)
                        self.assertIn(f"act on nate's answer to picture {image}", saved_item.next_step)
                        if scenario == "answer field":
                            _ = paths[2].write_text(the_list.change_backfill_item_text(
                                replace(saved_item, log=saved_item.log[:2])))
                    elif scenario == "verdict":
                        _ = change_review.record_verdict(self.path, row, "not works", change_review.today(), PRODUCTION,
                                                         file_linked_report=True)
                    elif scenario == "row verdict":
                        _ = change_review.record_verdict(self.path, row, "Works", change_review.today(), PRODUCTION)
                    elif scenario == "row answer":
                        change_review.record_review_log(self.path, row, "Answer: Keep the panel visible.", PRODUCTION)
                    elif scenario == "studio verdict":
                        root = Path(os.environ["REVIEW_LINKS_ROOT"])
                        target = change_review.LinkedVerdictTarget(KEEPER_ID, separate, "list-" + "d" * 32,
                                                                    fault_words="The panel is missing.")
                        cleanup = replace(change_review.PendingVerdictCleanup.for_row(root, self.path, row),
                                          verdict="not works", list_target=target)
                        saved = change_review.save_verdict(self.path, row, "not works", PRODUCTION, cleanup=cleanup)
                        self.assertIsInstance(saved, change_review.VerdictSaved)
                        change_page.apply_saved_linked_verdict(cleanup, change_page.DeliveryStatus(root))
                        self.assertIs(list_records.load(KEEPER_ID, separate).state, list_records.ItemState.WORKING)
                    else:
                        _ = the_list.mark_read(KEEPER_ID, separate, source="nate")
                    expected_row = next(entry for entry in change_review.review_rows(self.path) if entry["#"] == row)
                if scenario in ("external review", "invalid review", "saved external link"):
                    external = self.path.parent / scenario / "custom-review.md"
                    external.parent.mkdir()
                    _ = external.write_text(LIST)
                    document = external.with_name("production.md")
                    _ = document.write_text(f"# External production\n\n- **Change review:** `{external}`\n")
                    if scenario != "saved external link":
                        _ = fixture_member("showrunner", name=scenario.replace(" ", "-"),
                                           doc=staff.LiveDoc(remote.local_machine(), document))
                    change_review.save_item_link(external, "C76", separate, document)
                    self.assertEqual(change_review.pending(external)[0][change_review.ITEM], separate)
                    if scenario == "invalid review":
                        _ = external.write_text(external.read_text().replace("| Item |", "| Item | Item |"))
                    paths.append(external)
                if scenario == "explicit external list":
                    external = self.path.parent / "outside" / "explicit.md"
                    self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(external),
                                     "--change", "Existing external change", "--check", "Read", "--see", "Ready"),
                                     (0, "C1\n", ""))
                    external_row, = change_review.pending(external)
                    text = external.read_text().replace(f"| {external_row[change_review.ITEM]} |", f"| {separate} |")
                    _ = external.write_text(text)
                    self.assertEqual(change_review.pending(external)[0][change_review.ITEM], separate)
                    paths.append(external)
                if scenario == "tracked external list":
                    repo = self.path.parent
                    external = repo / "old-reviews" / "panel.md"
                    external.parent.mkdir()
                    _ = external.write_text("## To review\n\n| # | Change | Item |\n| --- | --- | --- |\n"
                                            + f"| C1 | Old panel | {separate} |\n")
                    git = ["git", "-C", str(repo)]
                    _ = subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
                    _ = subprocess.run([*git, "add", str(external)], check=True, capture_output=True)
                    self.assertEqual(change_review.pending(external)[0][change_review.ITEM], separate)
                    paths.append(external)
                if scenario == "two item cells":
                    text = valid_review.decode().splitlines(keepends=True)
                    for index, line in enumerate(text):
                        if "| Item |" in line:
                            text[index] = line.rstrip() + " Item |\n"
                            text[index + 1] = text[index + 1].rstrip() + " --- |\n"
                            for cell in range(index + 2, len(text)):
                                if not text[cell].startswith("|"):
                                    break
                                second_item = work.id if text[cell].startswith(f"| {row} |") else ""
                                text[cell] = text[cell].rstrip() + f" {second_item} |\n"
                            break
                    _ = self.path.write_text("".join(text))
                other = work
                if scenario == "third holder":
                    other = the_list.add(KEEPER_ID, "Another request", owner=staff.StaffId(DEMO_ID), source="test", changes={})
                    _ = the_list.link(KEEPER_ID, other.id, (key,), source="test")
                    paths.append(list_records.folder(KEEPER_ID) / f"{other.id}.md")
                original = [path.read_bytes() for path in paths]
                args = ("move-item", "--list", str(self.path), "--row", row, "--from", separate, "--item", work.id)
                caller = showrunner if scenario == "non-producer" else producer
                native = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": caller.current_session}
                with mock.patch.dict(os.environ, native):
                    if scenario == "write failure":
                        with mock.patch.object(change_review, "sync_folder", side_effect=OSError("Sync failed.")):
                            result = run(*args)
                    elif scenario == "source restore failure":
                        source_file = paths[2]
                        replace_path = os.replace

                        def sync_source_removal(folder: Path) -> None:
                            if folder == source_file.parent and not source_file.exists():
                                raise OSError("The source removal sync failed.")
                            sync_folder(folder)

                        def interrupt_source_restore(source: str | Path, target: str | Path, **options: int) -> None:
                            if Path(target) == source_file and not source_file.exists():
                                raise OSError("The source restore failed.")
                            replace_path(source, target, **options)

                        change_review.record_review_log(self.path, row, "Question: Does the panel open?", PRODUCTION)
                        _ = the_list.mark_read(KEEPER_ID, separate, source="nate")
                        with (mock.patch.object(os, "replace", side_effect=interrupt_source_restore),
                              mock.patch.object(change_review, "sync_folder", side_effect=sync_source_removal)):
                            result = run(*args)
                        self.assertIn("The source removal sync failed.", result[2])
                        self.assertIn("The source restore failed.", result[2])
                        self.assertFalse(source_file.exists())
                        with self.subTest(check="preserved move before retry"):
                            saved_row = next(entry for entry in change_review.review_rows(self.path) if entry["#"] == row)
                            self.assertEqual(saved_row[change_review.ITEM], work.id)
                            self.assertEqual(list_records.load(KEEPER_ID, work.id).reviews, (key,))
                        self.assertEqual(run(*args), (0, f"Moved change from List {separate[1:]} to List {work.number}\n", ""))
                    else:
                        result = run(*args)
                    if scenario in ("open", "closed", "read"):
                        expected = (0, f"Moved change from List {separate[1:]} to List {work.number}\n", "")
                        self.assertEqual(result, expected)
                        saved = [path.read_bytes() for path in paths[:2]]
                        self.assertEqual(run(*args), expected)
                        self.assertEqual([path.read_bytes() for path in paths[:2]], saved)
                if scenario in ("open", "closed"):
                    self.assertEqual(change_review.pending(self.path)[-1][change_review.ITEM], work.id)
                    saved_work = list_records.load(KEEPER_ID, work.id)
                    self.assertEqual(saved_work.reviews, (key,))
                    self.assertEqual(replace(saved_work, reviews=work.reviews, log=saved_work.log[:-1]), work)
                    self.assertNotIn(separate, the_list.change_item_records())
                elif scenario == "source restore failure":
                    saved_row = next(entry for entry in change_review.review_rows(self.path) if entry["#"] == row)
                    self.assertEqual(saved_row[change_review.ITEM], work.id)
                    saved_work = list_records.load(KEEPER_ID, work.id)
                    self.assertEqual(saved_work.reviews, (key,))
                    self.assertEqual([entry.what for entry in saved_work.log if entry.what == f"Read change {key}"],
                                     [f"Read change {key}"])
                elif scenario == "read":
                    saved_row = next(entry for entry in change_review.review_rows(self.path) if entry["#"] == row)
                    self.assertEqual(saved_row, {**expected_row, change_review.ITEM: work.id})
                    saved_work = list_records.load(KEEPER_ID, work.id)
                    self.assertEqual(saved_work.reviews, (key,))
                    self.assertNotIn(separate, the_list.change_item_records())
                elif scenario in answered:
                    self.assertEqual(result, (1, "", f"{separate}: the item keeps nate's answer and stays.\n"))
                    self.assertEqual([path.read_bytes() for path in paths], original)
                elif scenario in ("two item cells", "third holder", "explicit external list", "saved external link",
                                  "tracked external list"):
                    after = [path.read_bytes() if path.exists() else b"" for path in paths]
                    if scenario == "two item cells":
                        _ = self.path.write_bytes(valid_review)
                    self.assertEqual(result[:2], (1, ""), result)
                    self.assertEqual(after, original)
                    self.assertIn(separate, result[2])
                    if scenario in ("two item cells", "third holder"):
                        for part in (key, work.id, other.id, "change_review.py", "move-item"):
                            self.assertIn(part, result[2])
                    if scenario == "two item cells":
                        command = shlex.split(result[2].split("change_review.py move-item", 1)[1].strip().removesuffix("."))
                        self.assertIn("--list", command)
                        self.assertEqual(command[command.index("--list") + 1], str(self.path))
                else:
                    reason = {"words": "the separate item has work or saved activity",
                              "non-producer": "the current session must be a producer",
                              "write failure": "Sync failed.",
                              "external review": "another record refers to the separate item",
                              "invalid review": "cannot check Review references"}[scenario]
                    self.assertEqual(result[:2], (1, ""))
                    self.assertIn(reason, result[2])
                    self.assertEqual([path.read_bytes() for path in paths], original)
                    if scenario == "words":
                        self.assertIn("latest_status", result[2])

    def test_move_item_preserves_the_read_answer_in_studio(self) -> None:
        producer = fixture_member("producer", name="review-keeper", runtime_id=KEEPER_ID)
        for owner in ("natedev", "legacy-answer", "saved-answer", "saved-only"):
            with self.subTest(owner=owner):
                path = self.path.with_name(f"change-review - {owner}.md")
                root = Path(os.environ["REVIEW_LINKS_ROOT"])
                work = the_list.add(KEEPER_ID, "Original work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
                self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(path), "--change", "Show the panel",
                                                "--check", "Read", "--see", "Ready"), (0, "C1\n", ""))
                row, = change_review.pending(path)
                separate = row[change_review.ITEM]
                key = f"{owner}/C1"
                answer_time = change_review.now() - timedelta(minutes=1)
                if owner == "legacy-answer":
                    answer_time = answer_time.replace(tzinfo=None)
                if owner != "saved-only":
                    change_review.record_review_log(path, "C1", "Answer: The panel opens.", PRODUCTION, "demo",
                                                    event_time=answer_time)
                if owner == "saved-answer":
                    change_review.record_review_log(path, "C1", "Marked read", PRODUCTION, event_time=answer_time)
                if owner in ("saved-answer", "saved-only"):
                    delivery = change_routing.delivery_path(root, path, "C1")
                    _ = delivery.write_text(json.dumps({
                        "question": {"question_id": "second", "text": "Does the toolbar open?",
                                     "answer": "The toolbar opens."},
                        "answered_at": (answer_time + timedelta(seconds=30)).isoformat(),
                    }))
                if owner == "saved-only":
                    self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(path),
                                                    "--change", "Keep the menu", "--check", "Read", "--see", "Ready"),
                                     (0, "C2\n", ""))
                other_rows = [line for line in path.read_bytes().splitlines(keepends=True) if line.startswith(b"| C2 |")]
                status = change_page.DeliveryStatus(root)
                source = list_page.ListRecord(KEEPER_ID, list_records.load(KEEPER_ID, separate))
                detail = list_page.render_item_detail(root, source, status=status, review_records={}).decode()
                self.assertIn(f'data-studio-change="{key}"', detail)
                self.assertTrue('data-new-answer' in detail, "Studio must show the unread answer before the move.")
                _ = the_list.mark_read(KEEPER_ID, separate, source="nate")

                native = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": producer.current_session}
                with mock.patch.dict(os.environ, native):
                    self.assertEqual(run("move-item", "--row", key, "--list", str(path), "--from", separate, "--item", work.id),
                                     (0, f"Moved change from List {separate[1:]} to List {work.number}\n", ""))
                destination = list_page.ListRecord(KEEPER_ID, list_records.load(KEEPER_ID, work.id))
                detail = list_page.render_item_detail(root, destination, status=status, review_records={}).decode()
                self.assertIn(f'data-studio-change="{key}"', detail)
                self.assertFalse('data-new-answer' in detail, "Studio must show the answer as read after the move.")
                if owner == "saved-only":
                    self.assertEqual([line for line in path.read_bytes().splitlines(keepends=True)
                                      if line.startswith(b"| C2 |")], other_rows)

    def test_join_moves_the_primary_item_key_with_its_row(self) -> None:
        item = the_list.add(KEEPER_ID, "Original request", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = the_list.link(KEEPER_ID, item.id, ("natedev/C1",), source="test")
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(source),
                                        "--change", "Manual change", "--check", "Read", "--see", "The result."),
                         (0, "C1\n", ""))
        before = list_records.load(KEEPER_ID, item.id)
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus", dry_run=True)
            self.assertEqual(list_records.load(KEEPER_ID, item.id), before)
            _ = change_review.join_lists("natedev", "linus")
        self.assertEqual(change_review.pending(target)[0][change_review.ITEM], item.id)
        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ("linus/C1",))

    def test_join_moves_linked_review_keys_in_the_item_log(self) -> None:
        item = the_list.add(KEEPER_ID, "Original request", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        source = self.path.parent / "change-review - natedev.md"
        _ = the_list.link(KEEPER_ID, item.id, ("natedev/C1",), source="test")
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(source),
                                        "--change", "Manual change", "--check", "Read", "--see", "The result."),
                         (0, "C1\n", ""))
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        links = [entry.what for entry in list_records.load(KEEPER_ID, item.id).log
                 if isinstance(entry.what, list_records.ReviewLinksChanged)]
        self.assertEqual(links, [list_records.ReviewLinksChanged("Linked reviews", ("linus/C1",))])

    def test_join_preserves_a_manual_link_move_with_a_stale_item_cell(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(source),
                                        "--change", "Manual change", "--check", "Read", "--see", "Result"),
                         (0, "C1\n", ""))
        old = change_review.pending(source)[0][change_review.ITEM]
        _ = the_list.close(KEEPER_ID, old, "Finished", source="test")
        current = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        current = the_list.link(KEEPER_ID, current.id, ("natedev/C1", "another/C2"), source="test")
        closed = list_records.load(KEEPER_ID, old)

        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")

        moved = replace(current, reviews=("linus/C1", "another/C2"))
        self.assertEqual(list_records.load(KEEPER_ID, current.id), _moved_log_keys(moved, "natedev/C1", "linus/C1"))
        self.assertEqual(list_records.load(KEEPER_ID, old), _moved_log_keys(closed, "natedev/C1", "linus/C1"))

    def test_join_keeps_only_the_item_named_in_the_retained_row(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        args = ("add", "--production", DOC, "--change", "Same change", "--check", "Read", "--see", "Result")
        for path in (source, target):
            self.assertEqual(run_with_image(*args, "--list", str(path)), (0, "C1\n", ""))
        kept = change_review.pending(source)[0][change_review.ITEM]
        dropped = change_review.pending(target)[0][change_review.ITEM]
        _ = the_list.link(KEEPER_ID, dropped, ("another/C2",), source="test")
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")

        row, = change_review.pending(target)
        self.assertEqual((row["#"], row[change_review.ITEM]), ("C1", kept))
        item = list_records.load(KEEPER_ID, kept)
        report = list_records.ListReport(list_records.ReportKind.VALIDATION, "linus/C1", "Check the change.")
        destination = the_list.file_report(KEEPER_ID, report, item.title, owner=item.owner, producer=KEEPER_ID,
                                           unit="", source="test")
        self.assertEqual(destination.number, item.number)
        self.assertEqual(list_records.load(KEEPER_ID, kept).reviews, ("linus/C1",))
        self.assertEqual(list_records.load(KEEPER_ID, dropped).reviews, ("another/C2",))

    def test_join_with_blank_item_cells_keeps_the_retained_rows_original_link(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        args = ("add", "--production", DOC, "--change", "Same change", "--check", "Read", "--see", "Result")
        items: list[str] = []
        for path in (source, target):
            self.assertEqual(run_with_image(*args, "--list", str(path)), (0, "C1\n", ""))
            identity = change_review.pending(path)[0][change_review.ITEM]
            items.append(identity)
            _ = path.write_text(path.read_text().replace(f" | {identity} | ", " |  | "))
            self.assertEqual(change_review.pending(path)[0][change_review.ITEM], "")
        kept, dropped = items
        _ = the_list.link(KEEPER_ID, dropped, ("another/C2",), source="test")
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")

        row, = change_review.pending(target)
        self.assertEqual((row["#"], row[change_review.ITEM]), ("C1", ""))
        item = list_records.load(KEEPER_ID, kept)
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "linus/C1", "The shield is missing.")
        destination = the_list.file_report(KEEPER_ID, report, item.title, owner=item.owner, producer=KEEPER_ID,
                                           unit="", source="test", retry=the_list.ReportRetry.UPDATE)
        self.assertEqual(destination.number, item.number)
        saved = list_records.load(KEEPER_ID, kept)
        self.assertEqual((saved.reviews, saved.report), (("linus/C1",), report))
        self.assertEqual(list_records.load(KEEPER_ID, dropped).reviews, ("another/C2",))

    def test_join_does_not_copy_the_dropped_rows_stale_item_into_a_failed_verdict(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST)
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(target),
                                        "--change", "Panels keep shields", "--check", "Read", "--see", "Result"),
                         (0, "C1\n", ""))
        stale_id = change_review.pending(target)[0][change_review.ITEM]
        current = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, current.id, ("linus/C1",), source="test")
        closed = the_list.close(KEEPER_ID, stale_id, "Finished", source="test")

        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        verdict = "not works: The shield is missing."
        code, _, error = run("verdict", "--production", DOC, "--list", str(target), "--row", "C1", "--verdict", verdict)

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(list_records.load(KEEPER_ID, stale_id), closed)
        self.assertEqual(list_records.load(KEEPER_ID, current.id).reviews, ())
        reviewed = change_review.review_snapshot(target).reviewed[0]
        self.assertEqual((reviewed["#"], reviewed.get(change_review.ITEM, ""), reviewed["Verdict"]), ("C1", "", verdict))

    def test_join_moves_the_review_link_and_keeps_the_report_key(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(source),
                                        "--change", "Manual change", "--check", "Read", "--see", "The result."),
                         (0, "C1\n", ""))
        item, = the_list.records(KEEPER_ID, include_closed=True)
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "natedev/C1", "Check this again.")
        _ = the_list.file_report(KEEPER_ID, report, item.title, owner=item.owner, producer=KEEPER_ID,
                                 unit="", source="test")
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        moved = list_records.load(KEEPER_ID, item.id)
        self.assertEqual(moved.reviews, ("linus/C1",))
        expected = replace(report, evidence_key="linus/C1", original_evidence_key="natedev/C1")
        self.assertEqual(moved.report, expected)
        _ = the_list.update(KEEPER_ID, item.id, {"latest_status": "Ready for another check."}, source="test")
        self.assertEqual(list_records.load(KEEPER_ID, item.id).report, expected)

    def test_join_holds_two_rows_that_each_carry_a_report(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST)
        _ = target.write_text(LIST)
        items: list[tuple[str, list_records.ListReport]] = []
        for owner in ("natedev", "linus"):
            report = list_records.ListReport(list_records.ReportKind.CHANGE, f"{owner}/C76", f"Check the change for {owner}.")
            filed = the_list.file_report(KEEPER_ID, report, "Report", owner=staff.StaffId(DEMO_ID),
                                         producer=KEEPER_ID, unit="", source="test")
            items.append((f"L{filed.number}", report))
        paths = [source, target, *list_records.folder(KEEPER_ID).glob("L*.md")]
        before = [path.read_bytes() for path in paths]
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus", dry_run=True)
            self.assertEqual([path.read_bytes() for path in paths], before)
            _ = change_review.join_lists("natedev", "linus")
        self.assertFalse(source.exists())
        self.assertEqual([row["#"] for row in change_review.pending(target)], ["C81", "C77", "C76"])
        moved = replace(items[0][1], evidence_key="linus/C81", original_evidence_key="natedev/C76")
        for (identity, report), key in zip(items, ("linus/C81", "linus/C76")):
            saved = list_records.load(KEEPER_ID, identity)
            self.assertEqual((saved.report, saved.reviews), (moved if key == "linus/C81" else report, (key,)))
        kept_id, expected = items[0]
        routed = the_list.file_report(KEEPER_ID, replace(expected, evidence_key="linus/C81"), "Report",
                                     owner=staff.StaffId(DEMO_ID), producer=KEEPER_ID, unit="", source="test")
        self.assertEqual(f"L{routed.number}", kept_id)

    def test_verdict_written_before_a_join_reaches_the_moved_row(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST)
        _ = target.write_text(LIST.replace("Panels keep shields", "Different change").replace("Fonts redraw", "Different fonts"))
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
            verdict = "not works: The shield is missing."
            code, _, error = run("verdict", "--production", DOC, "--list", str(source), "--row", "C76", "--verdict", verdict)
        self.assertEqual((code, error), (0, ""))
        reviewed, = (row for row in change_review.review_snapshot(target).reviewed if row["Change"] == "Panels keep shields")
        self.assertNotEqual(reviewed["#"], "C76")
        self.assertEqual(reviewed["Verdict"], verdict)
        self.assertEqual(change_review.joined_key("natedev/C76", folder=self.path.parent), f"linus/{reviewed['#']}")
        self.assertEqual(next(row for row in change_review.pending(target) if row["#"] == "C76")["Change"], "Different change")

    def test_join_skips_an_unreadable_unrelated_list_item(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST)
        linked = the_list.add(KEEPER_ID, "Linked work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, linked.id, ("natedev/C76",), source="test")
        linked_path = list_records.folder(KEEPER_ID) / f"{linked.id}.md"
        original = linked_path.read_bytes()
        broken = linked_path.with_name("L999.md")
        _ = broken.write_bytes(b"\xff")

        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = linked_path.write_bytes(original + b"\xff")
            with self.assertRaisesRegex(list_records.IncompleteListScan, linked.id):
                _ = change_review.join_lists("natedev", "linus")
            _ = linked_path.write_bytes(original)
            _ = change_review.join_lists("natedev", "linus")

        self.assertFalse(source.exists())
        self.assertTrue(target.exists())
        self.assertEqual(list_records.load(KEEPER_ID, linked.id).reviews, ("linus/C76",))
        self.assertEqual(broken.read_bytes(), b"\xff")

    def test_join_refuses_a_damaged_item_that_links_to_a_dropped_row(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        args = ("add", "--production", DOC, "--check", "Read", "--see", "Result")
        self.assertEqual(run_with_image(*args, "--list", str(source), "--change", "Same change"), (0, "C1\n", ""))
        kept = change_review.pending(source)[0][change_review.ITEM]
        _ = target.write_text(source.read_text().replace("| C1 |", "| C2 |").replace(f"| {kept} |", "|  |"))
        item = the_list.add(KEEPER_ID, "Old work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("linus/C2",), source="test")
        path = list_records.folder(KEEPER_ID) / f"{item.id}.md"
        original = path.read_bytes()
        _ = path.write_bytes(original + b"\xff")
        before = source.read_bytes(), target.read_bytes()

        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            with self.assertRaisesRegex(list_records.IncompleteListScan, item.id):
                _ = change_review.join_lists("natedev", "linus")
            self.assertEqual((source.read_bytes(), target.read_bytes()), before)
            _ = path.write_bytes(original)
            _ = change_review.join_lists("natedev", "linus")

        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ())
        self.assertEqual(run_with_image(*args, "--list", str(target), "--change", "New change"), (0, "C3\n", ""))
        self.assertNotEqual(change_review.pending(target)[-1][change_review.ITEM], item.id)

    def test_join_preserves_crlf_in_list_evidence(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        _ = source.write_text(LIST)
        evidence = "First line.\r\nSecond line."
        item = the_list.add(KEEPER_ID, "Report", owner=staff.StaffId(DEMO_ID), source="test",
                            changes={"evidence": evidence})
        words = "Read the first line.\nRead the second line."
        _ = the_list.file_change_verdict_report(item.id, "natedev/C76", words, title=item.title)
        self.assertEqual(list_records.load(KEEPER_ID, item.id).evidence, evidence)
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        moved = list_records.load(KEEPER_ID, item.id)
        self.assertEqual((moved.evidence, moved.reviews), (evidence, ("linus/C76",)))
        verdict = moved.log[-1].what
        assert isinstance(verdict, list_records.ChangeVerdict)
        self.assertEqual((verdict.evidence_key, verdict.words), ("linus/C76", words))

    def test_join_keeps_destination_links_and_reports_on_their_rows(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST)
        _ = target.write_text(LIST.replace("Panels keep shields", "Different change").replace("Fonts redraw", "Different fonts"))
        item = the_list.add(KEEPER_ID, "Legacy work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("linus/C76",), source="test")
        report = list_records.ListReport(list_records.ReportKind.CHANGE, "linus/C76", "Check the change.")
        _ = the_list.file_report(KEEPER_ID, report, item.title, owner=item.owner, producer=KEEPER_ID,
                                 unit="", source="test")
        other_report = list_records.ListReport(list_records.ReportKind.CHANGE, "linus/C77", "Check fonts.")
        other = the_list.file_report(KEEPER_ID, other_report, "Report only", owner=item.owner, producer=KEEPER_ID,
                                     unit="", source="test")
        other_id = f"L{other.number}"
        record = list_records.folder(KEEPER_ID) / f"{other_id}.md"
        _ = record.write_text("".join(line for line in record.read_text().splitlines(keepends=True)
                                      if not line.startswith("reviews: ")))
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        rows = {row["Change"]: row["#"] for row in change_review.pending(target)}
        self.assertEqual((rows["Different change"], rows["Different fonts"]), ("C76", "C77"))
        self.assertNotIn(rows["Panels keep shields"], ("C76", "C77"))
        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ("linus/C76",))
        self.assertEqual(list_records.load(KEEPER_ID, item.id).report, report)
        self.assertEqual(list_records.load(KEEPER_ID, other_id).report, other_report)

    def test_add_saves_retry_id_on_an_existing_reverse_link(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        source = self.path.parent / "change-review - natedev.md"
        _ = the_list.link(KEEPER_ID, item.id, ("natedev/C1",), source="test")
        args = ("add", "--production", DOC, "--list", str(source), "--change", "New change",
                "--check", "Read", "--see", "Result")
        with mock.patch.object(change_review, "uuid4", return_value=UUID(hex="a" * 32)):
            self.assertEqual(run_with_image(*args), (0, "C1\n", ""))
        self.assertEqual(change_review.pending(source)[0][change_review.ITEM], item.id)
        before = source.read_bytes()
        with mock.patch.object(change_review, "uuid4", return_value=UUID(hex="a" * 32)):
            self.assertEqual(run_with_image(*args), (1, "", "natedev/C1: the add request is already saved\n"))
        self.assertEqual(source.read_bytes(), before)

    def test_add_skips_an_unreadable_sibling_list(self) -> None:
        broken = self.path.parent / "change-review - unrelated.md"
        _ = broken.write_bytes(b"\xff")
        args = ("add", "--production", DOC, "--list", str(self.path), "--change", "New change",
                "--check", "Read", "--see", "Result", "--request-id", "a" * 32)
        self.assertEqual(run_with_image(*args), (0, "C81\n", ""))
        self.assertEqual(change_review.pending(self.path)[-1][change_review.ADD_REQUEST], "a" * 32)
        self.assertEqual(run_with_image(*args), (1, "", "change-review/C81: the add request is already saved\n"))
        self.assertEqual(broken.read_bytes(), b"\xff")

    def test_add_retry_id_follows_the_row_through_a_join(self) -> None:
        source = self.path.parent / "change-review - natedev.md"
        target = self.path.parent / "change-review - linus.md"
        args = ("add", "--production", DOC, "--change", "Original change", "--check", "Read", "--see", "Result")
        with mock.patch.object(change_review, "uuid4", return_value=UUID(hex="b" * 32)):
            self.assertEqual(run_with_image(*args, "--list", str(source)), (0, "C1\n", ""))
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("natedev", "linus")
        before = target.read_bytes()
        with mock.patch.object(change_review, "uuid4", return_value=UUID(hex="b" * 32)):
            for path in (source, target):
                with self.subTest(path=path):
                    self.assertEqual(run_with_image(*args, "--list", str(path)),
                                     (1, "", "linus/C1: the add request is already saved\n"))
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), before)

    def test_add_retry_accepts_the_same_image_file_after_registration(self) -> None:
        image = self.path.parent / "change.png"
        _ = image.write_bytes(b"private review image")
        args = ("add", "--production", DOC, "--list", str(self.fresh), "--change", "Original change",
                "--check", "Read", "--see", "Result", "--request-id", "d" * 32, "--image", str(image))
        with mock.patch.object(change_review, "write_text_atomic", side_effect=OSError("test write failed")):
            self.assertEqual(run(*args)[0], 1)
        self.assertEqual(run(*args), (0, "C1\n", ""))
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 1)

    def test_distinct_manual_add_succeeds_after_a_failed_row_write(self) -> None:
        for case in ("automatic", "automatic file", "explicit", "edited title"):
            with (self.subTest(case=case), mock.patch.dict(os.environ, {
                "SHOWRUNNER_STATE_DIR": str(self.path.parent / case / "list-state"),
            })):
                folder = self.path.parent / case
                folder.mkdir()
                source = folder / "change-review - natedev.md"
                args = ("add", "--production", DOC, "--list", str(source), "--check", "Read", "--see", "Result")
                if case == "automatic file":
                    image = folder / "panel.png"
                    _ = image.write_bytes(b"private review image")
                    image_arg = str(image)
                else:
                    image_arg = fixture_image()
                interrupted = (*args, "--change", "Failed change", "--image", image_arg)
                if case in ("explicit", "edited title"):
                    interrupted += ("--request-id", "a" * 32)
                if case == "edited title":
                    with mock.patch.object(change_review, "sync_folder", side_effect=OSError("The item edit failed.")):
                        code, output, warning = run(*interrupted)
                    self.assertEqual((code, output), (0, "C1\n"))
                    self.assertIn("The item edit failed.", warning)
                    _ = source.write_text(source.read_text().replace("| C1 | Failed change |", "| C1 | Edited change |"))
                    self.assertEqual(run(*interrupted), (0, "C1\n", ""))
                    row, = change_review.pending(source)
                    self.assertEqual(row["Change"], "Edited change")
                    item, = the_list.records(KEEPER_ID, include_closed=True)
                    self.assertEqual((row[change_review.ITEM], item.title, item.reviews),
                                     (item.id, "Edited change", ("natedev/C1",)))
                    continue
                with mock.patch.object(change_review, "write_text_atomic", side_effect=OSError("test write failed")):
                    code, _, error = run(*interrupted)
                self.assertEqual(code, 1)
                self.assertIn("Repeat the add", error)
                self.assertFalse(source.exists())
                self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])
                self.assertEqual(run_with_image(*args, "--change", "Independent change"), (0, "C1\n", ""))
                item, = the_list.records(KEEPER_ID, include_closed=True)
                self.assertEqual((item.title, item.reviews), ("Independent change", ("natedev/C1",)))
                self.assertEqual(run(*interrupted), (0, "C2\n", ""))
                rows = {row["#"]: row for row in change_review.pending(source)}
                self.assertEqual((rows["C1"]["Change"], rows["C1"][change_review.ITEM]), (item.title, item.id))
                recovered = list_records.load(KEEPER_ID, rows["C2"][change_review.ITEM])
                self.assertEqual((recovered.title, recovered.reviews), ("Failed change", ("natedev/C2",)))

    def test_a_new_add_request_does_not_resume_another_requests_row(self) -> None:
        for mode in ("explicit", "automatic"):
            with (self.subTest(mode=mode), mock.patch.dict(os.environ, {
                "SHOWRUNNER_STATE_DIR": str(self.path.parent / mode / "list-state"),
            })):
                folder = self.path.parent / mode
                folder.mkdir()
                source = folder / "change-review - natedev.md"
                args = ("add", "--production", DOC, "--list", str(source), "--change", "Same change",
                        "--check", "Read", "--see", "Result")
                first, second = "a" * 32, "b" * 32
                first_image, second_image = fixture_image(), fixture_image()
                first_add = (*args, "--image", first_image)
                second_add = (*args, "--image", second_image if mode == "automatic" else first_image)
                if mode == "explicit":
                    first_add += ("--request-id", first)
                    second_add += ("--request-id", second)
                with mock.patch.object(change_review, "sync_folder", side_effect=OSError("The item edit failed.")):
                    code, output, warning = run(*first_add)
                self.assertEqual((code, output), (0, "C1\n"))
                self.assertIn("The item edit failed.", warning)
                self.assertEqual(run(*second_add), (0, "C2\n", ""))
                self.assertEqual(run(*first_add), (0, "C1\n", ""))
                rows = {row["#"]: row for row in change_review.pending(source)}
                if mode == "explicit":
                    self.assertEqual({row: fields[change_review.ADD_REQUEST] for row, fields in rows.items()},
                                     {"C1": first, "C2": second})
                else:
                    self.assertNotEqual(rows["C1"][change_review.ADD_REQUEST], rows["C2"][change_review.ADD_REQUEST])
                    self.assertEqual([rows[row][change_review.IMAGE] for row in ("C1", "C2")],
                                     [first_image, second_image])
                for row, fields in rows.items():
                    item = list_records.load(KEEPER_ID, fields[change_review.ITEM])
                    self.assertEqual(item.reviews, (f"natedev/{row}",))

    def test_backfill_does_not_infer_a_join_from_backup_text(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing review", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("natedev/C76",), source="test")
        latest = self.path.parent / "change-review - linus.md"
        backup = self.path.parent / "change-review - natedev.md.backup-20261129T194154562877"
        content = LIST.replace("Panels keep shields | 2026-10-14", "Panels keep shields | 2026-10-14 · 4df0033a1a")
        _ = latest.write_text(content)
        _ = backup.write_text(content)
        status, output, error = run("backfill-items", "--list", str(latest))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("linus | Panels keep shields | no verdict | new item", output.splitlines())
        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ("natedev/C76",))

    def test_backfill_rejects_a_direct_reverse_link_to_a_reused_number(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing review", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("linus/C76",), source="test")
        latest = self.path.parent / "change-review - linus.md"
        reused = LIST.replace("C76 | Panels keep shields", "C31 | Panels keep shields").replace(
            "C77 | Fonts redraw", "C76 | Fonts redraw")
        _ = latest.write_text('---\njoined_rows:\n  - "linus/C76 C31"\n---\n' + reused)
        status, output, error = run("backfill-items", "--list", str(latest))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("linus | Fonts redraw | no verdict | new item", output.splitlines())
        self.assertIn("linus | Panels keep shields | no verdict | new item", output.splitlines())

    def test_backfill_uses_a_matching_commit_when_a_join_reused_the_key(self) -> None:
        stale = the_list.add(KEEPER_ID, "Old work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        item = the_list.add(KEEPER_ID, "Current work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, stale.id, ("change-review/C76",), source="test")
        repo, _, head = origin_commits(self.path.parent)
        sha = self.reference_commit(repo, "Panels keep shields", f"List {item.number}", head)
        rows = LIST.replace("Panels keep shields | 2026-10-14", f"Panels keep shields | {sha}")
        _ = self.path.write_text('---\njoined_rows:\n  - "change-review/C76 C77"\n---\n' + rows)
        status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
        self.assertEqual((status, error), (0, ""))
        self.assertIn(f"change-review | Panels keep shields | no verdict | List {item.number} (commit text)", output.splitlines())

    def test_backfill_rejects_a_reused_key_even_when_the_titles_match(self) -> None:
        item = the_list.add(KEEPER_ID, "Old work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("change-review/C76",), source="test")
        rows = LIST.replace("| C70 | Older |", "| C70 | Panels keep shields |")
        _ = self.path.write_text('---\njoined_rows:\n  - "change-review/C76 C70"\n---\n' + rows)
        status, output, error = run("backfill-items", "--list", str(self.path))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("change-review | Panels keep shields | no verdict | new item", output.splitlines())

    def test_backfill_trusts_a_direct_reverse_link_without_a_join_backup(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing review", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("linus/C76",), source="test")
        latest = self.path.parent / "change-review - linus.md"
        _ = latest.write_text(LIST)
        status, output, error = run("backfill-items", "--list", str(latest))
        self.assertEqual((status, error), (0, ""))
        self.assertIn(f"linus | Panels keep shields | no verdict | List {item.number} (reviews key)", output.splitlines())

    def test_backfill_follows_join_records_through_renumber_and_rename(self) -> None:
        source = self.path.parent / "change-review - before.md"
        middle = self.path.parent / "change-review - natedev.md"
        latest = self.path.parent / "change-review - linus.md"
        _ = source.write_text(LIST.replace("C76 | Panels keep shields", "C75 | Other change"))
        content = LIST.replace("Panels keep shields | 2026-10-14", "Panels keep shields | 2026-10-14 · 4df0033a1a")
        _ = middle.write_text(content)
        with mock.patch.object(change_review, "lists_directory", return_value=self.path.parent):
            _ = change_review.join_lists("before", "natedev")
            _ = change_review.join_lists("natedev", "linus")
        item = the_list.add(KEEPER_ID, "Existing review", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.link(KEEPER_ID, item.id, ("before/C75",), source="test")
        status, output, error = run("backfill-items", "--list", str(latest))
        self.assertEqual((status, error), (0, ""))
        moved, = [row["#"] for row in change_review.pending(latest) if row["Change"] == "Other change"]
        self.assertNotEqual(moved, "C75")
        self.assertIn(f"linus | Other change | no verdict | List {item.number} (reviews key)", output.splitlines())
        self.assertIn("linus | Panels keep shields | no verdict | new item", output.splitlines())
        _ = latest.write_text(latest.read_text().replace('joined_rows:\n', 'joined_rows:\n  - "before/C75 C76"\n', 1))
        status, output, error = run("backfill-items", "--list", str(latest))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("linus | Other change | no verdict | new item", output.splitlines())
        self.assertIn("linus | Panels keep shields | no verdict | new item", output.splitlines())

    @staticmethod
    def reference_commit(repo: Path, subject: str, body: str, *parents: str) -> str:
        tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{parents[0]}^{{tree}}"],
                                       text=True).strip()
        args = [arg for parent in parents for arg in ("-p", parent)]
        return subprocess.check_output(["git", "-C", str(repo), "commit-tree", tree, *args,
                                        "-m", subject, "-m", body], text=True).strip()

    def test_backfill_ignores_a_merge_without_a_commit_that_matches_the_row(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, first, head = origin_commits(self.path.parent)
        other = self.reference_commit(repo, "Change push words", f"List {item.number}", first)
        merge = self.reference_commit(repo, "Merge work", "Merge work", head, other)
        _ = self.path.write_text(LIST.replace("Panels keep shields | 2026-10-14", f"Panels keep shields | {merge}"))
        status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("change-review | Panels keep shields | no verdict | new item", output.splitlines())

    def test_backfill_reads_list_reference_forms_in_commit_bodies(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        original = LIST.replace("| C77 | Fonts redraw | 2026-10-14 |", "| C77 | Fonts redraw | {sha} |")
        forms = (f"List {item.number}", f"(List {item.number})", f"List {item.number} part 2",
                 f"LIST {item.number}, {item.number}", f"List {item.number}. Phase L999999.")
        for form in forms:
            with self.subTest(form=form):
                sha = self.reference_commit(repo, "Fonts redraw", form, head)
                _ = self.path.write_text(original.format(sha=sha))
                status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
                self.assertEqual((status, error), (0, ""))
                self.assertIn(f"change-review | Fonts redraw | no verdict | List {item.number} (commit text)", output.splitlines())

    def test_backfill_rejects_numbers_without_an_explicit_list_reference(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        number = item.number
        repo, _, head = origin_commits(self.path.parent)
        bodies = (
            f"Phase {item.id} adds the tool.",
            f"AWS table review item {number} is complete.",
            f"The replay lists {number} watchdog copies. Paths outside the phases' Owns lists: {number} recordings.",
            f"PR #{number} passed {number} tests at {number}:30. List 999999.",
        )
        for body in bodies:
            with self.subTest(body=body):
                sha = self.reference_commit(repo, "Fonts redraw", body, head)
                _ = self.path.write_text(LIST.replace("Fonts redraw | 2026-10-14", f"Fonts redraw | {sha}"))
                status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
                self.assertEqual((status, error), (0, ""))
                self.assertIn("change-review | Fonts redraw | no verdict | new item", output.splitlines())

    def test_backfill_refuses_conflicting_list_numbers_in_a_matching_commit(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        for other in (item.number + 1, 999999):
            with self.subTest(other=other):
                sha = self.reference_commit(repo, f"Fonts redraw (List {item.number})",
                                            f"List {other}", head)
                _ = self.path.write_text(LIST.replace("Fonts redraw | 2026-10-14", f"Fonts redraw | {sha}"))
                status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
                self.assertEqual((status, error), (0, ""))
                self.assertIn("change-review | Fonts redraw | no verdict | new item", output.splitlines())

    def test_backfill_refuses_multiple_numbers_after_one_list_label(self) -> None:
        first, second = [the_list.add(KEEPER_ID, title, owner=staff.StaffId(DEMO_ID), source="test", changes={})
                         for title in ("First item", "Second item")]
        repo, _, head = origin_commits(self.path.parent)
        forms = (f"List {first.number}, {second.number}", f"List {first.number} and {second.number}",
                 f"List {first.number}/{second.number}", f"List {first.number}+{second.number}",
                 f"List {first.number} or {second.number}", f"List {first.number} & {second.number}")
        for form in forms:
            with self.subTest(form=form):
                sha = self.reference_commit(repo, "Fonts redraw", form, head)
                _ = self.path.write_text(LIST.replace("Fonts redraw | 2026-10-14", f"Fonts redraw | {sha}"))
                status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
                self.assertEqual((status, error), (0, ""))
                self.assertIn("change-review | Fonts redraw | no verdict | new item", output.splitlines())

    def test_backfill_refuses_conflicting_list_numbers_across_matching_nested_commits(self) -> None:
        leaf_item, nested_item, merge_item = [
            the_list.add(KEEPER_ID, title, owner=staff.StaffId(DEMO_ID), source="test", changes={})
            for title in ("Leaf item", "Nested merge item", "Top merge item")]
        repo, first, head = origin_commits(self.path.parent)

        leaf = self.reference_commit(repo, "Fonts redraw", f"List {leaf_item.number}", first)
        unit = self.reference_commit(repo, "Unit change", "Unit work", first)
        nested = self.reference_commit(repo, "Fonts redraw", f"List {nested_item.number}", unit, leaf)
        merge = self.reference_commit(repo, "Panels keep shields", f"List {merge_item.number}, {nested_item.number}", head, nested)
        unnamed = self.reference_commit(repo, "Merge unit", "Merge work", head, nested)
        original = LIST.replace("Panels keep shields | 2026-10-14", f"Panels keep shields | {merge}")
        _ = self.path.write_text(original.replace("Fonts redraw | 2026-10-14 | not yet", f"Fonts redraw | 2026-10-14 | {unnamed}"))
        args = ("backfill-items", "--list", str(self.path), "--repo", str(repo))
        status, output, error = run(*args)
        self.assertEqual((status, error), (0, ""))
        self.assertIn("change-review | Panels keep shields | no verdict | new item", output.splitlines())
        self.assertIn("change-review | Fonts redraw | no verdict | new item", output.splitlines())

    def test_backfill_uses_a_matching_trailer_to_skip_an_unrelated_merge_reference(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, first, head = origin_commits(self.path.parent)
        image = "012345abcdef"
        pictured = f"Change-Review: Font redraw | Open | Fonts redraw | image {image}"
        leaf = self.reference_commit(repo, "Update fonts", pictured, first)
        unit = self.reference_commit(repo, "Unrelated work", "Run checks", first)
        nested = self.reference_commit(repo, "Import fonts", "Import work", unit, leaf)
        mixed = self.reference_commit(repo, "Merge work", f"List {item.number}", head, nested)
        own = self.reference_commit(repo, "Merge fonts", f"List {item.number}\n\n{pictured}", head, leaf)
        original = f"""## To review

| # | Change | Merged | Image |
| --- | --- | --- | --- |
| C76 | Font redraw | {mixed} | {image} |
| C77 | Font redraw | {own} | {image} |
"""
        _ = self.path.write_text(original)
        status, output, error = run("backfill-items", "--list", str(self.path), "--repo", str(repo))
        self.assertEqual((status, error), (0, ""))
        self.assertIn("change-review | Font redraw | no verdict | new item", output.splitlines())
        self.assertIn(f"change-review | Font redraw | no verdict | List {item.number} (commit text)", output.splitlines())

    def _backfill_preview(self, *inputs: str) -> tuple[Path, str]:
        status, output, error = run("backfill-items", "--list", str(self.path), "--dry-run", *inputs)
        self.assertEqual((status, error), (0, ""))
        plan = self.path.parent / "approved.tsv"
        _ = plan.write_text(output)
        return plan, output

    def _backfill_backup(self, plan: Path, *inputs: str) -> tuple[str, ...]:
        backup = plan.with_name("backup")
        status, output, error = run("backfill-items", "--list", str(self.path),
                                    "--plan", str(plan), "--backup", str(backup), *inputs)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(output, plan.read_text())
        return ("--plan", str(plan), "--backup", str(backup))

    def _backfill_setup(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        args = ("backfill-items", "--list", str(self.path))
        inputs = ("--owner", "change-review=demo")
        plan, _ = self._backfill_preview(*inputs)
        return args, self._backfill_backup(plan, *inputs)

    def test_clear_item_removes_only_the_expected_review_cell(self) -> None:
        original = r"""## To review

| # | Change | Item | Check |
| --- | --- | --- | --- |
| C76 | Panels keep shields | L825 | Run A \| B |
| C77 | Fonts redraw | L346 | Change a font |

## Reviewed

| # | Change | Verdict | Date | Item |
| --- | --- | --- | --- | --- |
| C70 | Older | works | 2026-10-13 | L335 |
"""
        base = ("clear-item", "--list", str(self.path))
        duplicate = original.replace("| Item | Check |", "| Item | Item | Check |").replace(
            "| --- | --- | --- | --- |\n", "| --- | --- | --- | --- | --- |\n", 1).replace(
            "| L825 | Run", "| L346 | L825 | Run").replace("| L346 | Change a font", "| L346 |  | Change a font")
        for fixture, row, item, old, new, refusal in (
            (original, "C76", "L825", "| L825 | Run", "|  | Run", ""),
            (original, "C70", "L335", "| L335 |", "|  |", ""),
            (duplicate, "C76", "L825", "", "", f"{self.path}: `## To review` has more than one Item column\n"),
        ):
            with self.subTest(row=row, duplicate_item=bool(refusal)):
                _ = self.path.write_bytes(fixture.replace("\n", "\r\n").encode())
                before = self.path.read_bytes(), self.path.stat().st_mtime_ns
                args = (*base, "--row", row)
                if refusal:
                    self.assertEqual(run(*args, "--item", item), (1, "", refusal))
                    self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
                    continue
                self.assertEqual(run(*args, "--item", "L99"),
                                 (1, "", f"change-review/{row}: the Review Item cell contains {item}, expected L99\n"))
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
                self.assertEqual(run(*args, "--item", item), (0, f"change-review/{row}: cleared {item}\n", ""))
                expected = before[0].replace(old.encode(), new.encode(), 1)
                self.assertEqual(self.path.read_bytes(), expected)
                modified = self.path.stat().st_mtime_ns
                self.assertEqual(run(*args, "--item", item), (0, f"change-review/{row}: the Item cell is already empty\n", ""))
                self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (expected, modified))

    def test_backfill_close_skips_a_verdict_in_the_review_log(self) -> None:
        from scripts.production import delivery_store, merge_records

        path = change_review.list_file("demo")
        production = self.path.parent / "production.md"
        merge = "1234567890"
        _ = path.write_text(
            "## To review\n\n| # | Change | Merged | How to check | Item |\n| --- | --- | --- | --- | --- |\n"
            + f"| C1 | Keep the filter | {merge} | {delivery_store.HIDDEN_CHECK} | L1 |\n"
            + f"| C2 | Keep the selection | {merge} | {delivery_store.HIDDEN_CHECK} | L2 |\n"
            + f"| C3 | Keep the scroll position | {merge} | {delivery_store.HIDDEN_CHECK} | L3 |\n"
        )
        with mock.patch.object(change_review, "_commit"):
            change_review.record_review_log(
                path, "C1", "not works: The filter resets.", production,
                feedback_request_id=change_review.LIST_VERDICT_MARK + "fault",
            )
            change_review.record_review_log(
                path, "C3", "Check found a problem: not works: The scroll position changes.", production,
                who="validator",
            )
        before = path.read_bytes()
        keys = {(item, merge[:change_review.SHORT]) for item in ("L1", "L2", "L3")}
        selected = change_review.close_backfilled_entries(
            keys, merge_records.EARLIER_VERDICT, production, change_review.today(), write=False,
        )
        self.assertEqual(selected, ["demo/C2"])
        snapshot = change_review.review_snapshot(path)
        stale = replace(snapshot, pending=[{**row, "Review log": ""} for row in snapshot.pending])
        with (mock.patch.object(change_review, "review_snapshot", return_value=stale),
              mock.patch.object(change_review, "_commit")):
            closed = change_review.close_backfilled_entries(
                keys - {("L2", merge[:change_review.SHORT])},
                merge_records.EARLIER_VERDICT, production, change_review.today(),
            )
        self.assertEqual(closed, [])
        self.assertEqual(path.read_bytes(), before)

    def test_backfill_skips_the_internal_review_verdict(self) -> None:
        closed = "| C43 | Test timing | showrunner vet: closed as internal | 2026-10-29 |\n"
        _ = self.path.write_text(LIST + closed)
        _, preview = self._backfill_preview("--owner", "change-review=demo")
        self.assertNotIn("change-review/C43\t", preview)
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        self.assertIn(closed, self.path.read_text())

    def test_backfill_reopens_failed_returned_and_feedback_verdicts(self) -> None:
        _ = self.path.write_text(
            LIST + "| C71 | Failed check | Does not work | 2026-10-13 |\n"
            + "| C72 | Returned check | Showrunner vet: returned | 2026-10-13 |\n"
            + "| C73 | Feedback | I just gave feedback | 2026-10-13 |\n"
            + "| C74 | Old change | stale: other work took its place | 2026-10-13 |\n"
            + "| C75 | Held change | not ready for review | 2026-10-13 |\n"
        )
        _, preview = self._backfill_preview("--owner", "change-review=demo")
        keys = {line.split("\t", 1)[0] for line in preview.splitlines()[1:]}
        self.assertEqual(keys, {f"change-review/C{number}" for number in (71, 72, 73, 76, 77)})

    def test_backfill_restore_keeps_a_new_item_used_as_a_main_goal(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        item = list_records.load(KEEPER_ID, "L1")
        _ = the_list._set_goal(item.producer, item.id, keeper=KEEPER_ID)  # pyright: ignore[reportPrivateUsage]
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 1 new items. Kept 1 edited or referenced new items.", output)
        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ())

    def test_backfill_restore_keeps_an_investigation_destination(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        owner = staff.StaffId(DEMO_ID)
        record = investigation.write_record(owner, "Inspect the List item", "Check the item.", waiting_why="Check the item.")
        path = investigation.review_record_path(owner, record.id)
        destination = list_destination.ListDestination(KEEPER_ID, 1)
        _ = investigation.file_on_list(path, lambda _: destination)
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 1 new items. Kept 1 edited or referenced new items.", output)
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ())

    def test_backfill_restore_keeps_picture_destinations(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        root = self.path.parent / "review-links"
        shot = self.path.parent / "fixture.png"
        _ = shot.write_bytes(b"private picture")
        owner = staff.StaffId(DEMO_ID)
        with mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
            picture = images.register(shot, "Check the panel", owner, "List 1", list_item="L1")
            removed = images.register(shot, "Check the font", owner, "List 2", list_item="L2")
            images.delete(root, removed["id"])
            status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 0 new items. Kept 2 edited or referenced new items.", output)
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ())
        self.assertEqual(list_records.load(KEEPER_ID, "L2").reviews, ())
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))
        directory = images.images_root(root)
        self.assertEqual(image_store.read_record(directory / picture["id"]).get("list_item"), "L1")
        self.assertEqual(image_store.read_record(directory / removed["id"]).get("list_item"), "L2")

    def test_backfill_restore_uses_saved_answers_after_interrupted_picture_deletion(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        root = self.path.parent / "review-links"
        shot = self.path.parent / "fixture.png"
        _ = shot.write_bytes(b"private picture")
        directory = images.images_root(root)
        with mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(root)}):
            picture = images.register(shot, "Check the panel", staff.StaffId(DEMO_ID), "List 1", list_item="L1")
            picture_folder = directory / picture["id"]
            (picture_folder / image_store.RECORD).unlink()
            saved = (self.path, Path(backup[-1]) / "publication.json",
                     *(list_records.folder(KEEPER_ID) / f"L{number}.md" for number in (1, 2)))
            before = {path: path.read_bytes() for path in saved}

            status, output, error = run(*args, "--restore", backup[-1])
            self.assertEqual((status, output), (1, ""))
            self.assertIn(image_store.RECORD, error)
            self.assertEqual({path: path.read_bytes() for path in saved}, before)

            image_store.write_answers(directory, image_store.new_answers(picture))
            self.assertTrue(picture_folder.is_dir())
            status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 1 new items. Kept 1 edited or referenced new items.", output)
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ())
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))

    def test_backfill_restore_checks_references_before_changing_either_side(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        owner = staff.StaffId(DEMO_ID)
        record = investigation.write_record(owner, "Inspect the List item", "Check the item.", waiting_why="Check the item.")
        path = investigation.review_record_path(owner, record.id)
        _ = investigation.file_on_list(path, lambda _: list_destination.ListDestination(KEEPER_ID, 1))
        original = path.read_bytes()
        _ = path.write_bytes(original + b"\xff")
        saved = (self.path, Path(backup[-1]) / "publication.json",
                 *(list_records.folder(KEEPER_ID) / f"L{number}.md" for number in (1, 2)))
        before = {file: file.read_bytes() for file in saved}
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, output), (1, ""))
        self.assertIn("utf-8", error)
        self.assertEqual({file: file.read_bytes() for file in saved}, before)

        _ = path.write_bytes(original)
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 1 new items. Kept 1 edited or referenced new items.", output)
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ())
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))

    def test_backfill_restore_keeps_a_closed_pair_with_a_saved_item_cell(self) -> None:
        item = the_list.add(KEEPER_ID, "Existing", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = self.path.write_text(LIST.replace("| How to check |", "| How to check | Item |")
                                 .replace("| --- | --- | --- | --- | --- |", "| --- | --- | --- | --- | --- | --- |")
                                 .replace("| Launch Hana |", f"| Launch Hana | {item.id} |")
                                 .replace("| Change a font |", "| Change a font | |"))
        args, backup = self._backfill_setup()
        with mock.patch.object(change_review, "_publish_backfill_tables", side_effect=OSError("stop")):
            self.assertEqual(run(*args, "--write", *backup), (1, "", "stop\n"))
        _ = change_review.record_verdict(self.path, "C76", "works", date(2026, 12, 2), PRODUCTION)
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual(status, 0)
        self.assertIn("Kept 1 conflicting pairs", output)
        self.assertIn("change-review/C76: the review row is closed", error)
        row = next(row for row in change_review.review_rows(self.path) if row["#"] == "C76")
        self.assertEqual((row["Item"], row["Verdict"]), (item.id, "works"))
        self.assertEqual(list_records.load(KEEPER_ID, item.id).reviews, ("change-review/C76",))

    def test_backfill_creates_read_items(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        items = the_list.records(KEEPER_ID)
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertIs(item.state, list_records.ItemState.NEW)
            self.assertIs(item.unread_at, list_records.NoTimestamp.UNSET)

    def test_backfill_plan_and_write_link_both_sides_and_keep_closed_rows(self) -> None:
        target = the_list.add(KEEPER_ID, "Fonts", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.close(KEEPER_ID, target.id, "Fixed", source="test")
        target_path = the_list.change_backfill_item_path(KEEPER_ID, target.id)
        original = target_path.read_bytes().removesuffix(b"\n")
        _ = target_path.write_bytes(original)
        closed = "| C71 | Held change | not ready for review | 2026-10-13 |\n"
        _ = self.path.write_text(LIST + closed)
        matches = self.path.parent / "matches.tsv"
        _ = matches.write_text(f"key\titem\nchange-review/C77\t{target.id}\nchange-review/C70\t{target.id}\n")
        args = ("backfill-items", "--list", str(self.path))
        inputs = ("--owner", "change-review=demo", "--matches", str(matches))
        plan, preview = self._backfill_preview(*inputs)
        self.assertIn("change-review/C76\tnew item\t\tBug\tPanels keep shields\t", preview)
        self.assertIn("change-review/C77\tlink\tL1\t\t\t", preview)
        self.assertNotIn("C70\t", preview)
        self.assertNotIn("C71\t", preview)
        backup = self._backfill_backup(plan, *inputs)
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 1)
        status, written, error = run(*args, "--write", *backup)
        self.assertEqual((status, error), (0, ""))
        self.assertIn(closed, self.path.read_text())
        rows = {row["#"]: row.get("Item") for row in change_review.review_rows(self.path)}
        self.assertEqual(rows, {"C76": "L2", "C77": "L1", "C70": None, "C71": None})
        target = list_records.load(KEEPER_ID, "L1")
        self.assertEqual((target.state, target.reviews), (list_records.ItemState.CLOSED, ("change-review/C77",)))
        opened = list_records.load(KEEPER_ID, "L2")
        self.assertEqual((opened.title, opened.reviews, opened.state, opened.item_type),
                         ("Panels keep shields", ("change-review/C76",), list_records.ItemState.NEW,
                          list_records.ItemType.BUG))
        self.assertEqual(run(*args, "--dry-run", *inputs), (0, preview.splitlines()[0] + "\n", ""))
        self.assertEqual(run(*args, "--write", *backup), (0, written, ""))
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 2)
        self.assertEqual(run(*args, "--restore", backup[-1])[::2], (0, ""))
        self.assertEqual(target_path.read_bytes(), original)

    def test_backfill_plan_holds_an_unsure_match_and_uses_a_hand_match(self) -> None:
        target = the_list.add(KEEPER_ID, "Existing", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        shown = LIST.replace("Launch Hana |", f"Launch Hana for List {target.number} |")
        _ = self.path.write_text(shown)
        unsure = self.path.parent / "unsure.tsv"
        _ = unsure.write_text(f"key\titem\nchange-review/C76\tunsure {target.id}\n"
                              + f"change-review/C77\tunsure {target.id}\n")
        matches = self.path.parent / "matches.tsv"
        _ = matches.write_text(f"key\titem\nchange-review/C77\t{target.id}\n")
        _, plan = self._backfill_preview("--owner", "change-review=demo", "--unsure", str(unsure), "--matches", str(matches))
        self.assertIn("change-review/C76\tnew item from unsure\t\tBug\t", plan)
        self.assertIn("change-review/C77\tlink\tL1\t", plan)
        self.assertEqual(self.path.read_text(), shown)

    def test_backfill_restore_keeps_later_edits(self) -> None:
        target = the_list.add(KEEPER_ID, "Original", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        matches = self.path.parent / "matches.tsv"
        _ = matches.write_text(f"key\titem\nchange-review/C77\t{target.id}\n")
        inputs = ("--owner", "change-review=demo", "--matches", str(matches))
        plan, _ = self._backfill_preview(*inputs)
        args = ("backfill-items", "--list", str(self.path))
        backup = self._backfill_backup(plan, *inputs)
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        _ = change_review.record_verdict(self.path, "C76", "not works: test again", date(2026, 12, 2), PRODUCTION)
        later = the_list.add(KEEPER_ID, "Filed later", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        updated = the_list.update(KEEPER_ID, target.id, {"title": "Later title"}, source="test")
        _ = the_list.link(KEEPER_ID, target.id, ("another/C1",), source="test")
        counter = list_records.folder(KEEPER_ID) / ".next-number"
        value = counter.read_text()
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Restored 2 pairs. Kept 0 conflicting pairs.", output)
        self.assertIn("Removed 1 new items", output)
        rows = {row["#"]: row for row in change_review.review_rows(self.path)}
        self.assertEqual(rows["C76"]["Verdict"], "not works: test again")
        self.assertFalse(rows["C76"].get("Item"))
        self.assertFalse(rows["C77"].get("Item"))
        self.assertEqual(list_records.load(KEEPER_ID, target.id).title, updated.title)
        self.assertEqual(list_records.load(KEEPER_ID, target.id).reviews, ("another/C1",))
        self.assertEqual(list_records.load(KEEPER_ID, later.id), later)
        self.assertEqual(counter.read_text(), value)

    def test_backfill_restore_keeps_a_closed_pair_and_referenced_or_edited_items(self) -> None:
        additional = "| C79 | Another change | 2026-10-14 | not yet | See it |\n"
        _ = self.path.write_text(LIST.replace("## Questions", additional + "\n## Questions").replace(
            "Change a font |\n\n", "Change a font |\n"))
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        _ = change_review.record_verdict(self.path, "C76", "works", date(2026, 12, 2), PRODUCTION)
        _ = the_list.update(KEEPER_ID, "L2", {"title": "Edited new item"}, source="test")
        later = the_list.add(KEEPER_ID, "Depends on L3", owner=staff.StaffId(DEMO_ID), source="test",
                             changes={"related_to": (3,)})
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual(status, 0)
        self.assertIn("change-review/C76: the review row is closed", error)
        self.assertIn("Kept 1 conflicting pairs", output)
        self.assertIn("Kept 2 edited or referenced new items", output)
        rows = {row["#"]: row for row in change_review.review_rows(self.path)}
        self.assertEqual((rows["C76"]["Item"], rows["C76"]["Verdict"]), ("L1", "works"))
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ("change-review/C76",))
        self.assertEqual(list_records.load(KEEPER_ID, "L2").title, "Edited new item")
        self.assertEqual(list_records.load(KEEPER_ID, "L2").reviews, ())
        self.assertEqual(list_records.load(KEEPER_ID, "L3").reviews, ())
        self.assertEqual(list_records.load(KEEPER_ID, later.id), later)

    def test_backfill_restore_keeps_a_pair_whose_reverse_link_moved(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        other = the_list.add(KEEPER_ID, "New target", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = the_list.unlink(KEEPER_ID, "L1", ("change-review/C76",), source="test")
        _ = the_list.link(KEEPER_ID, other.id, ("change-review/C76",), source="test")
        status, _, error = run(*args, "--restore", backup[-1])
        self.assertEqual(status, 0)
        self.assertIn("change-review/C76: the reverse link changed. Kept the pair.", error)
        rows = {row["#"]: row.get("Item") for row in change_review.review_rows(self.path)}
        self.assertEqual(rows["C76"], "L1")
        self.assertFalse(rows["C77"])
        self.assertEqual(list_records.load(KEEPER_ID, other.id).reviews, ("change-review/C76",))

    def test_backfill_restore_keeps_a_reverse_key_from_before_the_pass(self) -> None:
        target = the_list.add(KEEPER_ID, "Original", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        original = the_list.link(KEEPER_ID, target.id, ("change-review/C77",), source="test")
        matches = self.path.parent / "matches.tsv"
        _ = matches.write_text(f"key\titem\nchange-review/C77\t{target.id}\n")
        inputs = ("--owner", "change-review=demo", "--matches", str(matches))
        plan, _ = self._backfill_preview(*inputs)
        backup = self._backfill_backup(plan, *inputs)
        args = ("backfill-items", "--list", str(self.path))
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        self.assertEqual(run(*args, "--restore", backup[-1])[::2], (0, ""))
        self.assertEqual(list_records.load(KEEPER_ID, target.id), original)
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))

    def test_backfill_allocates_after_a_new_item_between_backup_and_write(self) -> None:
        args, backup = self._backfill_setup()
        added = the_list.add(KEEPER_ID, "Filed after backup", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        self.assertEqual(added.id, "L1")
        status, written, error = run(*args, "--write", *backup)
        self.assertEqual((status, error), (0, ""))
        self.assertIn("change-review/C76\tnew item\tL2\t", written)
        self.assertIn("change-review/C77\tnew item\tL3\t", written)
        self.assertEqual(list_records.load(KEEPER_ID, added.id), added)

    def test_backfill_refuses_to_write_after_the_keeper_changes(self) -> None:
        args, backup = self._backfill_setup()
        other = fixture_member("producer", name="new-backfill-keeper")
        _ = self.enterContext(mock.patch.object(record_store, "list_keeper", return_value=other))
        allocated = the_list.add(other.id, "New keeper's item", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        self.assertEqual(allocated.id, "L1")
        self.assertEqual(run(*args, "--write", *backup),
                         (1, "", "The List producer changed after backup. Create a new backup.\n"))
        self.assertEqual(self.path.read_text(), LIST)
        self.assertEqual(the_list.change_item_records(), {"L1": list_records.ScannedListRow(other.id, allocated)})

    def test_backfill_refuses_a_pending_exchange_before_allocating(self) -> None:
        args, backup = self._backfill_setup()
        pending = record_store.state_root() / ".list-exchange-allocation"
        _ = pending.write_text(f"{'a' * 64} {KEEPER_ID}/L1\n")
        self.assertEqual(run(*args, "--write", *backup),
                         (1, "", f"{pending}: finish the pending List allocation before backfill\n"))
        self.assertFalse((list_records.folder(KEEPER_ID) / ".next-number").exists())
        self.assertEqual(self.path.read_text(), LIST)

    def test_backfill_finishes_after_a_stop_between_list_and_review(self) -> None:
        for retry in ("--write", "--restore"):
            with self.subTest(retry=retry), tempfile.TemporaryDirectory(dir=self.path.parent) as root:
                before = self.path
                self.path = Path(root) / before.name
                self.addCleanup(setattr, self, "path", before)
                _ = self.path.write_text(LIST)
                with mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(Path(root) / "state")}):
                    args, backup = self._backfill_setup()
                    with mock.patch.object(change_review, "_publish_backfill_tables", side_effect=OSError("stop")):
                        self.assertEqual(run(*args, "--write", *backup), (1, "", "stop\n"))
                    self.assertEqual(self.path.read_text(), LIST)
                    self.assertEqual(len(the_list.records(KEEPER_ID)), 2)
                    later = the_list.add(KEEPER_ID, "Filed after stop", owner=staff.StaffId(DEMO_ID),
                                         source="test", changes={})
                    _ = self.path.write_text(LIST + "\nLater review note.\n")
                    args = (*args, retry, *(backup if retry == "--write" else (backup[-1],)))
                    self.assertEqual(run(*args)[::2], (0, ""))
                    self.assertIn("Later review note.", self.path.read_text())
                    items = the_list.records(KEEPER_ID)
                    self.assertEqual(len(items), 3 if retry == "--write" else 1)
                    self.assertEqual(items[-1], later)
                    self.assertEqual({row.get("Item", "") for row in change_review.pending(self.path)},
                                     {"L1", "L2"} if retry == "--write" else {""})
                self.path = before

    def test_backfill_restores_an_unwritten_item_cell_after_a_later_verdict(self) -> None:
        args, backup = self._backfill_setup()
        with mock.patch.object(change_review, "_publish_backfill_tables", side_effect=OSError("stop")):
            self.assertEqual(run(*args, "--write", *backup), (1, "", "stop\n"))
        _ = change_review.record_verdict(self.path, "C76", "works", date(2026, 12, 2), PRODUCTION)
        self.assertEqual(run(*args, "--restore", backup[-1])[::2], (0, ""))
        self.assertEqual(the_list.records(KEEPER_ID), [])
        row = next(row for row in change_review.review_rows(self.path) if row["#"] == "C76")
        self.assertEqual(row["Verdict"], "works")
        self.assertFalse(row.get("Item"))

    def test_backfill_restore_retries_after_clearing_item_cells(self) -> None:
        args, backup = self._backfill_setup()
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        with mock.patch.object(change_review, "_publish_backfill_list", side_effect=OSError("stop")):
            self.assertEqual(run(*args, "--restore", backup[-1]), (1, "", "stop\n"))
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))
        self.assertEqual(len(the_list.records(KEEPER_ID)), 2)
        later = the_list.add(KEEPER_ID, "Filed during restore", owner=staff.StaffId(DEMO_ID), source="test",
                             changes={"related_to": (1,)})
        status, output, error = run(*args, "--restore", backup[-1])
        self.assertEqual((status, error), (0, ""))
        self.assertIn("Removed 1 new items. Kept 1 edited or referenced new items.", output)
        self.assertEqual([item.id for item in the_list.records(KEEPER_ID)], ["L1", later.id])
        self.assertEqual(list_records.load(KEEPER_ID, "L1").reviews, ())

    def test_backfill_write_uses_only_the_approved_scope(self) -> None:
        inputs = ("--owner", "change-review=demo")
        plan, _ = self._backfill_preview(*inputs)
        late_row = "| C78 | Filed after preview | 2026-10-15 | not yet | Later |"
        _ = self.path.write_text(LIST.replace("\n\n## Questions", f"\n{late_row}\n\n## Questions"))
        backup = self._backfill_backup(plan, *inputs)
        status, output, error = run("backfill-items", "--list", str(self.path), "--write", *backup)
        self.assertEqual((status, error), (0, ""))
        self.assertNotIn("C78", output)
        self.assertIn(late_row + "\n", self.path.read_text())
        self.assertEqual(len(the_list.records(KEEPER_ID)), 2)

    def test_backfill_refuses_to_write_a_changed_preview(self) -> None:
        args, backup = self._backfill_setup()
        plan = Path(backup[1])
        _ = plan.write_text(plan.read_text().replace("Panels keep shields", "Other title"))
        self.assertEqual(run(*args, "--write", *backup),
                         (1, "", "change-review/C76: the approved backfill row changed\n"))
        self.assertEqual(self.path.read_text(), LIST)
        self.assertEqual(the_list.records(KEEPER_ID), [])

    def test_backfill_checks_approved_row_identity_again_at_write(self) -> None:
        args, backup = self._backfill_setup()
        revised = LIST.replace("Launch Hana", "Launch it another way")
        _ = self.path.write_text(revised)
        self.assertEqual(run(*args, "--write", *backup),
                         (1, "", "change-review/C76: the review row changed since preview\n"))
        self.assertEqual(self.path.read_text(), revised)
        self.assertFalse((list_records.folder(KEEPER_ID) / ".next-number").exists())

    def test_backfill_refuses_a_row_id_repeated_in_both_sections(self) -> None:
        args, backup = self._backfill_setup()
        ambiguous = LIST + "| C76 | Different closed change | works | 2026-10-13 |\n"
        _ = self.path.write_text(ambiguous)
        self.assertEqual(run(*args, "--write", *backup), (1, "", "change-review/C76: repeated review row ID\n"))
        self.assertEqual(self.path.read_text(), ambiguous)
        self.assertFalse((list_records.folder(KEEPER_ID) / ".next-number").exists())

    def test_backfill_write_and_restore_preserve_an_intervening_git_commit(self) -> None:
        def git(*argv: str) -> str:
            return subprocess.run(["git", "-C", str(self.path.parent), *argv], check=True,
                                  capture_output=True, text=True).stdout.strip()

        _ = git("init", "-q", "-b", "main")
        _ = git("add", self.path.name)
        _ = git("commit", "-qm", "Original review table")
        args, backup = self._backfill_setup()
        _ = git("commit", "--allow-empty", "-qm", "Commit after backup")
        self.assertEqual(run(*args, "--write", *backup)[::2], (0, ""))
        committed = self.path.read_text() + "\nA later note.\n"
        _ = self.path.write_text(committed)
        _ = git("commit", "-qam", "Commit after write")
        head = git("rev-parse", "HEAD")
        index = git("ls-files", "--stage")
        self.assertEqual(run(*args, "--restore", backup[-1])[::2], (0, ""))
        self.assertEqual((git("rev-parse", "HEAD"), git("ls-files", "--stage")), (head, index))
        self.assertEqual(git("show", f"HEAD:{self.path.name}"), committed.strip())
        self.assertIn("A later note.", self.path.read_text())
        self.assertTrue(all(not row.get("Item") for row in change_review.review_rows(self.path)))
        _ = change_review.record_verdict(self.path, "C76", "works", date(2026, 12, 2), PRODUCTION)
        self.assertNotEqual(git("rev-parse", "HEAD"), head)
        self.assertEqual(git("show", f"HEAD:{self.path.name}"), self.path.read_text().strip())
        self.assertEqual(git("status", "--porcelain", "--", self.path.name), "")

    def test_backfill_backup_finds_every_owner_before_it_writes_a_list(self) -> None:
        first = self.path.parent / "change-review - first.md"
        second = self.path.parent / "change-review - second.md"
        _ = first.write_text(LIST)
        _ = second.write_text(LIST)
        backup = self.path.parent / "backup"
        plan = self.path.parent / "approved.tsv"
        status, output, error = run("backfill-items", "--dry-run", "--owner", "first=demo", "--owner", "second=demo")
        self.assertEqual((status, error), (0, ""))
        _ = plan.write_text(output)
        self.assertEqual(run("backfill-items", "--plan", str(plan), "--backup", str(backup), "--owner", "first=demo"),
                         (1, "", "second/C76: no owner; give --owner second=<name>\n"))
        self.assertFalse(backup.exists())
        self.assertEqual((first.read_text(), second.read_text()), (LIST, LIST))
        self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])

    def test_backfill_write_refuses_an_unsure_match_before_any_write(self) -> None:
        matches = self.path.parent / "matches.tsv"
        _ = matches.write_text("key\titem\nchange-review/C77\tunsure L28\n")
        self.assertEqual(run("backfill-items", "--dry-run", "--list", str(self.path), "--matches", str(matches)),
                         (1, "", f"{matches}: change-review/C77: write a List item such as L698, or new, not 'unsure L28'\n"))
        self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])

    def test_backfill_write_refuses_an_unknown_owner_and_options_without_write(self) -> None:
        self.assertEqual(run("backfill-items", "--dry-run", "--list", str(self.path)),
                         (1, "", "change-review/C76: no owner; give --owner change-review=<name>\n"))
        self.assertEqual(run("backfill-items", "--dry-run", "--list", str(self.path), "--owner", "change-review=nobody"),
                         (1, "", "--owner change-review=nobody: give LIST=NAME with one showrunner or producer NAME\n"))
        self.assertEqual(run("backfill-items", "--list", str(self.path), "--matches", "matches.tsv"),
                         (1, "", "Use --dry-run or --backup to plan with --owner, --matches or --unsure.\n"))
        self.assertEqual(run("backfill-items", "--write", "--list", str(self.path)),
                         (1, "", "backfill-items --write needs --backup DIR\n"))
        self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])

    def test_backfill_trial_maps_rows_and_writes_slices_without_a_list_write(self) -> None:
        closed = the_list.add_change_item("Shields", owner=staff.StaffId(DEMO_ID), review_key="change-review/C76",
                                          source="test")
        _ = the_list.close(KEEPER_ID, closed, "Change review verdict: works", source="test")
        named = the_list.add(KEEPER_ID, "Fonts", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        _ = self.path.write_text(LIST.replace("| Change a font |", f"| Change a font, as in List {named.number} |")
                                 + "| C71 | Failed check | not works | 2026-10-13 |\n")
        folder = self.path.parent / "trial"
        self.assertEqual(run("backfill-items", "--list", str(self.path), "--trial", str(folder), "--slices", "2"),
                         (0, "change-review: 2 matched (1 reviews key, 1 row text), 2 left\n"
                          + "2 matched, 2 left in 2 slices of 1 rows or fewer\n", ""))
        self.assertEqual((folder / "trial.tsv").read_text().splitlines(), [
            "key\tchange\tverdict\tcommits\titem\tmatch\tplan",
            f"change-review/C76\tPanels keep shields\t\t\t{closed}\treviews key\tlink, item closed",
            f"change-review/C77\tFonts redraw\t\t\t{named.id}\trow text\tlink, item open",
            "change-review/C70\tOlder\tworks\t\t\t\tbefore the List",
            "change-review/C71\tFailed check\tnot works\t\t\t\tnew item, open"])
        self.assertEqual([(folder / f"slice-{number}.tsv").read_text() for number in (1, 2)],
                         ["key\tchange\tverdict\tcommits\titem\nchange-review/C70\tOlder\tworks\t\t\n",
                          "key\tchange\tverdict\tcommits\titem\nchange-review/C71\tFailed check\tnot works\t\t\n"])
        self.assertEqual(len(the_list.records(KEEPER_ID, include_closed=True)), 2)
        self.assertEqual(run("backfill-items", "--list", str(self.path), "--trial", str(folder)),
                         (1, "", "backfill-items takes --trial and --slices together\n"))

    def test_backfill_reports_links_and_verdicts_without_writing(self) -> None:
        first = the_list.add(KEEPER_ID, "Existing review", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        first = the_list.link(KEEPER_ID, first.id, ("change-review/C76",), source="test")
        second = the_list.add(KEEPER_ID, "Commit request", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        repo, _, head = origin_commits(self.path.parent)
        production = repo / "demo-production.md"
        _ = production.write_text("# Backfill production\n")
        _ = fixture_member("showrunner", name="backfill", doc=staff.LiveDoc(remote.local_machine(), production))
        sha = self.reference_commit(repo, "Fonts redraw", f"List {second.number}", head)
        frontmatter = f'---\nproductions:\n  - "{production}"\n---\n'
        original = frontmatter + LIST.replace("Fonts redraw | 2026-10-14", f"Fonts redraw | 2026-10-14 · {sha}")
        original = original.replace("\n\n## Questions: later", "\n| C78 | New change | 2026-10-14 | | Read |\n\n## Questions: later")
        original += ("| C71 | Failed check | Does not work | 2026-10-13 |\n"
                     "| C72 | Other verdict | fine | 2026-10-13 |\n")
        _ = self.path.write_text(original)
        args = ("backfill-items", "--list", str(self.path), "--repo", str(self.path.parent))
        expected = ("change-review | Panels keep shields | no verdict | List 1 (reviews key)\n"
                    "change-review | Fonts redraw | no verdict | List 2 (commit text)\n"
                    "change-review | New change | no verdict | new item\n"
                    "change-review | Older | works | new item\n"
                    "change-review | Failed check | Does not work | new item\n"
                    "change-review | Other verdict | fine | new item\n")
        with mock.patch.object(change_review, "lists_directory", side_effect=ValueError("no configured directory")):
            self.assertEqual(run(*args), (0, expected, ""))
            status, preview, error = run(*args, "--dry-run", "--owner", "change-review=demo")
        self.assertEqual((status, error), (0, ""))
        header, *lines = preview.splitlines()
        self.assertEqual(header, "key\taction\titem\ttype\tnew item title\trow identity")
        self.assertEqual([line.rsplit("\t", 1)[0] for line in lines],
                         ["change-review/C76\tlink\tL1\t\t",
                          "change-review/C77\tlink\tL2\t\t",
                          "change-review/C78\tnew item\t\tEnhancement\tNew change",
                          "change-review/C71\tnew item\t\tBug\tFailed check"])
        for line in lines:
            self.assertRegex(line.rsplit("\t", 1)[1], r"^[a-f0-9]{64}$")
        self.assertEqual(self.path.read_text(), original)
        self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [first, second])

    def test_the_first_row_creates_a_missing_list_from_the_skeleton(self) -> None:
        rows = change_review.append_rows(self.fresh, pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 15), "", PRODUCTION, record=staff.snapshot())
        image = change_review.pending(self.fresh)[0][change_review.IMAGE]
        self.assertEqual(rows, [f"| C1 | A | 2026-10-15 | B. You see: C | {DEMO_ID} |  | {image} |"])
        self.assertEqual(self.fresh.read_text(encoding="utf-8").split("\n\n## To review")[0], "\n".join([
            "---", 'date_created: "[[2026-10-15]]"', 'date_modified: "[[2026-10-15]]"', "productions:",
            '  - "~/worktrees/demo-trunk/docs/plans/demo-production.md"', "showrunner: natedev", "---", "",
            "# natedev showrunner: changes to review", "",
            'Ask for "change review" any time to walk it one change at a time. A reviewed row moves to Reviewed '
            + "with your verdict."]))
        self.assertIn(f"| --- | --- | --- | --- | --- | --- | --- |\n| C1 | A | 2026-10-15 | B. You see: C | {DEMO_ID} |  | {image} |\n\n## Reviewed", self.fresh.read_text(encoding="utf-8"))

    def test_add_takes_the_next_number_and_fills_the_mac_build_column_only_where_the_table_has_one(self) -> None:
        repo, *commits = origin_commits(self.path.parent)
        merged = commits[-1][:8]
        request = "a" * 32
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(run_with_image("add", "--repo", str(repo), "--production", DOC, "--list", str(self.path), "--change", "Tabs | spaces", "--check", "Look",
                                 "--see", "It", "--merged", merged, "--request-id", request), (0, "C81\n", ""))
        image = change_review.pending(self.path)[-1][change_review.IMAGE]
        self.assertIn(f"| C81 | Tabs \\| spaces | 2026-11-13 16:20 · {merged} | not yet | Look. You see: It | {DEMO_ID} |  | {image} | L1 | {request} |\n\n## Questions",
                      self.path.read_text(encoding="utf-8"))
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.fresh), "--change", "A", "--check", "B", "--see", "C")[1], "C1\n")
        self.assertIn("| C1 | A | 2026-11-13 16:20 | B. You see: C |", self.fresh.read_text(encoding="utf-8"))

    def test_add_saves_the_row_if_the_list_has_no_active_producer(self) -> None:
        with mock.patch.object(record_store, "list_keeper", return_value=None):
            result = run_with_image("add", "--production", DOC, "--list", str(self.path),
                                    "--change", "A", "--check", "B", "--see", "C")
        self.assertEqual(result, (0, "C81\n",
                                 "change review: change-review/C81: Item stays empty. The List has no active producer.\n"))
        row = next(row for row in change_review.pending(self.path) if row["#"] == "C81")
        self.assertEqual((row["Change"], row["Item"]), ("A", ""))

    def test_add_refuses_a_second_row_for_the_same_merge_and_change_in_a_short_or_long_hash(self) -> None:
        repo, first, second = origin_commits(self.path.parent)
        short, long_hash, other = first[:7], first[:8], second[:8]
        add = ("add", "--repo", str(repo), "--production", DOC, "--list", str(self.path), "--change", "Tabs", "--check", "Look", "--see", "It")
        self.assertEqual(run_with_image(*add, "--merged", short)[:2], (0, "C81\n"))
        before = self.path.read_text(encoding="utf-8")
        for merged in (long_hash, short):
            with self.subTest(merged=merged):
                code, output, error = run_with_image(*add, "--merged", merged)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(f"C81 already holds that change from merge {merged}", error)
                self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        # A different merge or change receives a new row.
        self.assertEqual(run_with_image(*add, "--merged", other)[:2], (0, "C82\n"))
        self.assertEqual(run_with_image(*add[:-6], "--change", "Spaces", "--check", "Look", "--see", "It", "--merged", long_hash)[:2],
                         (0, "C83\n"))

    def test_a_style_productions_change_is_credited_to_its_parent(self) -> None:
        parent = self.path.parent / "parent-production.md"
        _ = parent.write_text("- **Merge branch:** main\n", encoding="utf-8")
        style = self.path.parent / "parent-style-production.md"
        _ = style.write_text("- **Kind:** style\n- **Parent production:** /stale/parent-production.md\n", encoding="utf-8")
        owner = fixture_member("showrunner", name="parent", doc=staff.LiveDoc(remote.local_machine(), parent))
        _ = fixture_member("showrunner", name="parent-style", parent=owner.id,
                           doc=staff.LiveDoc(remote.local_machine(), style))
        record = staff.snapshot()
        self.assertEqual(change_review.credited(style, record), parent)
        self.assertEqual(change_review.credited(parent, record), parent)
        rows = change_review.append_rows(self.path, pictured_changes([Visible("A", "B", "C")]), date(2026, 10, 27), "216c4e1d", style,
                                         owners=[style], record=staff.snapshot())
        self.assertEqual(next(row for row in change_review.pending(self.path)
                              if row["#"] == rows[0].split()[1])["Production"], owner.id)
        rows = change_review.append_rows(self.path, pictured_changes([Visible("D", "B", "C")]), date(2026, 10, 27), "", style, record=staff.snapshot())
        self.assertEqual(next(row for row in change_review.pending(self.path)
                              if row["#"] == rows[0].split()[1])["Production"], owner.id)

    def test_add_holds_each_folder_by_the_new_row(self) -> None:
        held = self.path.parent / "shown-repo"
        held.mkdir()
        with mock.patch.dict(os.environ, {scratch.HOLDS_ENV: str(self.path.parent / "holds.json")}):
            code, output, _ = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B",
                                  "--see", "C", "--hold", str(held))
            self.assertEqual(code, 0)
            row = output.splitlines()[0]
            self.assertEqual(scratch.holds()[os.path.realpath(held)]["task"], f"row:{change_review._owner(self.path)}-{row}")  # pyright: ignore[reportPrivateUsage]

    def test_back_to_back_adds_in_one_shell_each_append_the_next_number(self) -> None:
        changes = [Visible("cargo-handler nests a showrunner | inside its parent", "Open the handler on natedev",
                           "the showrunner tile sits inside its parent"),
                   Visible("tile titles carry the role: showrunner, unit director", "read the tile titles",
                           "each title names its role"),
                   Visible("cargo-tile no longer panics at startup", "start it in a natedev terminal",
                           "The panic log gains no entries"),
                   Visible("cargo-berth gives each phase its own reservation", "Run this command: `cargo-berth board | grep phase`",
                           "one line per phase")]
        repo, *commits = origin_commits(self.path.parent)
        script = str(Path(change_review.__file__))
        python = str(Path(__file__).resolve().parents[1] / "lib/py")
        environment = os.environ.copy()
        with ForkChildren() as children:
            for path, first in ((self.fresh, 1), (self.path, 81)):
                numbers: list[str] = []
                for item in changes:
                    arguments = ["add", "--repo", str(repo), "--production", DOC, "--list", str(path),
                                 "--change", item.change, "--check", item.check, "--see", item.see,
                                 "--merged", commits[-1][:8], "--image", fixture_image()]
                    if path == self.fresh and not numbers:
                        result = subprocess.run([python, "-m", "scripts.console_text.test_support", script, *arguments], capture_output=True,
                                                text=True, check=True, timeout=TEST_HANG_GUARD_SECS)
                    else:
                        child = children.start(lambda arguments=arguments: run_review_child(arguments, environment))
                        result = child.result()
                        self.assertEqual(result.returncode, 0, result.stderr)
                    numbers.append(result.stdout.strip())
                self.assertEqual(numbers, [f"C{number}" for number in range(first, first + len(changes))])
                rows = [row for row in change_review.pending(path) if row["#"] in numbers]
                self.assertEqual([(row["#"], row["Change"], row[change_review.CHECK]) for row in rows],
                                 [(number, item.change, item.how()) for number, item in zip(numbers, changes)])

    def test_add_refuses_an_empty_or_multi_line_part_and_writes_nothing(self) -> None:
        for change, check, see in (("", "Look", "It"), ("A", " ", "It"), ("A\nB", "Look", "It"), ("A", "Look", "")):
            code, _, error = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", change, "--check", check,
                                 "--see", see)
            self.assertEqual(code, 1)
            self.assertIn("needs one line of words", error)
        self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)

    def test_add_without_see_is_refused_and_writes_nothing(self) -> None:
        code, output, error = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "Look")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("--see needs one line of words", error)
        self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)

    def test_edit_rewrites_one_row_in_place_and_keeps_its_id_merged_cell_and_place(self) -> None:
        image = fixture_image()
        written = ("| C76 | Panels \\| shields stay | 2026-10-14 | not yet | Run `hana` in a natedev terminal. "
                   + f"You see: Each panel keeps its shield | {image} |")
        self.assertEqual(run("edit", "--production", DOC, "--list", str(self.path), "--row", "C76",
                             "--change", "Panels | shields stay", "--check", "Run `hana` in a natedev terminal",
                             "--see", "Each panel keeps its shield", "--image", image), (0, written + "\n", ""))
        expected = LIST.replace("How to check |\n", "How to check | Image |\n")
        expected = expected.replace("| --- | --- | --- | --- | --- |\n", "| --- | --- | --- | --- | --- | --- |\n", 1)
        expected = expected.replace("| C76 | Panels keep shields | 2026-10-14 | not yet | Launch Hana |", written)
        expected = expected.replace("| C77 | Fonts redraw | 2026-10-14 | not yet | Change a font |",
                                    "| C77 | Fonts redraw | 2026-10-14 | not yet | Change a font | |")
        self.assertEqual(self.path.read_text(encoding="utf-8").split("\n---\n\n", 1)[1], expected)

    def test_edit_keeps_check_line_breaks_and_pipes_in_one_table_row(self) -> None:
        check = 'Steps:\r\n- Run A | B\r\n- Run C'
        see = 'Results:\n1. One\n2. Two | three'
        code, output, error = run_with_image('edit', '--production', DOC, '--list', str(self.path), '--row', 'C76',
                                  '--change', 'Panels keep shields', '--check', check, '--see', see)
        self.assertEqual((code, error), (0, ''))
        expected = 'Steps:\n- Run A | B\n- Run C. You see: Results:\n1. One\n2. Two | three'
        row = next(row for row in change_review.pending(self.path) if row['#'] == 'C76')
        self.assertEqual(row[change_review.CHECK], expected)
        lines = [line for line in self.path.read_text().splitlines() if line.startswith('| C76 |')]
        self.assertEqual(lines, [output.rstrip('\n')])
        self.assertIn('Steps:<br>- Run A \\| B<br>- Run C.', lines[0])
        self.assertIn('2. Two \\| three', lines[0])

    def test_edit_stores_each_line_separator_in_one_table_row(self) -> None:
        for separator in ('\n', '\r\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\x85', '\u2028', '\u2029'):
            with self.subTest(separator=repr(separator)):
                _ = self.path.write_text(LIST, encoding='utf-8')
                code, output, error = run_with_image('edit', '--production', DOC, '--list', str(self.path), '--row', 'C76',
                                          '--change', 'Panels keep shields', '--check', f'First{separator}- Second',
                                          '--see', 'Both remain')
                self.assertEqual((code, error), (0, ''))
                text = self.path.read_text(encoding='utf-8')
                self.assertIn('| First<br>- Second. You see: Both remain |', text)
                self.assertEqual([line for line in text.splitlines() if line.startswith('| C76 |')],
                                 [output.rstrip('\n')])
                row = next(row for row in change_review.pending(self.path) if row['#'] == 'C76')
                self.assertEqual(row[change_review.CHECK], 'First\n- Second. You see: Both remain')

    def test_saved_verdicts_keep_typed_break_tags_and_line_breaks_unchanged(self) -> None:
        for verdict in ('The <br> tag is visible', r'The <\br> tag is visible',
                        r'The <\\br> tag is visible', 'a <br> b | c', 'x\n<br>y', 'x\\\ny'):
            with self.subTest(verdict=verdict):
                _ = self.path.write_text(LIST, encoding='utf-8')
                _ = change_review.record_verdict(self.path, 'C76', verdict, date(2026, 11, 5), PRODUCTION)
                row = next(row for row in change_review.review_rows(self.path) if row['#'] == 'C76')
                self.assertEqual(row['Verdict'], verdict)
                before = self.path.read_bytes()
                repeated = change_review.record_verdict(self.path, 'C76', verdict, date(2026, 11, 5), PRODUCTION)
                self.assertIsInstance(repeated, change_review.VerdictAlreadyRecorded)
                self.assertEqual(self.path.read_bytes(), before)

    def test_a_multiline_check_stays_with_a_classified_row_after_a_verdict(self) -> None:
        item = Visible('Panels keep shields', '- Run A\n- Run B', 'Both remain')
        _ = change_review.edit_row(self.path, 'C76', item, date(2026, 11, 5), PRODUCTION, image=fixture_row_image(self.path, 'C76'))
        _ = change_review.set_row_kind(self.path, 'C76', 'See in action', PRODUCTION)
        _ = change_review.record_verdict(self.path, 'C76', 'not works', date(2026, 11, 5), PRODUCTION)
        saved = next(row for row in change_review.review_rows(self.path) if row['#'] == 'C76')
        self.assertEqual(saved[change_review.CHECK], item.how())
        self.assertEqual(saved['Verdict'], 'not works')

    def test_edit_refuses_a_row_not_to_review_and_a_missing_part(self) -> None:
        for row in ("C70", "C99", "76"):
            code, output, error = run_with_image("edit", "--production", DOC, "--list", str(self.path), "--row", row,
                                      "--change", "A", "--check", "B", "--see", "C")
            self.assertEqual((code, output), (1, ""), row)
            self.assertEqual(len(error.splitlines()), 1, row)
        self.assertIn("C99 is not on the list to review", run_with_image("edit", "--production", DOC, "--list", str(self.path),
                                                              "--row", "C99", "--change", "A", "--check", "B",
                                                              "--see", "C")[2])
        self.assertIn("--see needs one line of words", run_with_image("edit", "--production", DOC, "--list", str(self.path),
                                                           "--row", "C76", "--change", "A", "--check", "B")[2])
        self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)

    def test_show_prints_only_the_first_row_to_review_and_leaves_the_list_as_it_is(self) -> None:
        self.assertEqual(run("show", "--list", str(self.path)), (0, (
            "Panels keep shields\n  How to check: Launch Hana\n  Merged: 2026-10-14\n  On the Mac build: not yet\n  --row change-review/C76\n\n"
            + "1 more to review\n"), ""))
        self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)
        self.assertEqual(run("show", "--list", str(self.fresh)), (0, "nothing to review\n", ""))
        self.assertFalse(self.fresh.parent.exists())
        for row, expected_code, expected_text in (
            ("C77", 0, "Fonts redraw"),
            ("C999", 1, "The change is not on a review list."),
        ):
            with self.subTest(row=row):
                code, output, error = run("show", "--production", DOC, "--list", str(self.path), "--row", row)
                self.assertEqual(code, expected_code)
                self.assertIn(expected_text, output if code == 0 else error)
                if code == 0:
                    self.assertIn(f"  --row change-review/{row}", output.splitlines())
                    self.assertNotIn("C76", output)
                    self.assertEqual(error, "")
                else:
                    self.assertEqual(output, "")
                self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)

    def test_the_most_urgent_row_shows_first_and_the_shown_row_stays_until_its_verdict(self) -> None:
        def add(*rank: str) -> str:
            code, out, error = run_with_image("add", "--production", DOC, "--list", str(self.fresh), "--change", f"change {len(rank)}",
                                   "--check", "B", "--see", "C", *rank)
            self.assertEqual((code, error), (0, ""))
            return out.strip()

        def shown() -> str:
            output = run("show", "--list", str(self.fresh))[1]
            identity, = [line.removeprefix("  --row ") for line in output.splitlines() if line.startswith("  --row ")]
            self.assertTrue(identity.startswith("demo/"))
            return identity.rpartition("/")[2]

        normal = add()
        self.assertEqual(shown(), normal)
        blocks = add("--urgency", "blocks")
        soon = add("--urgency", "soon", "--due", "2026-10-22")
        # The shown row stays current while a more urgent one waits.
        self.assertEqual(shown(), normal)
        text = self.fresh.read_text(encoding="utf-8")
        self.assertLess(text.index(f"| {normal} |"), text.index(f"| {blocks} |"))
        self.assertLess(text.index(f"| {blocks} |"), text.index(f"| {soon} |"))
        self.assertIn(f"| {soon} | change 4 | ", text)
        self.assertIn("| soon, due 2026-10-22 |", text)
        _ = run("verdict", "--production", DOC, "--list", str(self.fresh), "--row", normal, "--verdict", "works")
        self.assertEqual(shown(), blocks)
        # The user's mark takes the slot after the shown row.
        self.assertEqual(run("mark-important", "--production", DOC, "--list", str(self.fresh), "--row", soon)[0], 0)
        self.assertIn(f"| {soon} | change 4 |", self.fresh.read_text(encoding="utf-8"))
        self.assertEqual(shown(), blocks)
        _ = run("verdict", "--production", DOC, "--list", str(self.fresh), "--row", blocks, "--verdict", "works")
        self.assertEqual(shown(), soon)

    def test_a_row_waits_for_its_prerequisite_and_a_bad_level_is_refused(self) -> None:
        _ = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C",
                "--urgency", "blocks", "--after", "C77")
        text = self.path.read_text(encoding="utf-8")
        self.assertLess(text.index("| C77 |"), text.index("| C81 |"))
        self.assertLess(text.index("| C81 |"), text.index("| C76 |"))
        header = "| # | Change | Merged | On the Mac build | How to check | Urgency | Production | Producer | Image | Item | Add request |"
        self.assertIn(f"{header}\n| {' | '.join(['---'] * 11)} |", text)
        self.assertIn("| C76 | Panels keep shields | 2026-10-14 | not yet | Launch Hana | |", text)
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B",
                             "--see", "C", "--urgency", "soon")[0], 1)
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B",
                             "--see", "C", "--after", "later")[0], 1)

    def test_a_verdict_moves_the_row_to_the_top_of_reviewed(self) -> None:
        self.assertEqual(change_review.record_verdict(self.path, "C76", "Works, thanks", date(2026, 10, 15), PRODUCTION),
                         change_review.VerdictRecorded(change_review.RecordedMerge("2026-10-14")))
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("| C76 | Panels keep shields | 2026-10-14", text.split("## Reviewed")[0])
        self.assertIn("| # | Change | Verdict | Date | Merged |", text)
        self.assertIn("| --- | --- | --- | --- | --- |\n| C76 | Panels keep shields | Works, thanks | 2026-10-15 | 2026-10-14 |\n| C70 |", text)

    def test_withdraw_an_open_row_and_keep_the_users_words_and_time(self) -> None:
        words = "The panels are back | Keep the café sign.\u2028Keep the panels.\u2029Keep the shields.\u0085Keep the fonts."
        arguments = ("withdraw", "--production", DOC, "--list", str(self.path), "--row", "C76", "--reason", words)
        self.enterContext(mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.path.parent / "review-links")}))
        folder = scratch.new(f"row:{self.path.stem}-C76", "withdraw")
        _ = change_review.hold_for_row(self.path, "C76", [str(folder)])
        held = os.path.realpath(folder)
        self.assertIn(held, scratch.holds())
        caller = showrunners.owner_for("fixture")
        with (mock.patch.object(change_review, "now", return_value=ADD_TIME),
              mock.patch.object(staff, "runtime_id", return_value=caller.current_session)):
            with mock.patch.object(scratch, "end", side_effect=scratch.ScratchError("fixture cleanup failed")):
                code, output, error = run(*arguments)
            self.assertEqual((code, error), (0, ""))
            self.assertIn("scratch not removed: fixture cleanup failed", output)
            self.assertIn(held, scratch.holds())
            before = self.path.read_bytes()
            with mock.patch.object(scratch, "end", side_effect=conf.Unusable("fixture scratch configuration is unavailable")):
                code, output, error = run(*arguments)
            self.assertEqual((code, error), (0, ""))
            self.assertIn("scratch not removed: fixture scratch configuration is unavailable", output)
            self.assertIn(held, scratch.holds())
            self.assertEqual(self.path.read_bytes(), before)
            code, _, error = run(*arguments)
            self.assertEqual(code, 0)
        self.assertIn(f"kept for a manual removal list: {folder} (scratch,", error)
        self.assertTrue(folder.is_dir())
        self.assertGreater(scratch.holds()[held]["ended"], 0)
        self.assertEqual(self.path.read_bytes(), before)
        snapshot = change_review.review_snapshot(self.path)
        self.assertEqual([row["#"] for row in snapshot.pending], ["C77"])
        row = next(row for row in snapshot.reviewed if row["#"] == "C76")
        self.assertEqual((row["Verdict"], row["Date"], row["Merged"]), ("withdrawn", "2026-11-13", "2026-10-14"))
        self.assertIn("café", row["Review log"])
        self.assertEqual(review_events.decode(row["Review log"]),
                         (review_events.ReviewLog(ADD_TIME, "fixture", f"Withdrawn: {words}"),))

    def test_withdraw_a_reviewed_row_and_keep_its_previous_verdict(self) -> None:
        words = "The change was reverted"
        with (mock.patch.object(change_review, "now", return_value=ADD_TIME),
              mock.patch.object(staff, "runtime_id", return_value=DEMO_ID)):
            code, _, error = run("withdraw", "--production", DOC, "--list", str(self.path),
                                 "--row", "C70", "--reason", words)
            self.assertEqual(code, 0, error)
        snapshot = change_review.review_snapshot(self.path)
        self.assertEqual([row["#"] for row in snapshot.pending], ["C76", "C77"])
        row, = snapshot.reviewed
        self.assertEqual((row["#"], row["Verdict"], row["Date"]), ("C70", "withdrawn", "2026-11-13"))
        previous, withdrawal = review_events.decode(row["Review log"])
        self.assertEqual((previous.who, previous.words, previous.time.date()), ("nate", "works", date(2026, 10, 13)))
        self.assertEqual(withdrawal, review_events.ReviewLog(ADD_TIME, "demo", f"Withdrawn: {words}"))

    def test_reopen_restores_the_queue_place_and_appends_one_event(self) -> None:
        _ = self.path.write_text(LIST
            .replace("How to check |\n", "How to check | Urgency | Production |\n")
            .replace("| --- | --- | --- | --- | --- |\n", "| --- | --- | --- | --- | --- | --- | --- |\n")
            .replace("Launch Hana |\n", f"Launch Hana | later | {DEMO_ID} |\n")
            .replace("Change a font |\n", "Change a font | | |\n"), encoding="utf-8")
        target = ("--production", DOC, "--list", str(self.path), "--row", "C76")
        change_review.record_review_log(self.path, "C76", "A previous note", PRODUCTION, event_time=ADD_TIME)
        before = change_review.pending(self.path)
        self.assertEqual([row["#"] for row in before], ["C77", "C76"])
        reason = "The change is ready again"
        with (mock.patch.object(change_review, "now", return_value=ADD_TIME),
              mock.patch.object(staff, "runtime_id", return_value=DEMO_ID)):
            self.assertEqual(run("withdraw", *target, "--reason", "Check the new result"),
                             (0, "Panels keep shields withdrawn\n", ""))
            withdrawn = next(row for row in change_review.review_snapshot(self.path).reviewed if row["#"] == "C76")
            self.assertEqual(run("reopen", *target, "--reason", reason), (0, "Panels keep shields reopened\n", ""))
        snapshot = change_review.review_snapshot(self.path)
        rows = [dict(row) for row in snapshot.pending]
        log = rows[-1].pop("Review log")
        _ = before[-1].pop("Review log")
        self.assertEqual(rows, before)
        self.assertEqual([row["#"] for row in snapshot.reviewed], ["C70"])
        self.assertEqual(review_events.decode(log), (
            *review_events.decode(withdrawn["Review log"]),
            review_events.ReviewLog(ADD_TIME, "demo", f"Reopened: {reason}"),
        ))

    def test_reopen_requires_a_reason_and_refuses_an_open_row(self) -> None:
        before = self.path.read_bytes()
        arguments = ("reopen", "--production", DOC, "--list", str(self.path), "--row", "C76")
        self.assertEqual(run(*arguments), (1, "", "--reason needs one line of words\n"))
        self.assertEqual(run(*arguments, "--reason", "Try again"), (1, "", "C76 is not withdrawn\n"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_reopen_keeps_the_withdrawn_rows_unit_staff_id(self) -> None:
        runner = showrunners.owner_for(DOC)
        unit = fixture_member("unit", name="withdrawal-owner", parent=runner.id)
        _ = self.path.write_text(LIST
            .replace("How to check |\n", "How to check | Production |\n")
            .replace("| --- | --- | --- | --- | --- |\n", "| --- | --- | --- | --- | --- | --- |\n")
            .replace("Launch Hana |\n", f"Launch Hana | {unit.id} |\n")
            .replace("Change a font |\n", "Change a font | |\n"), encoding="utf-8")
        before = change_review.pending(self.path)[0]
        self.assertTrue(change_review.withdraw_row(self.path, "C76", "Fix the result", ADD_TIME, PRODUCTION))
        withdrawn = next(row for row in change_review.review_snapshot(self.path).reviewed if row["#"] == "C76")
        self.assertEqual(withdrawn["Production"], unit.id)
        shown = change_review.describe(withdrawn)
        self.assertIn(f"  Production: {DOC}", shown)
        self.assertNotIn(unit.id, shown)
        self.assertNotIn("Saved blank fields", shown)

        change_review.reopen_row(self.path, "C76", "The result is ready", ADD_TIME, PRODUCTION)
        reopened = change_review.pending(self.path)[0]
        _ = reopened.pop("Review log")
        self.assertEqual(reopened, before)

    def test_reopen_uses_saved_fields_and_names_missing_fields_on_old_rows(self) -> None:
        target = ("--production", DOC, "--list", str(self.path), "--row", "C76")
        for rank, check, missing in (
            ("later", "Launch Hana", ""),
            ("", "Launch Hana", "Urgency"),
            ("later", "", "How to check"),
            ("", "", "Urgency, How to check"),
        ):
            with self.subTest(missing=missing):
                original = f"""## To review

| # | Change | Merged | How to check |
| --- | --- | --- | --- |

## Reviewed

| # | Change | Verdict | Date | Merged | Urgency | How to check |
| --- | --- | --- | --- | --- | --- | --- |
| C76 | Panels keep shields | withdrawn | 2026-11-13 | 2026-10-14 | {rank} | {check} |
"""
                _ = self.path.write_text(original, encoding="utf-8")
                code, output, error = run("reopen", *target, "--reason", "Check the result")
                if missing:
                    self.assertEqual((code, output, error), (
                        1, "", f"C76: exact restoration is unavailable. Missing fields: {missing}.\n"))
                    self.assertEqual(self.path.read_text(encoding="utf-8"), original)
                else:
                    self.assertEqual((code, error), (0, ""))
                    restored, = change_review.pending(self.path)
                    self.assertEqual((restored["Urgency"], restored["How to check"]), (rank, check))

    def test_correct_withdraw_who_changes_only_the_selected_event(self) -> None:
        target = ("--production", DOC, "--list", str(self.path), "--row", "C70")
        with mock.patch.object(change_review, "now", return_value=ADD_TIME):
            self.assertEqual(run("withdraw", *target, "--reason", "It was replaced")[0], 0)
        before, = change_review.review_snapshot(self.path).reviewed
        events = review_events.decode(before["Review log"])
        arguments = ("correct-withdraw-who", *target, "--who", "natedev")
        text = self.path.read_bytes()
        self.assertEqual(run(*arguments, "--at", events[0].time.isoformat())[0], 1)
        self.assertEqual(self.path.read_bytes(), text)
        self.assertEqual(run(*arguments, "--at", ADD_TIME.isoformat()),
                         (0, "Older withdrawal author set to natedev\n", ""))
        after, = change_review.review_snapshot(self.path).reviewed
        self.assertEqual(review_events.decode(after.pop("Review log")),
                         (events[0], replace(events[1], who="natedev")))
        _ = before.pop("Review log")
        self.assertEqual(after, before)

    def test_correct_withdraw_who_finds_a_past_event_after_reopen(self) -> None:
        row = "C76"
        reopen_time = ADD_TIME.replace(minute=ADD_TIME.minute + 1)
        second_time = ADD_TIME.replace(minute=ADD_TIME.minute + 2)
        change_review.record_review_log(self.path, row, "Keep this note", PRODUCTION, event_time=ADD_TIME)
        self.assertTrue(change_review.withdraw_row(self.path, row, "First reason", ADD_TIME, PRODUCTION))
        change_review.reopen_row(self.path, row, "Check again", reopen_time, PRODUCTION)
        self.assertTrue(change_review.withdraw_row(self.path, row, "Second reason", second_time, PRODUCTION))
        change_review.correct_withdraw_who(self.path, row, second_time.isoformat(), "fixture", PRODUCTION)
        change_review.reopen_row(self.path, row, "Check again", second_time, PRODUCTION)
        before = change_review.pending(self.path)[0]
        events = review_events.decode(before.pop("Review log"))
        self.assertEqual(events[3].who, "fixture")
        change_review.correct_withdraw_who(self.path, row, ADD_TIME.isoformat(), "demo", PRODUCTION)
        after = change_review.pending(self.path)[0]
        self.assertEqual(review_events.decode(after.pop("Review log")),
                         (events[0], replace(events[1], who="demo"), *events[2:]))
        self.assertEqual(after, before)

    def test_edit_and_verdict_replacement_failures_keep_the_list_and_rerun_once(self) -> None:
        for action in ("edit", "verdict"):
            with self.subTest(action=action):
                _ = self.path.write_text(LIST, encoding="utf-8")
                before = self.path.read_bytes()
                options = (("--change", "Updated panels", "--check", "Open the panel", "--see", "Updated shield")
                           if action == "edit" else ("--verdict", "works"))
                command = (action, "--production", DOC, "--list", str(self.path), "--row", "C76", *options)
                real_replace = os.replace

                def interrupted(source: Path, destination: Path) -> None:
                    if Path(destination) == self.path:
                        raise OSError("list replacement stopped")
                    real_replace(source, destination)

                with mock.patch.object(os, "replace", side_effect=interrupted):
                    code, _, error = run_with_image(*command)
                self.assertEqual(code, 1)
                self.assertIn("list replacement stopped", error)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(run_with_image(*command)[0], 0)
                self.assertEqual(self.path.read_text().count("| C76 |"), 1)
                self.assertEqual([row["#"] for row in change_review.pending(self.path)],
                                 ["C76", "C77"] if action == "edit" else ["C77"])

    def test_verdict_rerun_finishes_scratch_and_replays_merged_result(self) -> None:
        for verdict in ("works", "still missing the shield"):
            with self.subTest(verdict=verdict), mock.patch.dict(os.environ, {
                copy_record.ROOT_ENV: str(self.path.parent / "scratch"),
                scratch.HOLDS_ENV: str(self.path.parent / "holds.json"),
            }):
                _ = self.path.write_text(LIST, encoding="utf-8")
                task = f"row:{self.path.stem}-C76"
                folder = scratch.new(task, "verdict")
                _ = change_review.hold_for_row(self.path, "C76", [str(folder)])
                command = ("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76", "--verdict", verdict)
                with mock.patch.object(change_review, "end_row_scratch", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        _ = run(*command)
                self.assertTrue(folder.is_dir())
                self.assertIn(os.path.realpath(folder), scratch.holds())
                self.assertNotIn("C76", [row["#"] for row in change_review.pending(self.path)])
                before = self.path.read_bytes()
                code, output, error = run(*command)
                self.assertEqual(code, 0)
                self.assertIn("change-review/C76 already has this verdict (", output)
                self.assertIn("change-review/C76 landed\n" if verdict == "works" else
                              "change-review/C76 returns to its unit (merged 2026-10-14)\n", output)
                self.assertIn(f"kept for a manual removal list: {folder} (scratch, task {task} ended)", error)
                self.assertTrue(folder.is_dir())
                self.assertGreater(scratch.holds()[os.path.realpath(folder)]["ended"], 0)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(self.path.read_text().split("## Reviewed")[1].count("| C76 |"), 1)

    def test_conflicting_verdict_keeps_reviewed_row_and_finishes_scratch(self) -> None:
        with mock.patch.dict(os.environ, {copy_record.ROOT_ENV: str(self.path.parent / "scratch"),
                                          scratch.HOLDS_ENV: str(self.path.parent / "holds.json")}):
            folder = scratch.new(f"row:{self.path.stem}-C76", "conflict")
            _ = change_review.hold_for_row(self.path, "C76", [str(folder)])
            with mock.patch.object(change_review, "end_row_scratch", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    _ = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76", "--verdict", "works")
            before = self.path.read_bytes()
            code, _, error = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76", "--verdict", "still broken")
            self.assertEqual(code, 1)
            self.assertIn('C76 has the verdict "works" from ', error)
            self.assertIn("this verdict is not recorded", error)
            self.assertIn(f"kept for a manual removal list: {folder} (scratch,", error)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertTrue(folder.is_dir())
            self.assertGreater(scratch.holds()[os.path.realpath(folder)]["ended"], 0)

    def test_missing_merge_is_explicit_for_new_and_earlier_reviewed_rows(self) -> None:
        _ = self.path.write_text(LIST.replace("Panels keep shields | 2026-10-14", "Panels keep shields |"))
        recorded = change_review.record_verdict(self.path, "C76", "not yet", date(2026, 10, 15), PRODUCTION)
        self.assertEqual(recorded, change_review.VerdictRecorded(change_review.MergeNotRecorded()))
        repeated = change_review.record_verdict(self.path, "C76", "not yet", date(2026, 10, 16), PRODUCTION)
        self.assertIsInstance(repeated, change_review.VerdictAlreadyRecorded)
        if isinstance(repeated, change_review.VerdictAlreadyRecorded):
            self.assertIsInstance(repeated.merged, change_review.MergeNotRecorded)
        code, output, error = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76", "--verdict", "not yet")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("change-review/C76 returns to its unit (merged not recorded)", output)
        _ = self.path.write_text(LIST)
        earlier = change_review.record_verdict(self.path, "C70", "works", date(2026, 10, 16), PRODUCTION)
        self.assertIsInstance(earlier, change_review.VerdictAlreadyRecorded)
        if isinstance(earlier, change_review.VerdictAlreadyRecorded):
            self.assertIsInstance(earlier.merged, change_review.MergeNotRecorded)
        self.assertEqual(self.path.read_text(), LIST)

    def test_works_or_fine_lands_and_any_other_verdict_returns_to_the_unit(self) -> None:
        self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76", "--verdict", "fine"),
                         (0, "change-review/C76 landed\n", ""))
        self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C77", "--verdict", "still the old font | x"),
                         (0, "change-review/C77 returns to its unit (merged 2026-10-14)\n", ""))
        self.assertIn("| C77 | Fonts redraw | still the old font \\| x |", self.path.read_text(encoding="utf-8"))
        self.assertTrue(change_review.lands("Works: it does"))
        self.assertFalse(change_review.lands("not fine"))
        for verdict in ("okay c17 works", "ok fine", "Works: it does", "OK C17 FINE: still checked"):
            self.assertTrue(change_review.lands(verdict), verdict)
        for verdict in ("still pushes", "it works but still pushes", "no, broken", "doesn't work", "yes works",
                        "worksheets", "finely", "c17 okay works"):
            self.assertFalse(change_review.lands(verdict), verdict)

    def test_verdict_start_sets_the_printed_outcome_and_keeps_the_users_words(self) -> None:
        for verdict, outcome in (("okay c17 works", "change-review/C76 landed"),
                                 ("works: checked, no empty cwd", "change-review/C76 landed"),
                                 ("not works", "change-review/C76 returns to its unit (merged 2026-10-14)"),
                                 ("not works: The shield is missing.",
                                  "change-review/C76 returns to its unit (merged 2026-10-14)")):
            with self.subTest(verdict=verdict):
                _ = self.path.write_text(LIST, encoding="utf-8")
                self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76",
                                     "--verdict", verdict), (0, outcome + "\n", ""))
                text = self.path.read_text(encoding="utf-8")
                self.assertNotIn("| C76 |", text.split("## Reviewed")[0])
                self.assertIn(f"| C76 | Panels keep shields | {verdict} | {change_review.today().isoformat()} "
                              + "| 2026-10-14 |\n| C70 |", text)
                self.assertEqual(the_list.records(KEEPER_ID, include_closed=True), [])

    def test_a_verdict_keeps_the_rows_scratch_folders_either_way(self) -> None:
        demo = scratch.new("row:natedev-C1", "demo")
        copy = scratch.new("row:natedev-C2", "copy")
        kept = scratch.new("row:natedev-C3")
        _ = change_review.append_rows(self.fresh, pictured_changes([Visible(name, "B", "C") for name in "XYZ"]), date(2026, 10, 15), "",
                                      PRODUCTION, record=staff.snapshot())
        self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.fresh), "--row", "C1", "--verdict", "works"),
                         (0, "demo/C1 landed\n",
                          f"kept for a manual removal list: {demo} (scratch, task row:natedev-C1 ended)\n"))
        self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.fresh), "--row", "C2", "--verdict", "no"),
                         (0, "demo/C2 returns to its unit (merged 2026-10-15)\n",
                          f"kept for a manual removal list: {copy} (scratch, task row:natedev-C2 ended)\n"))
        self.assertTrue(demo.is_dir() and copy.is_dir())
        self.assertTrue(kept.is_dir())

    def try_folder(self, team: str = "tryunit", row: str = "C76") -> tuple[Path, Path]:
        """Give row C76 the Producer unit tryunit and row C77 an empty Producer cell.

        Record the try folder of `team` for `row`, and return the folder and its repository.
        """
        unit = fixture_member("unit", name="tryunit", parent=fixture_member("showrunner", name="fixture").id)
        _ = self.path.write_text(LIST.replace("| How to check |\n| --- | --- | --- | --- | --- |",
                                              "| How to check | Producer |\n| --- | --- | --- | --- | --- | --- |")
                                 .replace("| Launch Hana |", f"| Launch Hana | {unit.id} |")
                                 .replace("| Change a font |", "| Change a font | |"), encoding="utf-8")
        root = self.path.parent
        origin, repo, tree = root / "origin.git", root / "repo", root / f"worktrees/repo/{team}/try-{row}"
        for arguments in (("init", "--bare", str(origin)), ("init", "-b", "main", str(repo)),
                          ("-C", str(repo), "commit", "--allow-empty", "-m", "base"),
                          ("-C", str(repo), "remote", "add", "origin", str(origin)),
                          ("-C", str(repo), "push", "-q", "origin", "main"),
                          ("-C", str(repo), "worktree", "add", "-q", "-b", f"{team}-try-{row}", str(tree))):
            _ = subprocess.run(["git", *arguments], check=True, capture_output=True)
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True).stdout.strip()
        worktrees.write_record(worktree_records.WorktreeRecord(
            1, str(tree), f"{team}-try-{row}", str(repo), base, "main", team, "2026-11-23T00:00:00+00:00",
            worktree_records.RecordedWorktreeOutput(team, f"try-{row}", root / f"build/repo/{team}/try-{row}")))
        self.addCleanup(worktree_records.record_file(tree).unlink, missing_ok=True)
        return tree, repo

    def test_a_verdict_removes_the_producers_clean_try_folder(self) -> None:
        tree, repo = self.try_folder()
        with mock.patch.object(worktrees, "remove_git_checkout") as remove:
            self.assertEqual(run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76",
                                 "--verdict", "works"), (0, "fixture/C76 landed\n", ""))
        remove.assert_called_once_with(tree, repo)

    def test_a_verdict_keeps_a_dirty_try_folder_and_names_the_command(self) -> None:
        tree = self.try_folder()[0]
        _ = (tree / "notes.txt").write_text("work")
        with mock.patch.object(worktrees, "remove_git_checkout") as remove:
            code, output, _ = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76",
                                  "--verdict", "no")
        remove.assert_not_called()
        self.assertEqual(code, 0)
        command = shlex.join([str(Path.home() / ".claude/scripts/lib/py"),
                              str(Path.home() / ".claude/scripts/worktree/worktrees.py"), "remove", str(tree)])
        self.assertIn(f"{tree} kept: dirty worktree: ?? notes.txt. Save the work, then run: {command}\n", output)
        self.assertTrue((tree / "notes.txt").is_file())

    def test_an_empty_producer_removes_the_list_showrunners_try_folder_without_a_staff_read(self) -> None:
        # The list change-review.md names the showrunner change-review.
        tree, repo = self.try_folder("change-review", "C77")
        with (mock.patch.object(worktrees, "remove_git_checkout") as remove,
              mock.patch.object(change_routing, "producer_row") as producer_row):
            code, _, _ = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C77",
                             "--verdict", "works")
        self.assertEqual(code, 0)
        remove.assert_called_once_with(tree, repo)
        producer_row.assert_not_called()

    def test_a_try_folder_error_prints_its_first_line_and_the_verdict_stays(self) -> None:
        _ = self.try_folder()
        with mock.patch.object(worktrees, "git", side_effect=RuntimeError("fixture git failed\nsecond line")):
            code, output, error = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C76",
                                      "--verdict", "works")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("\ntry folder not checked: fixture git failed\n", output)
        self.assertNotIn("second line", output)
        self.assertIn("| C76 | Panels keep shields | works |", self.path.read_text(encoding="utf-8"))

    def test_a_try_folder_error_keeps_the_verdict_intent_for_a_retry(self) -> None:
        _ = self.try_folder()
        cleanup = replace(change_review.PendingVerdictCleanup.for_row(self.path.parent, self.path, "C76"), verdict="works")
        cleanup.save()
        with mock.patch.object(worktrees, "git", side_effect=RuntimeError("fixture git failed")):
            self.assertEqual(cleanup.finish(lambda _: None), ["try folder not checked: fixture git failed"])
        self.assertTrue(cleanup.intent.is_file())
        with mock.patch.object(worktrees, "remove_git_checkout"):
            self.assertEqual(cleanup.finish(lambda _: None), [])
        self.assertFalse(cleanup.intent.exists())

    def test_withdraw_removes_the_rows_try_folder(self) -> None:
        tree, repo = self.try_folder()
        with mock.patch.object(worktrees, "remove_git_checkout") as remove:
            code, output, _ = run("withdraw", "--production", DOC, "--list", str(self.path), "--row", "C76",
                                  "--reason", "reverted")
        self.assertEqual((code, output), (0, "Panels keep shields withdrawn\n"))
        remove.assert_called_once_with(tree, repo)

    def test_a_verdict_for_a_row_not_to_review_is_refused(self) -> None:
        for row in ("C99", "76"):
            code, output, error = run("verdict", "--production", DOC, "--list", str(self.path), "--row", row, "--verdict", "works")
            self.assertEqual((code, output), (1, ""), row)
            self.assertEqual(len(error.splitlines()), 1, row)
        self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)

    def test_row_cleanup_delegates_to_scratch(self) -> None:
        folder = self.path.parent / "retained-copy"
        result = [scratch.KeptFolder(folder, "it has uncommitted changes")]
        with mock.patch.object(scratch, "end", return_value=result) as end:
            lines = change_review.end_row_scratch(self.path, "C76")
        end.assert_called_once()
        self.assertEqual(lines, [])

    def attached_lists(self) -> Path:
        earlier = self.path.with_name("change-review - child.md")
        _ = self.path.write_text(LIST.replace("C76", "C9"), encoding="utf-8")
        _ = earlier.write_text(LIST.replace("C76", "C9").replace("Panels keep shields", "Earlier change"),
                               encoding="utf-8")
        _ = self.enterContext(mock.patch.object(change_review, "lists_directory", return_value=self.path.parent))
        _ = self.enterContext(mock.patch.object(change_review, "production_list", return_value=self.path))
        return earlier

    def test_list_named_verdict_changes_only_that_list_and_ends_its_scratch(self) -> None:
        earlier = self.attached_lists()
        before = self.path.read_bytes()
        scratch_folder = scratch.new("row:child-C9", "earlier")
        current_scratch = scratch.new("row:current-C9", "current")
        self.assertEqual(run("verdict", "--production", DOC, "--row", "child/C9", "--verdict", "works"),
                         (0, "child/C9 landed\n",
                          f"kept for a manual removal list: {scratch_folder} (scratch, task row:child-C9 ended)\n"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("C9", {row["#"] for row in change_review.pending(earlier)})
        self.assertIn("| C9 | Earlier change | works |", earlier.read_text())
        self.assertNotIn("child/C9", earlier.read_text())
        self.assertTrue(scratch_folder.is_dir())
        self.assertTrue(current_scratch.exists())

    def test_list_named_important_mark_changes_only_that_lists_local_row(self) -> None:
        earlier = self.attached_lists()
        before = self.path.read_bytes()
        code, output, error = run("mark-important", "--production", DOC, "--row", "child/C9")
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(output.startswith("| C9 | Earlier change |"))
        self.assertEqual(self.path.read_bytes(), before)
        entry = next(entry for entry in change_review.row_entries(change_review.pending(earlier)) if entry.key == "C9")
        self.assertEqual(entry.urgency.level, urgency.USER)
        self.assertNotIn("child/C9", earlier.read_text())

    def test_list_named_edit_accepts_a_matching_list_and_keeps_local_row_text(self) -> None:
        earlier = self.attached_lists()
        before = self.path.read_bytes()
        code, output, error = run_with_image("edit", "--production", DOC, "--list", str(earlier), "--row", "child/C9",
                                  "--change", "Revised change", "--check", "Run it", "--see", "Revised result")
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(output.startswith("| C9 | Revised change |"))
        self.assertEqual(self.path.read_bytes(), before)
        row = next(row for row in change_review.pending(earlier) if row["#"] == "C9")
        self.assertEqual((row["Change"], row[change_review.CHECK]), ("Revised change", "Run it. You see: Revised result"))
        self.assertNotIn("child/C9", earlier.read_text())

    def test_list_named_row_refuses_a_different_explicit_list_without_writes(self) -> None:
        earlier = self.attached_lists()
        before = {path: path.read_bytes() for path in (self.path, earlier)}
        for action, arguments in (("verdict", ("--verdict", "works")), ("mark-important", ()),
                                  ("edit", ("--change", "Changed", "--check", "Run it", "--see", "A result"))):
            with self.subTest(action=action):
                code, output, error = run(action, "--production", DOC, "--list", str(self.path),
                                          "--row", "child/C9", *arguments)
                self.assertEqual((code, output), (1, ""))
                self.assertEqual(len(error.splitlines()), 1)
                self.assertIn("differs from --list", error)
                self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_a_write_waits_for_the_lock_and_concurrent_writes_keep_every_row(self) -> None:
        held = os.open(self.path.parent, os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_EX)
        writers = [threading.Thread(target=change_review.append_rows,
                                    args=(self.path, pictured_changes([Visible(f"Row {index}", "Look", "It")]), date(2026, 10, 15), "", PRODUCTION),
                                    kwargs={"record": staff.snapshot()})
                   for index in range(8)]
        blocked = threading.Event()
        real_flock = fcntl.flock

        def observe_lock(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX:
                try:
                    real_flock(descriptor, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    blocked.set()
                else:
                    return
            real_flock(descriptor, operation)

        with mock.patch.object(fcntl, "flock", side_effect=observe_lock):
            try:
                for writer in writers:
                    writer.start()
                self.assertTrue(blocked.wait(TEST_HANG_GUARD_SECS), "writer did not reach the held lock")
                self.assertTrue(writers[0].is_alive())
                self.assertEqual(self.path.read_text(encoding="utf-8"), LIST)
            finally:
                os.close(held)
                for writer in writers:
                    writer.join(TEST_HANG_GUARD_SECS)
        rows = [row for row in self.path.read_text(encoding="utf-8").splitlines() if "| Row " in row]
        self.assertEqual(sorted(row.split(" ")[1] for row in rows), [f"C{number}" for number in range(81, 89)])

    def test_list_path_prints_the_list_a_production_doc_names(self) -> None:
        self.fresh = self.fresh.with_name("change-review - fixture-list.md")
        _ = self.enterContext(mock.patch.object(change_review, "lists_directory", return_value=self.fresh.parent))
        doc = self.path.with_name("production.md")
        _ = doc.write_text(f"# p\n\n- **Change review:** `{self.fresh}`\n", encoding="utf-8")
        _ = fixture_member("showrunner", name="fixture-list", doc=staff.LiveDoc(remote.local_machine(), doc))
        self.assertEqual(run("list-path", "--production", "fixture-list"), (0, f"{self.fresh}\n", ""))
        _ = doc.write_text("# p\n", encoding="utf-8")
        self.assertEqual(run("list-path", "--production", "fixture-list")[:2], (1, ""))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assertIn("pass --production", run("list-path")[2])


class CommitTest(unittest.TestCase):
    """Each write commits the list alone when it sits in a git work tree, in a scratch repository."""

    repo: Path = Path()
    path: Path = Path()

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *arguments], capture_output=True, text=True,
                              check=True).stdout.strip()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(Path(directory.name) / "list-state")}))
        self.repo = Path(directory.name) / "vault"
        self.repo.mkdir()
        _ = self.git("init", "-q", "-b", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            _ = self.git("config", key, value)
        _ = (self.repo / "note.md").write_text("note\n", encoding="utf-8")
        _ = self.git("add", "note.md")
        _ = self.git("commit", "-q", "-m", "note")
        self.path = self.repo / "change-review" / "change-review - hana.md"

    def last(self) -> tuple[str, list[str]]:
        """The newest commit's subject and the files it changes."""
        return self.git("log", "-1", "--format=%s"), self.git("show", "--name-only", "--format=", "HEAD").splitlines()

    def test_producer_move_previews_saves_and_retries_across_lists(self) -> None:
        old = fixture_runtime_id("removed review unit")
        owner = fixture_member("showrunner", name="review-target")
        other = fixture_member("unit", name="review-peer", parent=owner.id)
        second = self.path.with_name("change-review - peer.md")
        title = "A long title " + "a" * 80
        source = ("---\r\ndate_modified: unchanged\r\n---\r\n"
                  "## To review\r\n"
                  "| # | Change | Producer | How to check |\r\n"
                  "| --- | --- | --- | --- |\r\n"
                  f"| C1 | {title} |  {old}\t | Keep {old} \\| here |\r\n"
                  f"| C2 | Keep {old} | {other.id} | Check it |\r\n"
                  "## Reviewed\r\n"
                  "| # | Producer | Change | Verdict |\r\n"
                  "| --- | --- | --- | --- |\r\n"
                  f"| C3 | {old} | Reviewed<br>title | works |")
        peer_source = ("## To review\n"
                       "| # | Change | Producer |\n"
                       "| --- | --- | --- |\n"
                       f"| C1 | Peer list | {old} |\n"
                       "## Questions: later\n"
                       f"| C2 | Keep this row | {old} |\n")
        self.path.parent.mkdir()
        _ = self.path.write_bytes(source.encode())
        _ = second.write_bytes(peer_source.encode())
        paths = (self.path, second)
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        head = self.git("rev-parse", "HEAD")
        expected = (f"{self.path.name}  C1  {title[:80]}  {old} -> {owner.id}\n"
                    f"{self.path.name}  C3  Reviewed title  {old} -> {owner.id}\n"
                    f"{second.name}  C1  Peer list  {old} -> {owner.id}\n")
        with mock.patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.path.parent)}):
            self.assertEqual(run("producer-move", "--from", old, "--to", owner.name), (0, expected, ""))
            self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)
            self.assertEqual(self.git("rev-parse", "HEAD"), head)
            self.assertEqual(run("producer-move", "--from", old, "--to", owner.id, "--write"), (0, expected, ""))
            changed = source.replace(f"|  {old}\t |", f"|  {owner.id}\t |").replace(
                f"| C3 | {old} |", f"| C3 | {owner.id} |")
            self.assertEqual(self.path.read_bytes(), changed.encode())
            self.assertEqual(second.read_bytes(), peer_source.replace(
                f"| C1 | Peer list | {old} |", f"| C1 | Peer list | {owner.id} |").encode())
            self.assertEqual(self.last(), (f"change-review: move Producer {old} to {owner.id}",
                                           [str(path.relative_to(self.repo)) for path in paths]))
            saved = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
            head = self.git("rev-parse", "HEAD")
            self.assertEqual(run("producer-move", "--from", old, "--to", owner.name, "--write"), (0, "", ""))
            self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], saved)
            self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_producer_move_refuses_live_sources_and_inactive_targets(self) -> None:
        old = fixture_runtime_id("removed review unit")
        owner = fixture_member("showrunner", name="review-target")
        wrapped = fixture_member("showrunner", name="review-wrapped",
                                 doc=staff.WrappedDoc(remote.local_machine(), self.repo / "wrapped.md"))
        unit = fixture_member("unit", name="review-peer", parent=owner.id)
        self.path.parent.mkdir()
        source = ("## To review\n| # | Change | Producer |\n| --- | --- | --- |\n"
                  f"| C1 | Removed owner | {old} |\n| C2 | Live owner | {unit.id} |\n")
        _ = self.path.write_text(source)
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        with mock.patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.path.parent)}):
            for source, target, reason in ((unit.id, owner.name, "--from needs a removed staff id"),
                                           (old, unit.id, "--to needs a live showrunner"),
                                           (old, wrapped.name, "--to needs a live showrunner"),
                                           (old, "absent", "--to needs a live showrunner"),
                                           ("", owner.name, "--from needs one line of words")):
                with self.subTest(source=source, target=target):
                    status, output, error = run("producer-move", "--from", source, "--to", target, "--write")
                    self.assertEqual((status, output), (1, ""))
                    self.assertIn(reason, error)
                    self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)

    def test_add_commits_a_new_list_and_then_the_existing_one(self) -> None:
        tools = self.repo.parent / "lease-git"
        tools.mkdir()
        log = self.repo.parent / "index-leases"
        binary = shutil.which("git")
        assert binary is not None
        lease_check = tools / "git-index-lease"
        write_python_tool(lease_check, """import fcntl, os, sys
from pathlib import Path
from scripts.lib import build_folders
index = os.environ.get("GIT_INDEX_FILE", "")
if index and Path(index).parent.name.startswith("change-review-index"):
    folder = Path(index).parent
    lock = folder.with_name(folder.name + ".lock").stat()
    inherited = []
    for entry in Path("/dev/fd").iterdir():
        try:
            if os.path.samestat(os.fstat(int(entry.name)), lock):
                inherited.append(int(entry.name))
        except OSError:
            pass
    assert inherited, "The Git child has no folder lease"
    fcntl.flock(inherited[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(""" + repr(str(log)) + """, "a") as output:
        output.write(build_folders.build_folder_state(folder) + "\\n")
os.execv(""" + repr(binary) + """, [""" + repr(binary) + """, *sys.argv[1:]])
""")
        # Only a call with a review index can need the lease check, so the other git calls start no Python process.
        stand_in = tools / "git"
        _ = stand_in.write_text('#!/bin/bash\n[[ "${GIT_INDEX_FILE-}" == *change-review-index* ]] && '
                                + f'exec {shlex.quote(str(lease_check))} "$@"\nexec {shlex.quote(binary)} "$@"\n')
        stand_in.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            "TMPDIR": str(self.repo.parent), "PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""),
        }))
        source, *commits = origin_commits(self.repo.parent)
        merged = commits[-1][:8]
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C"), (0, "C1\n", ""))
        self.assertEqual(self.last(), ("change-review: hana add C1", ["change-review/change-review - hana.md"]))
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "C", "--check", "D", "--see", "E", "--repo", str(source), "--merged", merged),
                         (0, "C2\n", ""))
        self.assertEqual(self.last(), (f"change-review: hana row C2 from {merged}", ["change-review/change-review - hana.md"]))
        _ = change_review.append_rows(self.path, pictured_changes([Visible("E", "F", "S"), Visible("G", "H", "S")]), date(2026, 10, 15), "61b65bbf", PRODUCTION, record=staff.snapshot())
        self.assertEqual(self.last(), ("change-review: hana rows C3–C4 from 61b65bbf", ["change-review/change-review - hana.md"]))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(set(log.read_text().splitlines()), {"held"})

    def test_normal_verdict_uses_one_git_commit_attempt(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([GRID]), date(2026, 10, 15),
                                      "216c4e1d", PRODUCTION, record=staff.snapshot())
        calls: list[str] = []
        invoke = cast(Callable[..., object], subprocess.run)

        def measure(command: list[str], **options: object) -> object:
            if command[0] == "git":
                calls.append(command[-1] if len(command) < 5 else command[4])
            return invoke(command, **options)

        with mock.patch.object(subprocess, "run", new=measure):
            result = change_review.save_verdict(self.path, "C1", "works", PRODUCTION)
        self.assertIsInstance(result, change_review.VerdictSaved)
        self.assertEqual(self.last()[0], "change-review: hana verdict C1")
        self.assertLessEqual(len(calls), 12, calls)

    def test_a_verdict_commits_the_list(self) -> None:
        for row, held in (("C1", False), ("C2", True)):
            with self.subTest(held=held):
                _ = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C")
                command = ("verdict", "--production", DOC, "--list", str(self.path), "--row", row, "--verdict", "works")
                lock = self.repo / ".git/index.lock"
                if held:
                    _ = lock.write_text("", encoding="utf-8")
                code, output, error = run(*command)
                self.assertEqual((code, output), (0, f"demo/{row} landed\n"))
                if held:
                    self.assertIn(f"change review: {self.path} written but not committed: ", error)
                    self.assertEqual(len(error.splitlines()), 1)
                    lock.unlink()
                    root = change_routing.review_root()
                    intent = change_review.PendingVerdictCleanup.for_row(root, self.path, row).intent
                    self.assertEqual(change_review.PendingVerdictCleanup.load(intent).work, change_review.VerdictWork.COMMIT)
                    code, output, error = run(*command)
                    self.assertEqual(code, 0)
                    self.assertIn("already has this verdict", output)
                self.assertEqual(error, "")
                self.assertEqual(self.last(), (f"change-review: hana verdict {row}", ["change-review/change-review - hana.md"]))
                self.assertIn(f"| {row} | A | works |", self.git("show", "HEAD:change-review/change-review - hana.md"))

    def test_unchanged_edit_keeps_list_bytes_timestamp_and_git_history(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([GRID]), date(2026, 10, 15), "216c4e1d", PRODUCTION, record=staff.snapshot())
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns, self.git("rev-parse", "HEAD")
        _ = change_review._edit(self.path, PRODUCTION, date(2026, 10, 20),  # pyright: ignore[reportPrivateUsage]
                               lambda lines: len(lines), lambda count: f"unchanged {count}")
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns, self.git("rev-parse", "HEAD")), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_verdict_rerun_commits_the_list_saved_before_the_first_commit_stopped(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([GRID]), date(2026, 10, 15), "216c4e1d", PRODUCTION, record=staff.snapshot())
        previous = self.git("rev-parse", "HEAD")
        with (mock.patch.object(change_review, "_commit", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            _ = run("verdict", "--production", DOC, "--list", str(self.path), "--row", "C1", "--verdict", "works")
        saved = self.path.read_bytes(), self.path.stat().st_mtime_ns
        self.assertNotEqual(self.git("status", "--porcelain", "--", str(self.path)), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), previous)
        code, printed, error = run("verdict", "--production", DOC, "--list", str(self.path),
                                   "--row", "C1", "--verdict", "works")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("already has this verdict", printed)
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), saved)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), previous)
        self.assertEqual(self.git("rev-list", "--count", f"{previous}..HEAD"), "1")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("| C1 | " + GRID.change + " | works |", self.git("show", "HEAD:change-review/change-review - hana.md"))

    def test_move_item_rerun_commits_the_review_file_after_a_failed_commit(self) -> None:
        producer = fixture_member("producer", name="review-keeper", runtime_id=KEEPER_ID)
        work = the_list.add(KEEPER_ID, "Panel work", owner=staff.StaffId(DEMO_ID), source="test", changes={})
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                         "--change", "Show the panel", "--check", "Read", "--see", "Ready"), (0, "C1\n", ""))
        row, = change_review.pending(self.path)
        separate = row[change_review.ITEM]
        commit_before = self.git("rev-parse", "HEAD")
        command = ("move-item", "--list", str(self.path), "--row", "C1", "--from", separate, "--item", work.id)

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": producer.current_session}):
            lock = self.repo / ".git/index.lock"
            _ = lock.write_text("")
            try:
                code, output, warning = run(*command)
            finally:
                lock.unlink()
            self.assertEqual((code, output), (0, f"Moved change from List {separate[1:]} to List {work.number}\n"))
            self.assertIn("written but not committed", warning)
            self.assertEqual(self.git("rev-parse", "HEAD"), commit_before)
            self.assertEqual(change_review.pending(self.path)[0][change_review.ITEM], work.id)
            self.assertEqual(list_records.load(KEEPER_ID, work.id).reviews, ("hana/C1",))
            self.assertNotIn(separate, the_list.change_item_records())
            state = self.path.read_bytes()
            self.assertEqual(run(*command), (0, f"Moved change from List {separate[1:]} to List {work.number}\n", ""))

        self.assertEqual(self.git("rev-list", "--count", f"{commit_before}..HEAD"), "1")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.path.read_bytes(), state)

        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "Keep this row",
                                        "--check", "Read", "--see", "Ready"), (0, "C2\n", ""))
        commit_after = self.git("rev-parse", "HEAD")
        before_edit = self.path.read_text()
        other_edit = before_edit.replace("| C2 | Keep this row |", "| C2 | Keep the new words |")
        self.assertNotEqual(other_edit, before_edit)
        _ = self.path.write_text(other_edit)
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": producer.current_session}):
            self.assertEqual(run(*command), (0, f"Moved change from List {separate[1:]} to List {work.number}\n", ""))
        with self.subTest(retry="unrelated edit after the move commit"):
            self.assertEqual(self.git("rev-parse", "HEAD"), commit_after)
        self.assertEqual(self.path.read_text(), other_edit)

        with self.subTest(retry="unrelated edit before the move commit"):
            self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                            "--change", "Add another panel", "--check", "Read", "--see", "Ready"),
                             (0, "C3\n", ""))
            row = next(row for row in change_review.pending(self.path) if row["#"] == "C3")
            command = ("move-item", "--list", str(self.path), "--row", "C3", "--from", row[change_review.ITEM],
                       "--item", work.id)
            before_move = self.git("rev-parse", "HEAD")
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "",
                                             "CLAUDE_CODE_SESSION_ID": producer.current_session}):
                lock = self.repo / ".git/index.lock"
                _ = lock.write_text("")
                try:
                    code, _, warning = run(*command)
                finally:
                    lock.unlink()
                self.assertEqual(code, 0, warning)
                self.assertIn("written but not committed", warning)
                move_only = self.path.read_text()
                both_edits = move_only.replace("| C2 | Keep the new words |", "| C2 | Another edit |")
                self.assertNotEqual(both_edits, move_only)
                _ = self.path.write_text(both_edits)
                self.assertEqual(run(*command), (0, f"Moved change from List {row[change_review.ITEM][1:]} to List {work.number}\n", ""))
            self.assertEqual(self.git("rev-list", "--count", f"{before_move}..HEAD"), "1")
            path = self.path.relative_to(self.repo)
            self.assertEqual(self.git("show", f"HEAD:{path}"), move_only.strip())
            self.assertEqual(self.path.read_text(), both_edits)

        with self.subTest(retry="CRLF table with an unrelated edit"):
            self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                                            "--change", "Show the toolbar", "--check", "Read", "--see", "Ready"),
                             (0, "C4\n", ""))
            row = next(row for row in change_review.pending(self.path) if row["#"] == "C4")
            separate = row[change_review.ITEM]
            original = self.path.read_bytes().replace(b"\n", b"\r\n")
            _ = self.path.write_bytes(original)
            path = self.path.relative_to(self.repo)
            _ = self.git("add", "--", str(path))
            _ = self.git("commit", "-m", "Use CRLF in the Review table")
            before_move = self.git("rev-parse", "HEAD")
            command = ("move-item", "--list", str(self.path), "--row", "C4", "--from", separate, "--item", work.id)
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "",
                                             "CLAUDE_CODE_SESSION_ID": producer.current_session}):
                lock = self.repo / ".git/index.lock"
                _ = lock.write_text("")
                try:
                    code, _, warning = run(*command)
                finally:
                    lock.unlink()
                self.assertEqual(code, 0, warning)
                self.assertIn("written but not committed", warning)
                move_only = self.path.read_bytes()
                edited = move_only.replace(b"| C2 | Another edit |", b"| C2 | Later toolbar edit |")
                self.assertNotEqual(edited, move_only)
                _ = self.path.write_bytes(edited)
                self.assertEqual(run(*command), (0, f"Moved change from List {separate[1:]} to List {work.number}\n", ""))
            self.assertEqual(self.git("rev-list", "--count", f"{before_move}..HEAD"), "1")
            committed = subprocess.run(["git", "-C", str(self.repo), "show", f"HEAD:{path}"],
                                       check=True, capture_output=True).stdout
            self.assertEqual(committed, move_only)
            self.assertEqual(self.path.read_bytes(), edited)

    def test_an_edit_commits_the_list(self) -> None:
        _ = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C")
        _ = run_with_image("edit", "--production", DOC, "--list", str(self.path), "--row", "C1", "--change", "D", "--check", "E",
                "--see", "F")
        self.assertEqual(self.last(), ("change-review: hana edit C1", ["change-review/change-review - hana.md"]))
        self.assertIn("| C1 | D |", self.git("show", "HEAD:change-review/change-review - hana.md"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_an_edit_does_not_filter_other_modified_files(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([GRID]), date(2026, 11, 15), "", PRODUCTION,
                                      record=staff.snapshot())
        calls = self.repo.parent / "filter-calls"
        script = self.repo.parent / "count-filter.py"
        _ = script.write_text(
            "import pathlib, sys\n"
            + f"with pathlib.Path({str(calls)!r}).open('a') as output:\n    output.write('filter\\n')\n"
            + "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
            encoding="utf-8",
        )
        _ = self.git("config", "filter.x.clean", shlex.join([sys.executable, str(script)]))
        _ = (self.repo / ".gitattributes").write_text(
            "*.md filter=x\nchange-review/** -filter\n", encoding="utf-8",
        )
        issues = self.repo / "issues"
        issues.mkdir()
        for index in range(20):
            _ = (issues / f"issue-{index}.md").write_text("before\n", encoding="utf-8")
        _ = self.git("add", ".gitattributes", "issues")
        _ = self.git("commit", "-m", "Filtered issues")
        for path in sorted(issues.iterdir()):
            relative = path.relative_to(self.repo).as_posix()
            blob = self.git("rev-parse", f"HEAD:{relative}")
            _ = self.git("update-index", "--cacheinfo", f"100644,{blob},{relative}")
            _ = path.write_text("before\nuser edit\n", encoding="utf-8")
        _ = calls.write_text("", encoding="utf-8")

        result = run_with_image("edit", "--production", DOC, "--list", str(self.path), "--row", "C1",
                     "--change", "Changed", "--check", "Read", "--see", "Proof")

        self.assertEqual((result[0], result[2]), (0, ""))
        self.assertEqual(calls.read_text(), "")
        self.assertEqual(self.last(), ("change-review: hana edit C1", [self.path.relative_to(self.repo).as_posix()]))
        self.assertIn("| C1 | Changed |", self.git("show", f"HEAD:{self.path.relative_to(self.repo).as_posix()}"))
        for path in issues.iterdir():
            self.assertEqual(path.read_text(), "before\nuser edit\n")
            self.assertEqual(self.git("show", f"HEAD:{path.relative_to(self.repo).as_posix()}"), "before")

    def test_a_list_commit_applies_the_filter_for_its_repository_path(self) -> None:
        script = self.repo.parent / "clean-list.py"
        _ = script.write_text(
            "import sys\n"
            + "sys.stdout.write(sys.stdin.read().replace('Unclean fixture', 'Clean fixture'))\n",
            encoding="utf-8",
        )
        _ = self.git("config", "filter.list-clean.clean", shlex.join([sys.executable, str(script)]))
        _ = (self.repo / ".gitattributes").write_text(
            "/change-review/*.md filter=list-clean\n", encoding="utf-8",
        )
        _ = self.git("add", ".gitattributes")
        _ = self.git("commit", "-m", "Configure the list filter")
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                             "--change", "Unclean fixture", "--check", "Read", "--see", "Proof"),
                         (0, "C1\n", ""))
        saved = self.path.read_text(encoding="utf-8")
        self.assertIn("| C1 | Unclean fixture |", saved)
        committed = self.git("show", f"HEAD:{self.path.relative_to(self.repo).as_posix()}")
        self.assertEqual(committed, saved.replace("Unclean fixture", "Clean fixture").strip())

    def test_an_edit_retries_on_the_new_head_after_a_ref_race(self) -> None:
        _ = change_review.append_rows(self.path, pictured_changes([GRID]), date(2026, 11, 15), "", PRODUCTION,
                                      record=staff.snapshot())
        previous = self.git("rev-parse", "HEAD")
        tree = self.git("rev-parse", "HEAD^{tree}")
        real_run = subprocess.run
        competing: list[str] = []

        def move_head(command: list[str], *, capture_output: bool = False, text: bool = False,
                      check: bool = False, env: dict[str, str] | None = None,
                      pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
            if "update-ref" in command and not competing:
                commit = real_run(["git", "-C", str(self.repo), "commit-tree", tree, "-p", previous,
                                   "-m", "Timer commit"], capture_output=True, text=True, check=True).stdout.strip()
                _ = real_run(["git", "-C", str(self.repo), "update-ref", "HEAD", commit, previous],
                             capture_output=True, text=True, check=True)
                competing.append(commit)
            return real_run(command, capture_output=capture_output, text=text, check=check, env=env, pass_fds=pass_fds)

        with mock.patch.object(subprocess, "run", side_effect=move_head):
            result = run_with_image("edit", "--production", DOC, "--list", str(self.path), "--row", "C1",
                         "--change", "After the timer", "--check", "Read", "--see", "Proof")

        self.assertEqual((result[0], result[2]), (0, ""))
        self.assertEqual(len(competing), 1)
        self.assertEqual(self.git("rev-parse", "HEAD^"), competing[0])
        self.assertEqual(self.git("rev-list", "--count", f"{previous}..HEAD"), "2")
        self.assertEqual(self.git("log", "-2", "--format=%s").splitlines(),
                         ["change-review: hana edit C1", "Timer commit"])
        self.assertIn("| C1 | After the timer |", self.git("show", f"HEAD:{self.path.relative_to(self.repo).as_posix()}"))

    def test_a_new_list_creates_the_first_commit_on_an_unborn_branch(self) -> None:
        _ = self.git("checkout", "--orphan", "first-list")
        _ = self.git("rm", "--cached", "note.md")

        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path),
                             "--change", "First", "--check", "Read", "--see", "Proof"), (0, "C1\n", ""))

        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
        self.assertEqual(self.git("rev-list", "--parents", "-1", "HEAD").split(), [self.git("rev-parse", "HEAD")])
        self.assertEqual(self.last(), ("change-review: hana add C1", [self.path.relative_to(self.repo).as_posix()]))
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", "HEAD"), self.path.relative_to(self.repo).as_posix())

    def batch_lists(self) -> tuple[Path, Path]:
        paths = self.path, self.path.with_name("change-review - natedev.md")
        for path in paths:
            _ = change_review.append_rows(path, pictured_changes([Visible(f"Original {index}", "Read", "Proof")
                for index in range(1, 16)]), date(2026, 11, 15), "", PRODUCTION, record=staff.snapshot())
        return paths

    def run_batch(self, items: list[object]) -> tuple[int, str, str]:
        path = self.repo.parent / "batch.json"
        _ = path.write_text(json.dumps(items), encoding="utf-8")
        return run("batch", "--file", str(path))

    def test_batch_verdicts_refuse_stale_exchanges_before_any_list_write(self) -> None:
        from scripts.review_links import change_page

        root = self.repo.parent/'links'
        with mock.patch.dict(os.environ, {'REVIEW_LINKS_ROOT': str(root)}):
            paths = self.batch_lists()
            status = change_page.DeliveryStatus(root)
            for index, state in enumerate(('question', 'old validation', 'missing validation', 'completed validation'), 1):
                with self.subTest(state=state):
                    row = f'C{index}'
                    page = change_page.ReviewPage(paths[1], PRODUCTION, (row,), '')
                    old = status.begin(page, row, 'validation', 'The old check.')
                    current = status.begin(page, row, 'validation', 'The current check.')
                    identity = '' if state == 'missing validation' else old
                    if state == 'question':
                        _ = status.ask(page, row, 'A newer question.')
                    elif state == 'completed validation':
                        status.clear(page, row, 'validation')
                    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
                    record = status.path(page, row)
                    before_record = record.read_bytes() if record.exists() else b''
                    head = self.git('rev-parse', 'HEAD')
                    code, output, errors = self.run_batch([
                        {'op': 'edit', 'production': DOC, 'list': str(paths[0]), 'row': row,
                         'change': 'This edit must stay in memory', 'check': 'Read', 'see': 'Proof'},
                        {'op': 'verdict', 'production': DOC, 'list': str(paths[1]), 'row': row,
                         'verdict': 'works', 'validation': identity},
                    ])
                    reason = ('this row has no open question' if state == 'completed validation' else
                              'this question id does not match the current question')
                    self.assertEqual((code, output, errors.strip()), (1, '', 'batch item 1: '+reason))
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before)
                    self.assertEqual(record.read_bytes() if record.exists() else b'', before_record)
                    self.assertEqual(self.git('rev-parse', 'HEAD'), head)
                    self.assertEqual(self.git('diff', '--cached', '--name-only'), '')
                    if state == 'old validation':
                        self.assertEqual(status.slots(page, row).validation,
                                         change_page.DeliveryIntent(current, 'validation', 'The current check.'))

    def test_batch_verdict_accepts_the_current_validation_id_with_one_commit(self) -> None:
        from scripts.review_links import change_page

        root = self.repo.parent/'links'
        with mock.patch.dict(os.environ, {'REVIEW_LINKS_ROOT': str(root)}):
            paths = self.batch_lists()
            status = change_page.DeliveryStatus(root)
            page = change_page.ReviewPage(paths[1], PRODUCTION, ('C1',), '')
            identity = status.begin(page, 'C1', 'validation', 'The current check.')
            head = self.git('rev-parse', 'HEAD')
            code, output, errors = self.run_batch([
                {'op': 'edit', 'production': DOC, 'list': str(paths[0]), 'row': 'C1',
                 'change': 'The accepted edit', 'check': 'Read', 'see': 'Proof'},
                {'op': 'verdict', 'production': DOC, 'list': str(paths[1]), 'row': 'C1',
                 'verdict': 'works', 'validation': identity},
            ])
            self.assertEqual(status.slots(page, 'C1').validation,
                             change_page.DeliveryIntent(identity, 'validation', 'The current check.'))
        self.assertEqual((code, errors), (0, ''))
        self.assertIn('The accepted edit', output)
        self.assertIn('C1 landed', output)
        self.assertEqual(self.git('rev-list', '--count', f'{head}..HEAD'), '1')
        self.assertEqual(next(row['Change'] for row in change_review.pending(paths[0]) if row['#'] == 'C1'), 'The accepted edit')
        self.assertEqual(next(row['Verdict'] for row in change_review.review_rows(paths[1]) if row['#'] == 'C1'), 'works')

    def test_batch_validation_fault_reopens_a_change_without_a_review_log(self) -> None:
        from scripts.review_links import review_later

        root = self.repo.parent/'links'
        key = 'natedev/C1'
        state = self.repo.parent/'showrunner-state'
        with mock.patch.dict(os.environ, {'REVIEW_LINKS_ROOT': str(root), 'SHOWRUNNER_STATE_DIR': str(state)}):
            paths = self.batch_lists()
            record = change_routing.delivery_path(root, paths[1], 'C1')
            record.parent.mkdir(parents=True, exist_ok=True)
            _ = record.write_text(json.dumps({'feedback': 'Check the spacing.'}))
            until = datetime.fromisoformat('2099-01-01T00:00:00-05:00')
            review_later.save(key, until)
            review_later.save('natedev/C2', until)
            head = self.git('rev-parse', 'HEAD')
            code, output, errors = self.run_batch([
                {'op': 'edit', 'production': DOC, 'list': str(paths[0]), 'row': 'C1',
                 'change': 'The accepted edit', 'check': 'Read', 'see': 'Proof'},
                {'op': 'verdict', 'production': DOC, 'list': str(paths[1]), 'row': 'C1',
                 'verdict': 'not works: the spacing differs'},
            ])
            remaining = review_later.times()
        self.assertEqual((code, errors), (0, ''))
        self.assertIn('The accepted edit', output)
        self.assertIn('the check found a problem. The change returned to Open.', output)
        self.assertEqual(self.git('rev-list', '--count', f'{head}..HEAD'), '1')
        row = next(row for row in change_review.pending(paths[1]) if row['#'] == 'C1')
        self.assertIn('Check found a problem: not works: the spacing differs', row['Review log'])
        self.assertTrue(change_routing.waits_for_user(paths[1], row, root))
        self.assertEqual(remaining, {'natedev/C2': until})

    def test_a_batch_writes_two_lists_with_one_lock_and_commit(self) -> None:
        with mock.patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.repo.parent / "links")}):
            paths = self.batch_lists()
            image = self.repo.parent / "shot.png"
            _ = image.write_bytes(b"fixture image")
            old_images: list[str] = []
            for path in paths:
                for row in ("C2", "C4"):
                    old_image = image_store.register_change(image)
                    old_images.append(old_image)
                    _ = change_review.edit_row(path, row, change_review.KeepRowText(), date(2026, 11, 15),
                                               PRODUCTION, image=old_image)
            items: list[object] = []
            for path in paths:
                for index in range(1, 16):
                    item: dict[str, object] = {"production": DOC, "list": str(path), "row": f"C{index}"}
                    if index % 5 in (0, 4):
                        item.update(op="verdict", verdict="works" if index % 5 == 0 else "not works")
                    else:
                        item["op"] = "edit"
                        if index % 5 != 2:
                            item.update(change=f"Edited {index}", check="Open", see=f"Result {index}")
                        if index % 5 in (2, 3):
                            item["image"] = str(image)
                    items.append(item)
            previous = self.git("rev-parse", "HEAD")
            remove_image = image_store.remove_change
            flock = fcntl.flock
            folder = self.path.parent.stat()
            folder_locks: list[int] = []

            def track_lock(descriptor: int | TextIO, operation: int) -> None:
                number = descriptor if isinstance(descriptor, int) else descriptor.fileno()
                target = os.fstat(number)
                if operation == fcntl.LOCK_EX and (target.st_dev, target.st_ino) == (folder.st_dev, folder.st_ino):
                    folder_locks.append(number)
                flock(descriptor, operation)

            def remove_after_write(root: Path, identity: str) -> None:
                descriptor = os.open(self.path.parent, os.O_RDONLY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertEqual(self.git("rev-list", "--count", f"{previous}..HEAD"), "1")
                    self.assertNotIn(identity, "".join(path.read_text() for path in paths))
                    remove_image(root, identity)
                finally:
                    os.close(descriptor)

            with (mock.patch.object(fcntl, "flock", side_effect=track_lock),
                  mock.patch.object(image_store, "remove_change", side_effect=remove_after_write)):
                code, output, errors = self.run_batch(items)

            self.assertEqual((code, errors), (0, ""))
            self.assertEqual(len(folder_locks), 1)
            self.assertEqual(len(output.splitlines()), 30)
            self.assertEqual(self.git("rev-list", "--count", f"{previous}..HEAD"), "1")
            subject, changed = self.last()
            self.assertEqual(subject, "change-review: batch 30 writes (hana 15, natedev 15)")
            self.assertEqual(set(changed), {path.relative_to(self.repo).as_posix() for path in paths})
            for identity in old_images:
                self.assertEqual(image_store.change_image(self.repo.parent / "links", identity), "")
            for path in paths:
                pending = {row["#"]: row for row in change_review.pending(path)}
                reviewed = {row["#"]: row for row in change_review.review_rows(path) if row.get("Verdict")}
                self.assertEqual(len(pending), 9)
                self.assertEqual(len(reviewed), 6)
                self.assertEqual(self.git("show", f"HEAD:{path.relative_to(self.repo).as_posix()}"), path.read_text().strip())
                for index in range(1, 16):
                    row = f"C{index}"
                    if index % 5 in (0, 4):
                        self.assertEqual(reviewed[row]["Verdict"], "works" if index % 5 == 0 else "not works")
                    else:
                        self.assertEqual(pending[row]["Change"], f"Original {index}" if index % 5 == 2 else f"Edited {index}")
                        self.assertEqual(pending[row][change_review.CHECK], "Read. You see: Proof" if index % 5 == 2
                                         else f"Open. You see: Result {index}")
                        self.assertIn(next(line for line in path.read_text().splitlines() if line.startswith(f"| {row} |")), output)
                        if index % 5 in (2, 3):
                            self.assertTrue(image_store.change_image(self.repo.parent / "links", pending[row][change_review.IMAGE]))

    def test_a_bad_batch_item_keeps_all_lists_and_git_unchanged(self) -> None:
        paths = self.batch_lists()
        _ = change_review.record_verdict(paths[1], "C2", "works", date(2026, 11, 15), PRODUCTION)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        head = self.git("rev-parse", "HEAD")
        for failure in ("missing row", "verdict conflict", "invalid item", "partial text", "duplicate row"):
            with self.subTest(failure=failure):
                bad: object
                if failure == "missing row":
                    bad = {"op": "verdict", "production": DOC, "list": str(paths[1]), "row": "C999", "verdict": "works"}
                elif failure == "verdict conflict":
                    bad = {"op": "verdict", "production": DOC, "list": str(paths[1]), "row": "C2", "verdict": "not works"}
                elif failure == "partial text":
                    bad = {"op": "edit", "production": DOC, "list": str(paths[1]), "row": "C1", "change": "Incomplete"}
                elif failure == "duplicate row":
                    bad = {"op": "verdict", "production": DOC, "list": str(paths[0]), "row": "C1", "verdict": "works"}
                else:
                    bad = {"op": "unknown", "production": DOC, "list": str(paths[1]), "row": "C1"}
                code, output, errors = self.run_batch([
                    {"op": "edit", "production": DOC, "list": str(paths[0]), "row": "C1",
                     "change": "Must stay in memory", "check": "Read", "see": "Proof"}, bad,
                ])
                self.assertEqual(code, 1)
                self.assertEqual(output, "")
                self.assertIn("batch item 1", errors)
                if failure == "duplicate row":
                    self.assertIn("batch item 1: row C1 is already item 0", errors)
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_a_batch_edit_of_a_missing_row_refuses_before_any_write(self) -> None:
        paths = self.batch_lists()
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        head = self.git("rev-parse", "HEAD")
        with mock.patch.object(image_store, "register_change") as register:
            code, output, errors = self.run_batch([
                {"op": "edit", "production": DOC, "list": str(paths[0]), "row": "C1",
                 "change": "Must not write", "check": "Read", "see": "Proof", "image": "unused.png"},
                {"op": "edit", "production": DOC, "list": str(paths[1]), "row": "C999",
                 "change": "Missing", "check": "Read", "see": "Proof"},
            ])
            register.assert_not_called()
        self.assertEqual((code, output), (1, ""))
        self.assertIn("batch item 1: C999 is not on the list to review", errors)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_a_batch_rerun_finishes_after_the_second_list_write_stops(self) -> None:
        paths = self.batch_lists()
        before = {path: path.read_bytes() for path in paths}
        head = self.git("rev-parse", "HEAD")
        items: list[object] = [
            {"op": "verdict", "production": DOC, "list": str(paths[0]), "row": "C1", "verdict": "works"},
            {"op": "edit", "production": DOC, "list": str(paths[1]), "row": "C1",
             "change": "Recovered edit", "check": "Read", "see": "Proof"},
        ]
        from scripts.lib.atomic_file import write_text_atomic

        def stop_second_list(path: Path, text: str) -> None:
            if path == paths[1]:
                raise KeyboardInterrupt("Stopped before the second list write")
            write_text_atomic(path, text)

        with (mock.patch.object(change_review, "write_text_atomic", side_effect=stop_second_list),
              self.assertRaises(KeyboardInterrupt)):
            _ = self.run_batch(items)
        self.assertNotEqual(paths[0].read_bytes(), before[paths[0]])
        self.assertEqual(paths[1].read_bytes(), before[paths[1]])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        saved = paths[0].read_bytes(), paths[0].stat().st_mtime_ns
        code, output, errors = self.run_batch(items)
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("already has this verdict", output)
        self.assertIn("Recovered edit", output)
        self.assertEqual((paths[0].read_bytes(), paths[0].stat().st_mtime_ns), saved)
        self.assertEqual(self.git("rev-list", "--count", f"{head}..HEAD"), "1")
        self.assertEqual(set(self.last()[1]), {path.relative_to(self.repo).as_posix() for path in paths})
        for path in paths:
            self.assertEqual(self.git("show", f"HEAD:{path.relative_to(self.repo).as_posix()}"), path.read_text().strip())

    def test_a_batch_refuses_lists_in_different_folders_before_locking(self) -> None:
        paths = self.batch_lists()
        moved = paths[1].parent / "separate" / paths[1].name
        moved.parent.mkdir()
        _ = paths[1].rename(moved)
        targets = paths[0], moved
        before = {path: path.read_bytes() for path in targets}
        head = self.git("rev-parse", "HEAD")
        code, output, errors = self.run_batch([
            {"op": "verdict", "production": DOC, "list": str(path), "row": "C1", "verdict": "works"}
            for path in targets
        ])
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("folder", errors)
        self.assertEqual({path: path.read_bytes() for path in targets}, before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_another_staged_file_stays_staged_and_uncommitted(self) -> None:
        _ = (self.repo / "note.md").write_text("staged edit\n", encoding="utf-8")
        _ = (self.repo / "draft.md").write_text("new\n", encoding="utf-8")
        _ = self.git("add", "note.md", "draft.md")
        _ = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C")
        self.assertEqual(self.last(), ("change-review: hana add C1", ["change-review/change-review - hana.md"]))
        self.assertEqual(self.git("diff", "--cached", "--name-only").splitlines(), ["draft.md", "note.md"])
        self.assertEqual(self.git("show", ":note.md"), "staged edit")

    def test_a_list_outside_any_repository_is_written_and_not_committed(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        outside = Path(directory.name) / "change-review" / "hana.md"
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(outside), "--change", "A", "--check", "B", "--see", "C"), (0, "C1\n", ""))
        self.assertIn("| C1 | A |", outside.read_text(encoding="utf-8"))
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def ready_arguments(self, *, names: tuple[str, ...] = ("First", "Second"), rows_per_merge: int = 1) -> tuple[str, ...]:
        self.path = self.path.with_name("change-review - commit-scan.md")
        _ = self.enterContext(isolated_staff_file(self.repo.parent / "staff.json", {}))
        register_list_keeper()
        self.enterContext(mock.patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.path.parent)}))
        source, _, _ = origin_commits(self.repo.parent)
        production = source / "production.md"
        _ = production.write_text("# Scan fixture\n"
                                  + f"- **Change review:** `{self.path}`\n")
        _ = fixture_member("showrunner", name="commit-scan", doc=staff.LiveDoc(remote.local_machine(), production))
        for name in names:
            titles = [name] if rows_per_merge == 1 else [f"{name} {number}" for number in range(1, rows_per_merge + 1)]
            trailers = "\n".join(f"Change-Review: {title} | Read | Result" for title in titles)
            message = pictured_review_lines(f"{name} change\n\n{trailers}")
            for arguments in (("checkout", "-qb", name), ("commit", "-qm", message, "--allow-empty"),
                              ("checkout", "-q", "main"), ("merge", "--no-ff", "-qm", f"Merge {name}", name)):
                _ = subprocess.run(["git", "-C", str(source), *arguments], check=True,
                                   capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(["git", "-C", str(source), "push", "origin", "main"], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        return ("list-ready", "--repo", str(source), "--production", "commit-scan", "--merge-branch", "main")

    @contextmanager
    def hold_vault_lock(self) -> Generator[Callable[[], None]]:
        with ForkChildren() as children:
            ready, announce = children.pipe()
            stop, release = children.pipe()

            def hold() -> int:
                with main_push_lock.main_push_lock(self.repo, "agent-notes"):
                    _ = os.write(announce, b"1")
                    return 0 if os.read(stop, 1) == b"1" else 1

            child = children.start(hold, pass_fds=(announce, stop))
            self.assertEqual(select.select([ready], [], [], TEST_HANG_GUARD_SECS)[0], [ready])
            self.assertEqual(os.read(ready, 1), b"1")

            def finish() -> None:
                _ = os.write(release, b"1")
                result = child.result()
                self.assertEqual(result.returncode, 0, result.stderr)

            yield finish

    def test_list_ready_reports_uncommitted_writes_once_while_the_vault_lock_is_held(self) -> None:
        arguments = self.ready_arguments()
        with self.hold_vault_lock() as release:
            code, output, error = run(*arguments)
            self.assertEqual(code, 0)
            self.assertEqual(output.count("| C"), 2)
            self.assertEqual(len(error.splitlines()), 1, error)
            self.assertIn("2 new rows saved. The commit attempt failed", error)
            self.assertIn(self.path.name, error)
            self.assertIn(os.strerror(errno.EAGAIN), error)
            self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
            code, output, error = run(*arguments)
            self.assertEqual((code, output), (0, ""))
            self.assertEqual(len(error.splitlines()), 1, error)
            self.assertIn("0 new rows saved. The commit attempt failed", error)
            release()

    def test_merge_publication_warns_once_and_the_next_add_commits_all_rows(self) -> None:
        arguments = self.ready_arguments(rows_per_merge=3)
        checkout = Path(arguments[2])
        production = production_doc.ProductionDocument(checkout / "production.md", "commit-scan", "main",
                                                        checkout, self.repo.parent / "log", ZoneInfo("UTC"))
        before = self.git("rev-parse", "HEAD")
        output, warnings = io.StringIO(), io.StringIO()
        with self.hold_vault_lock() as release:
            with (mock.patch.object(main_push_lock, "main_push_lock", wraps=main_push_lock.main_push_lock) as lock,
                  redirect_stdout(output), redirect_stderr(warnings)):
                merge_checkpoint.record_publication_changes(production)
            lock.assert_called_once_with(self.repo, "change-review", wait=False)
            self.assertEqual(self.git("rev-parse", "HEAD"), before)
            release()
        self.assertIn(f"6 row(s) added to {self.path}", output.getvalue())
        self.assertEqual(len(warnings.getvalue().splitlines()), 1, warnings.getvalue())
        self.assertIn(f"{self.path}: 6 new rows saved.", warnings.getvalue())
        self.assertIn(os.strerror(errno.EAGAIN), warnings.getvalue())
        names = {f"{name} {number}" for name in ("First", "Second") for number in range(1, 4)}
        self.assertEqual({row["Change"] for row in change_review.pending(self.path)}, names)
        self.assertEqual(run_with_image("add", "--production", "commit-scan", "--list", str(self.path),
                                        "--change", "Next", "--check", "Read", "--see", "Result"), (0, "C7\n", ""))
        self.assertEqual(self.git("rev-list", "--count", f"{before}..HEAD"), "1")
        committed = self.git("show", f"HEAD:{self.path.relative_to(self.repo)}")
        self.assertEqual(committed, self.path.read_text(encoding="utf-8").strip())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_list_ready_commits_after_agent_notes_releases_the_vault_lock(self) -> None:
        arguments = self.ready_arguments()
        with self.hold_vault_lock() as release:
            code, output, error = run(*arguments)
            self.assertEqual(code, 0)
            self.assertEqual(output.count("| C"), 2)
            self.assertEqual(len(error.splitlines()), 1, error)
            self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
            release()
        self.assertEqual(run(*arguments), (0, "", ""))
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([row["Change"] for row in change_review.pending(self.path)], ["First", "Second"])

    def test_list_ready_warns_only_for_the_list_that_stays_uncommitted(self) -> None:
        arguments = self.ready_arguments(names=("First", "Second", "Third"))
        other = self.path.with_name("change-review - other.md")
        with self.hold_vault_lock() as release:
            lock = (self.repo / ".git" / "main-push.lock").stat()
            real_flock = fcntl.flock

            def release_after_first_attempt(descriptor: int | TextIO, operation: int) -> None:
                try:
                    real_flock(descriptor, operation)
                except BlockingIOError:
                    number = descriptor if isinstance(descriptor, int) else descriptor.fileno()
                    if os.path.samestat(os.fstat(number), lock):
                        release()
                    raise

            with (mock.patch.object(fcntl, "flock", release_after_first_attempt),
                  mock.patch.object(change_review, "list_path", side_effect=[self.path, other, self.path])):
                code, output, error = run(*arguments)
        self.assertEqual(code, 0, error)
        self.assertEqual(output.count("| C"), 3)
        self.assertEqual(len(error.splitlines()), 1, error)
        self.assertIn("2 new rows saved. The commit attempt failed", error)
        reason = BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        self.assertIn(f"({reason})", error)
        self.assertIn(str(self.path), error)
        self.assertNotIn(other.name, error)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.git("status", "--porcelain", "-z"), f"?? {self.path.relative_to(self.repo)}\0")
        self.assertEqual([row["Change"] for row in change_review.pending(self.path)], ["First", "Third"])
        self.assertEqual([row["Change"] for row in change_review.pending(other)], ["Second"])

    def test_a_held_index_lock_warns_writes_and_the_next_add_commits_both_rows(self) -> None:
        lock = self.repo / ".git" / "index.lock"
        _ = lock.write_text("", encoding="utf-8")
        code, output, error = run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "A", "--check", "B", "--see", "C")
        self.assertEqual((code, output), (0, "C1\n"))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"change review: {self.path} written but not committed: ", error)
        self.assertIn("; the next write commits it", error)
        self.assertIn("| C1 | A |", self.path.read_text(encoding="utf-8"))
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")
        lock.unlink()
        self.assertEqual(run_with_image("add", "--production", DOC, "--list", str(self.path), "--change", "C", "--check", "D", "--see", "E"), (0, "C2\n", ""))
        self.assertEqual(self.last(), ("change-review: hana add C2", ["change-review/change-review - hana.md"]))
        committed = self.git("show", "HEAD:change-review/change-review - hana.md")
        self.assertIn("| C1 | A |", committed)
        self.assertIn("| C2 | C |", committed)
        self.assertEqual(self.git("status", "--porcelain"), "")
        items: list[object] = [{"op": "edit", "production": DOC, "list": str(self.path), "row": "C1",
                                "change": "Batch edit", "check": "Read", "see": "Proof"}]
        head = self.git("rev-parse", "HEAD")
        _ = lock.write_text("", encoding="utf-8")
        code, output, error = self.run_batch(items)
        self.assertEqual(code, 0)
        self.assertIn("Batch edit", output)
        self.assertIn("written but not committed", error)
        self.assertIn("index.lock", error)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertIn("| C1 | Batch edit |", self.path.read_text(encoding="utf-8"))
        saved = self.path.read_bytes(), self.path.stat().st_mtime_ns
        lock.unlink()
        code, output, error = self.run_batch(items)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Batch edit", output)
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), saved)
        self.assertEqual(self.git("rev-list", "--count", f"{head}..HEAD"), "1")
        committed = self.git("show", "HEAD:change-review/change-review - hana.md")
        self.assertIn("| C1 | Batch edit |", committed)
        self.assertEqual(self.git("status", "--porcelain"), "")


class ProductionMergeCommitsTest(unittest.TestCase):
    repo: Path = Path()
    own_doc: Path = Path()
    other_doc: Path = Path()
    previous: str = ""
    foreign: str = ""

    def git(self, *arguments: str, cwd: Path | None = None) -> str:
        environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_AUTHOR_DATE": "2026-10-29T12:00:00Z", "GIT_COMMITTER_DATE": "2026-10-29T12:00:00Z"}
        return subprocess.run(["git", "-C", str(cwd or self.repo), "-c", "user.name=t",
                               "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *arguments],
                              capture_output=True, text=True, check=True, env=environment).stdout.strip()

    def commit(self, name: str, message: str) -> str:
        _ = (self.repo / name).write_text(message, encoding="utf-8")
        _ = self.git("add", name)
        _ = self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        origin, seed = root / "origin.git", root / "seed"
        seed.mkdir()
        _ = self.git("init", "--bare", str(origin), cwd=root)
        _ = self.git("init", "-q", "-b", "own-merge", cwd=seed)
        self.repo = seed
        self.previous = self.commit("base.py", "base")
        _ = self.git("remote", "add", "origin", str(origin))
        _ = self.git("push", "-q", "origin", "own-merge")
        _ = self.git("clone", "-q", "-b", "own-merge", str(origin), str(root / "clone"), cwd=root)
        self.repo = root / "clone"
        _ = self.git("checkout", "-q", "-b", "unit")
        _ = self.git("checkout", "-q", "-b", "other-merge")
        self.foreign = self.commit("foreign.py", "checkpoint(other): already reviewed in its production")
        _ = self.git("push", "-q", "origin", "other-merge")
        _ = self.git("checkout", "-q", "unit")
        _ = self.git("merge", "-q", "--no-ff", "-m", "merge other production", "origin/other-merge")
        own_checkout, other_checkout = root / "own", root / "other"
        _ = self.git("worktree", "add", "-q", str(own_checkout), "own-merge")
        _ = self.git("worktree", "add", "-q", str(other_checkout), "other-merge")
        self.own_doc, self.other_doc = own_checkout / "own-production.md", other_checkout / "other-production.md"
        for doc, branch in ((self.own_doc, "own-merge"), (self.other_doc, "other-merge")):
            _ = doc.write_text(f"- **Merge branch:** `{branch}`\n"
                               + f"- **Change review:** `{root / 'review.md'}`\n", encoding="utf-8")
        _ = self.enterContext(mock.patch.object(change_review, "showrunner_of",
                                               side_effect=change_review.ChangeReviewError("not running")))

    def commits(self) -> list[change_review.Commit]:
        return change_review.unit_commits(self.repo, "HEAD", self.previous, "own-merge",
                                          productions=lambda: (self.own_doc, self.other_doc))

    def test_imported_production_commits_leave_only_the_units_missing_line(self) -> None:
        own = self.commit("unit.py", "checkpoint(unit): own work")
        refused = change_review.missing(self.commits())
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].startswith(own[:8]))
        self.assertNotIn(self.foreign[:8], refused[0])

    def test_imported_production_commits_need_no_cover_when_unit_has_its_line(self) -> None:
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        commits = self.commits()
        self.assertEqual([commit.sha for commit in commits], [own])
        self.assertEqual(change_review.missing(commits), [])

    def test_production_without_review_rows_keeps_its_commits_checked(self) -> None:
        _ = self.other_doc.write_text("- **Merge branch:** `other-merge`\n")
        _ = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        self.assertEqual([item.split()[0] for item in change_review.missing(self.commits())], [self.foreign[:8]])

    def test_production_in_another_repository_keeps_its_commits_checked(self) -> None:
        other = self.repo.parent / "unrelated"
        other.mkdir()
        _ = self.git("init", "-q", cwd=other)
        new_doc = other / self.other_doc.name
        _ = new_doc.write_text(self.other_doc.read_text())
        self.other_doc = new_doc
        _ = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        self.assertEqual([item.split()[0] for item in change_review.missing(self.commits())], [self.foreign[:8]])

    def test_unreadable_production_doc_keeps_the_existing_exclusions(self) -> None:
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        with mock.patch.object(showrunners, "timer_docs", return_value={
            "own": self.own_doc, "other": self.other_doc, "missing": self.repo.parent / "missing.md",
        }):
            commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "own-merge")
        self.assertEqual([commit.sha for commit in commits], [own])
        self.assertEqual(change_review.missing(commits), [])

    def test_linked_worktree_excludes_commits_reviewed_in_the_common_repository(self) -> None:
        checkout = self.repo.parent / "unit-checkout"
        _ = self.git("worktree", "add", "-q", "-b", "linked", str(checkout), "unit")
        self.repo = checkout
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        self.assertEqual([commit.sha for commit in self.commits()], [own])
        self.assertEqual(change_review.missing(self.commits()), [])

    def test_invalid_production_repository_keeps_valid_production_exclusions(self) -> None:
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        not_git = self.repo.parent / "not-git"
        not_git.mkdir()
        for repository in (self.repo.parent / "missing-repository", not_git):
            with self.subTest(repository=repository):
                invalid_doc = repository / "invalid-production.md"
                if repository.is_dir():
                    _ = invalid_doc.write_text("- **Merge branch:** `invalid-merge`\n"
                                               + f"- **Change review:** `{self.repo.parent / 'review.md'}`\n",
                                               encoding="utf-8")
                commits = change_review.unit_commits(
                    self.repo, "HEAD", self.previous, "own-merge",
                    productions=lambda: (self.own_doc, invalid_doc, self.other_doc))
                self.assertEqual([commit.sha for commit in commits], [own])
                self.assertEqual(change_review.missing(commits), [])

    def test_incomplete_production_doc_keeps_valid_production_exclusions(self) -> None:
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        invalid_doc = self.repo.parent / "incomplete-production.md"
        _ = invalid_doc.write_text(f"- **Repository:** `{self.repo}`\n"
                                  + f"- **Change review:** `{self.repo.parent / 'review.md'}`\n",
                                  encoding="utf-8")
        commits = change_review.unit_commits(
            self.repo, "HEAD", self.previous, "own-merge",
            productions=lambda: (self.own_doc, invalid_doc, self.other_doc))
        self.assertEqual([commit.sha for commit in commits], [own])
        self.assertEqual(change_review.missing(commits), [])

    def test_registered_productions_are_read_by_default(self) -> None:
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        with mock.patch.object(showrunners, "timer_docs", return_value={"own": self.own_doc, "other": self.other_doc}):
            commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "own-merge")
        self.assertEqual([commit.sha for commit in commits], [own])

    def test_repository_subdirectory_resolves_to_the_same_git_top_level(self) -> None:
        subdirectory = self.repo / "src"
        subdirectory.mkdir()
        _ = self.other_doc.write_text(self.other_doc.read_text().replace(str(self.repo), str(subdirectory)))
        own = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        self.assertEqual([commit.sha for commit in self.commits()], [own])

    def test_absent_origin_branch_does_not_exclude_its_local_commits(self) -> None:
        _ = self.git("update-ref", "-d", "refs/remotes/origin/other-merge")
        _ = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        self.assertEqual([item.split()[0] for item in change_review.missing(self.commits())], [self.foreign[:8]])

    def test_unreadable_timer_registry_keeps_the_existing_exclusions(self) -> None:
        _ = self.commit("unit.py", f"checkpoint(unit): own work\n\n{SEE_WITH_IMAGE}")
        with mock.patch.object(showrunners, "timer_docs", side_effect=OSError("cannot read production registry")):
            commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "own-merge")
        self.assertEqual([item.split()[0] for item in change_review.missing(commits)], [self.foreign[:8]])


class RepositoryTest(unittest.TestCase):
    """A unit branch with its own checkpoints and a merge from the merge branch."""

    repo: Path = Path()
    previous: str = ""

    def git(self, *arguments: str, day: str = "2026-10-15T12:00:00-04:00") -> str:
        environment = {**os.environ, "GIT_AUTHOR_DATE": day, "GIT_COMMITTER_DATE": day,
                       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               "-c", "commit.gpgsign=false", *arguments],
                              capture_output=True, text=True, check=True, env=environment).stdout.strip()

    def commit(self, name: str, message: str, day: str = "2026-10-15T12:00:00-04:00") -> str:
        _ = (self.repo / name).write_text(message, encoding="utf-8")
        _ = self.git("add", name)
        _ = self.git("commit", "-q", "-m", message, day=day)
        return self.git("rev-parse", "HEAD")

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        _ = self.enterContext(isolated_staff_file(self.repo / "staff.json", {}))
        _ = self.git("init", "-q", "-b", "merge")
        self.previous = self.commit("base.py", "checkpoint(u): base\n\nChange-Review: none — base")
        _ = self.git("checkout", "-q", "-b", "unit")
        _ = self.git("checkout", "-q", "merge")
        _ = self.commit("other.py", "checkpoint(other): no trailer, merged into the unit")
        _ = self.git("update-ref", "refs/remotes/origin/merge", "HEAD")
        _ = self.git("checkout", "-q", "unit")
        _ = self.git("merge", "-q", "--no-ff", "-m", "merge(u): origin/merge", "origin/merge")

    def test_the_image_cutoff_uses_committer_time_in_unit_and_merge_readers(self) -> None:
        stamps = (1794805199, 1794805200)
        checkpoints: list[str] = []
        for timestamp in stamps:
            _ = self.git("commit", "--allow-empty", "-m", "checkpoint(u): grid\n\n" + SEE,
                         "--date=2026-11-17T12:00:00-05:00", day=f"@{timestamp} -0500")
            checkpoints.append(self.git("rev-parse", "HEAD"))
        unit_commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "merge")
        merged = self.merged("unit", "Merge u")
        for commits in (unit_commits, change_review.merge_commits(self.repo, merged)):
            with self.subTest(commits=[commit.sha for commit in commits]):
                self.assertEqual({commit.sha: commit.timestamp for commit in commits}, dict(zip(checkpoints, stamps)))
                refused, = change_review.missing(commits)
                self.assertTrue(refused.startswith(checkpoints[1][:8]))
                self.assertIn("has no image", refused)

    def test_only_the_units_own_checkpoints_are_read(self) -> None:
        checkpoint = self.commit("a.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        commits = change_review.unit_commits(self.repo, checkpoint, self.previous, "merge")
        self.assertEqual([commit.subject for commit in commits], ["checkpoint(u): grid"])
        self.assertEqual(change_review.missing(commits), [])
        self.assertEqual(change_review.visible(commits), [GRID_WITH_IMAGE])

        with self.subTest(subject="queue(7): grid"):
            queued = self.commit("a.py", f"queue(7): grid\n\n{SEE_WITH_IMAGE}")
            commits = change_review.unit_commits(self.repo, queued, checkpoint, "merge")
            self.assertEqual([commit.subject for commit in commits], ["queue(7): grid"])
            self.assertEqual(change_review.missing(commits), [])
            self.assertEqual(change_review.visible(commits), [GRID_WITH_IMAGE])

        _ = self.merged("unit", "Merge initial checkpoints")
        for layout in ("linear", "merged", "sibling", "checkpoints"):
            with self.subTest(layout=layout):
                _ = self.git("checkout", "unit")
                previous = self.git("rev-parse", "HEAD")
                earlier: list[str] = []
                earlier_rows: list[Visible] = []
                if layout == "checkpoints":
                    earlier.append(self.commit("earlier.py",
                                               "checkpoint(u): earlier\n\nChange-Review: Earlier change | Read | Earlier result | image 012345abcdef"))
                    earlier_rows.append(Visible("Earlier change", "Read", "Earlier result", image="012345abcdef"))
                if layout == "merged":
                    _ = self.git("checkout", "-b", "draft-side")
                _ = self.commit(f"draft-{layout}.py",
                                "fix(u): draft\n\nChange-Review: Draft change | Draft check | Draft result | image 012345abcdef")
                if layout == "merged":
                    _ = self.git("checkout", "unit")
                    _ = self.git("merge", "--no-ff", "draft-side", "-m", "Merge worker draft")
                final = self.commit(f"final-{layout}.py", f"checkpoint(u): final\n\n{SEE_WITH_IMAGE}")
                _ = self.git("checkout", "-b", f"queue-{layout}", previous if layout == "sibling" else final)
                queued = self.commit(f"queue-{layout}.py",
                                     "queue(7): later change\n\nChange-Review: Queued later | Read | Queue result | image 012345abcdef")
                _ = self.git("checkout", "unit")
                _ = self.git("merge", "--no-ff", f"queue-{layout}", "-m", "Merge queued change")
                tip = self.git("rev-parse", "HEAD")
                unit_commits = change_review.unit_commits(self.repo, tip, previous, "merge")
                merged = self.merged("unit", f"Merge {layout} unit")
                for commits in (unit_commits, change_review.merge_commits(self.repo, merged)):
                    self.assertEqual(change_review.missing(commits), [])
                    self.assertCountEqual([commit.sha for commit in change_review.review_commits(commits)], [*earlier, final, queued])
                    self.assertCountEqual(change_review.visible(commits),
                                          [*earlier_rows, GRID_WITH_IMAGE, Visible("Queued later", "Read", "Queue result", image="012345abcdef")])

    def test_a_merge_reads_its_parents_with_one_git_command_and_refuses_unknown_commits(self) -> None:
        checkpoint = self.commit("a.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        merged = self.merged("unit", "Merge u")
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as commands:
            commits = change_review.merge_commits(self.repo, merged)
        invocations = [cast(list[str], call.args[0]) for call in commands.call_args_list]
        self.assertEqual(sum("--parents" in command for command in invocations), 1)
        self.assertEqual([commit.sha for commit in commits], [checkpoint])
        self.assertEqual(change_review.merge_commits(self.repo, checkpoint), [])
        with self.assertRaises(change_review.ChangeReviewError):
            _ = change_review.merge_commits(self.repo, "f" * 40)

    def test_a_tree_reads_a_branch_first_parent_line_once(self) -> None:
        checkpoint = self.commit("a.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        merged = self.merged("unit", "Merge u")
        doc = self.repo / "production.md"
        _ = doc.write_text(f"- **Repository:** {self.repo}\n- **Merge branch:** merge\n")
        tree = change_review.Tree([doc])
        with mock.patch.object(subprocess, "run", wraps=subprocess.run) as commands:
            self.assertEqual(tree.landed_on(self.repo, merged), doc)
            self.assertIsNone(tree.landed_on(self.repo, checkpoint))
            self.assertEqual(tree.landed_on(self.repo, merged), doc)
        invocations = [cast(list[str], call.args[0]) for call in commands.call_args_list]
        self.assertEqual(sum("--first-parent" in command for command in invocations), 1)

    def test_a_markdown_only_checkpoint_needs_no_line_but_its_line_is_read(self) -> None:
        _ = self.commit("a.md", "checkpoint(u): doc without a line")
        checkpoint = self.commit("b.md", f"checkpoint(u): doc with a line\n\n{SEE_WITH_IMAGE}")
        commits = change_review.unit_commits(self.repo, checkpoint, self.previous, "merge")
        self.assertEqual(change_review.missing(commits), [])
        self.assertEqual(change_review.visible(commits), [GRID_WITH_IMAGE])

    def test_a_commit_with_markdown_and_a_test_needs_no_line(self) -> None:
        _ = (self.repo / "a.md").write_text("Test notes\n", encoding="utf-8")
        _ = self.git("add", "a.md")
        checkpoint = self.commit("test_a.py", "Add a test and its notes")
        commit, = change_review.unit_commits(self.repo, checkpoint, self.previous, "merge")
        self.assertCountEqual(commit.files, ("a.md", "test_a.py"))
        self.assertEqual(change_review.missing([commit]), [])

    def test_a_fix_with_no_review_line_is_refused(self) -> None:
        _ = self.commit("review notes.md", "docs(2529): explain the fix")
        subject = "fix(2529): repair the console"
        checkpoint = self.commit("console.py", subject)
        commits = change_review.unit_commits(self.repo, checkpoint, self.previous, "merge")
        refused, = change_review.missing(commits)
        self.assertTrue(refused.startswith(f"{checkpoint[:8]} {subject}: no Change-Review line"), refused)

    def test_a_checkpoint_without_a_line_is_refused_even_when_the_named_checkpoint_is_a_merge(self) -> None:
        _ = self.commit("a.py", "checkpoint(u): grid")
        _ = self.git("checkout", "-q", "-b", "side")
        _ = self.commit("b.md", "docs only")
        _ = self.git("checkout", "-q", "unit")
        _ = self.git("merge", "-q", "--no-ff", "-m", "merge(u): side", "side")
        refused = change_review.missing(change_review.unit_commits(self.repo, "HEAD", self.previous, "merge"))
        self.assertEqual(len(refused), 1)
        self.assertIn("checkpoint(u): grid: no Change-Review line", refused[0])

    def test_incoming_merge_trailers_refuse_but_reviewed_history_stays_excluded(self) -> None:
        _ = self.commit("a.py", "plain change")
        _ = self.git("checkout", "-qb", "side")
        _ = self.commit("b.md", "side change")
        _ = self.git("checkout", "-q", "unit")
        for trailer in (SEE_WITH_IMAGE, change_review.COVERS + ": malformed"):
            _ = self.git("merge", "-q", "--no-ff", "-m", "Merge side\n\n" + trailer, "side")
            with self.assertRaisesRegex(change_review.ChangeReviewError, "Put the lines on a plain commit after the merge"):
                _ = change_review.unit_commits(self.repo, "HEAD", self.previous, "merge")
            _ = self.git("reset", "--hard", "HEAD^1")
        _ = self.git("merge", "-q", "--no-ff", "-m", "Merge side\n\n" + SEE_WITH_IMAGE, "side")
        merged = self.git("rev-parse", "HEAD")
        _ = self.git("update-ref", "refs/remotes/origin/merge", merged)
        plain = self.commit("repair.py", "checkpoint(u): repair\n\n" + SEE_WITH_IMAGE)
        self.assertEqual([commit.sha for commit in change_review.unit_commits(self.repo, plain, self.previous, "merge")], [plain])

    def test_incoming_merge_with_a_none_line_is_left_out(self) -> None:
        plain = self.commit("a.py", "plain change")
        _ = self.git("checkout", "-qb", "side")
        side = self.commit("b.md", "side change")
        _ = self.git("checkout", "-q", "unit")
        _ = self.git("merge", "-q", "--no-ff", "-m", "checkpoint(u): merge",
                     "-m", "Change-Review: none — merge only", "side")
        commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "merge")
        self.assertEqual({commit.sha for commit in commits}, {plain, side})


    def test_a_later_checkpoint_covers_one_pushed_without_its_line(self) -> None:
        early = self.commit("a.py", "checkpoint(u): grid")
        self.assertEqual(len(change_review.missing(change_review.unit_commits(self.repo, "HEAD", self.previous, "merge"))), 1)
        _ = self.commit("b.py", f"checkpoint(u): change review\n\n{SEE_WITH_IMAGE}\nChange-Review-Covers: {early[:8]}")
        commits = change_review.unit_commits(self.repo, "HEAD", self.previous, "merge")
        self.assertEqual(change_review.missing(commits), [])
        self.assertEqual(change_review.visible(commits), [GRID_WITH_IMAGE])

    def test_a_checkpoint_made_before_the_rule_landed_is_not_read(self) -> None:
        _ = self.commit("a.py", "checkpoint(u): before the rule", day="2026-10-14T23:59:00-04:00")
        checkpoint = self.commit("b.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        commits = change_review.unit_commits(self.repo, checkpoint, self.previous, "merge")
        self.assertEqual([commit.subject for commit in commits], ["checkpoint(u): grid"])



    def merged(self, branch: str, message: str) -> str:
        """Merge `branch` into the merge branch, move origin/merge there and return the merge's short hash."""
        _ = self.git("checkout", "-q", "merge")
        _ = self.git("merge", "-q", "--no-ff", "-m", message, branch)
        _ = self.git("update-ref", "refs/remotes/origin/merge", "HEAD")
        return self.git("rev-parse", "--short=8", "HEAD")


    def test_backfill_fills_older_rows_from_their_merges_and_names_a_row_it_cannot_trace(self) -> None:
        _ = self.commit("a.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        unit_merge = self.merged("unit", "Merge u")
        _ = self.git("checkout", "-q", "-b", "side", "merge")
        _ = self.commit("b.py", "a plain commit")
        side_merge = self.merged("side", "Merge side")
        folder = self.repo / "docs"
        folder.mkdir()
        top = folder / "top-production.md"
        _ = top.write_text(f"- **Repository:** {self.repo}\n- **Merge branch:** merge\n", encoding="utf-8")
        kid = folder / "kid-production.md"
        _ = kid.write_text(f"- **Repository:** {self.repo}\n- **Merge branch:** kid\n", encoding="utf-8")
        path = folder / "change-review - top.md"
        _ = path.write_text("## To review\n\n| # | Change | Merged | How to check |\n| --- | --- | --- | --- |\n"
                            + f"| C1 | {GRID_WITH_IMAGE.change} | 2026-10-15 · {unit_merge} | x |\n"
                            + f"| C2 | side change | 2026-10-15 · {side_merge} | x |\n"
                            + "| C3 | no hash | 2026-10-15 | x |\n\n"
                            + "## Reviewed\n\n| # | Change | Verdict | Date |\n| --- | --- | --- | --- |\n", encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        _ = recorded_unit("kid", "u", self.repo / "u", kid, plan="docs/u-plan.md")
        top_owner = fixture_member("showrunner", name="top", doc=staff.LiveDoc(remote.local_machine(), top))
        tree = change_review.Tree([top, kid])
        kid_owner = staff.snapshot().by_doc(remote.local_machine(), kid)
        assert kid_owner is not None
        expected = ({"C1": kid_owner.id, "C2": top_owner.id}, {"C3": "no merge hash"})
        self.assertEqual(change_review.backfill(path, tree, write=False), expected)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(change_review.backfill(path, tree, write=True), expected)
        rows = {row["#"]: row[change_review.PRODUCTION] for row in change_review.pending(path)}
        self.assertEqual(rows, {"C1": kid_owner.id, "C2": top_owner.id, "C3": ""})
        # A second run finds nothing left to fill.
        self.assertEqual(change_review.backfill(path, tree, write=False), ({}, {"C3": "no merge hash"}))

    def test_backfill_credits_a_style_childs_hand_off_change_to_the_parent_that_merged_it(self) -> None:
        _ = self.commit("a.py", f"checkpoint(u): grid\n\n{SEE_WITH_IMAGE}")
        handoff = self.merged("unit", "Merge style hand-off")
        folder = self.repo / "docs"
        folder.mkdir()
        top = folder / "top-production.md"
        _ = top.write_text(f"- **Repository:** {self.repo}\n- **Merge branch:** merge\n", encoding="utf-8")
        style = folder / "top-style-production.md"
        _ = style.write_text(f"- **Repository:** {self.repo}\n- **Merge branch:** style/main\n- **Kind:** style\n"
                             + f"- **Parent production:** {top}\n", encoding="utf-8")
        _ = recorded_unit("top-style", "u", self.repo / "u", style, plan="docs/u-plan.md")
        owner = fixture_member("showrunner", name="top", doc=staff.LiveDoc(remote.local_machine(), top))
        child = staff.snapshot().by_doc(remote.local_machine(), style)
        assert child is not None
        _ = staff.move(child.id, staff.ReportsTo(owner.id))
        path = folder / "change-review - top.md"
        _ = path.write_text("## To review\n\n| # | Change | Merged | How to check |\n| --- | --- | --- | --- |\n"
                            + f"| C1 | {GRID_WITH_IMAGE.change} | 2026-10-15 · {handoff} | x |\n\n"
                            + "## Reviewed\n\n| # | Change | Verdict | Date |\n| --- | --- | --- | --- |\n", encoding="utf-8")
        self.assertEqual(change_review.backfill(path, change_review.Tree([top, style]), write=True), ({"C1": owner.id}, {}))

    def test_a_root_merge_stamps_each_change_with_the_production_of_its_checkpoints_unit(self) -> None:
        folder = self.repo / "docs"
        folder.mkdir()
        top, kid = folder / "top-production.md", folder / "kid-production.md"
        _ = kid.write_text("# Kid\n", encoding="utf-8")
        _ = top.write_text("# Top\n", encoding="utf-8")
        commits = [change_review.Commit("1", "checkpoint(u-plan): grid", f"checkpoint(u-plan): grid\n\n{SEE_WITH_IMAGE}", (),
                                       change_review.CHECKED_FROM),
                   change_review.Commit("2", "checkpoint(own): grid", f"checkpoint(own): grid\n\n{SEE_WITH_IMAGE}", (),
                                       change_review.CHECKED_FROM)]
        unit = recorded_unit("kid", "u", self.repo, kid, plan="docs/u-plan.md")
        _ = recorded_showrunner("top", top)
        _ = recorded_showrunner("kid", kid, parent="top")
        identity = Path(os.environ["UNIT_HISTORY_DIR"]) / "runs/unit.jsonl"
        identity.parent.mkdir(parents=True, exist_ok=True)
        _ = identity.write_text(json.dumps({"schema_version": 1, "event_type": "checkpoint", "checkpoint_commit": "1",
                                            "owner_staff_id": unit.id, "unit": unit.name}) + "\n")
        with mock.patch.object(showrunners, "timer_docs", return_value={"top": top, "kid": kid}):
            self.assertEqual([change.source.production if isinstance(change.source, change_review.UnitSource) else top
                              for change in change_review.publication_changes(commits, top)], [top, kid])




from scripts.production.staff_test_support import StaffTestCase


class BranchOwnerLocationTests(StaffTestCase):
    def test_checkpoint_folder_alias_uses_the_staff_worktree(self) -> None:
        fixture = self.separated_unit_folders()
        owners = change_review.unit_branches([fixture.doc])
        self.assertEqual(owners[fixture.worktree.name].production, fixture.doc)
        self.assertNotIn("director", owners)

    def test_checkpoint_producer_uses_a_translated_worktree_path(self) -> None:
        from scripts.worktree import worktree_records

        fixture = self.separated_unit_folders()
        old = fixture.worktree.with_name("former")
        commit = "a" * 40
        event = {"checkpoint_commit": commit, "working_dir": str(old), "unit": fixture.unit.name}
        record = staff.snapshot()
        with (mock.patch.object(change_review, "load_events", return_value=([event], 0)),
              mock.patch.object(worktree_records, "resolve_saved_path", return_value=fixture.worktree) as resolve):
            self.assertEqual(change_review.checkpoint_producers(record), {commit: (fixture.unit.id, fixture.unit.name)})
        resolve.assert_called_once_with(old)


if __name__ == "__main__":
    _ = unittest.main()

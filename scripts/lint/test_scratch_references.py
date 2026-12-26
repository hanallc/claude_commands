#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for the files that name a session folder (List 6245)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest import mock

from scripts.lint import scratch_references
from scripts.production import record_store
from scripts.production.staff_test_support import fixture_runtime_id

SESSION = fixture_runtime_id("named-session")
OTHER = fixture_runtime_id("other-session")
KEEPER = fixture_runtime_id("list-keeper")


class PathTests(unittest.TestCase):
    def test_only_a_path_component_names_a_session(self) -> None:
        for text, named in (
            (f"/tmp/claude-1000/-home-user/{SESSION}/scratchpad/shot.png", True),
            (f"~/scratch/{SESSION}", True),
            (f"See /tmp/claude/session/{SESSION}.", True),
            (f"{SESSION}/scratchpad/shot.png", True),
            (f"file:///tmp%2Fclaude%2Fsession%2F{SESSION}%2Fshot.png", True),
            (rf"\/tmp\/claude\/session\/{SESSION}", True),
            (rf"{SESSION}\/scratchpad\/shot.png", True),
            (f"ls {SESSION}/>out", True),
            (f"/tmp/claude/session/{SESSION.upper()}/shot.png", True),
            (f'/tmp/claude/session/"{SESSION}"/shot.png', True),
            (f"'{SESSION}'/shot.png", True),
            (rf'cat \"/session/\"{SESSION}\"', True),
            (f"/tmp/claude/**{SESSION}**/shot.png", True),
            (f"/tmp/claude/session/{{{SESSION},{OTHER}}}", True),
            (f"{{{OTHER},{SESSION}}}/shot.png", True),
            (f"/tmp/claude/session/{{{OTHER},{SESSION},notes}}", True),
            (f"{{notes,{SESSION},{OTHER}}}/shot.png", True),
            (f'"{SESSION}"', False),
            (f'["/tmp/notes", "{SESSION}", "/tmp/notes"]', False),
            (f'["/tmp/","{SESSION}","/tmp/notes"]', False),
            (f"**{SESSION}**", False),
            (f"<td>{SESSION}</td>", False),
            (f'<session id="{SESSION}"/>', False),
            (f"| builds | {SESSION} |", False),
            (f"claude --resume {SESSION}", False),
            (f"~/.claude/projects/-home-user/{SESSION}.jsonl", False),
            (f"/tmp/{SESSION[:-1]}/scratchpad", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(scratch_references.named_sessions(text.encode()) - {OTHER}, {SESSION} if named else set())


class ReadTests(unittest.TestCase):
    vault: Path = Path()
    items: Path = Path()

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(home), "SHOWRUNNER_STATE_DIR": str(home / "state")}))
        docs = home / "docs"
        docs.mkdir()
        _ = self.enterContext(mock.patch.object(scratch_references, "DOCS", docs))
        self.vault = home / "rust/hanadocs"
        (self.vault / "issues").mkdir(parents=True)
        self.items = record_store.list_root() / KEEPER / "list"
        self.items.mkdir(parents=True)
        self.enterContext(mock.patch.dict(scratch_references.read_files, clear=True))

    def reason(self) -> str:
        return scratch_references.read().keep_reason(SESSION)

    def test_a_path_across_two_blocks_names_the_session(self) -> None:
        self.assertEqual(self.reason(), "")
        path = f"/tmp/claude/session/{SESSION}/shot.png"
        note = self.vault / "note.html"
        for cut in range(len(path)):
            # An earlier read of the note must not give the name.
            with (self.subTest(cut=cut), mock.patch.object(scratch_references, "BLOCK_BYTES", 100),
                  mock.patch.dict(scratch_references.read_files, clear=True)):
                _ = note.write_text(" " * (100 - cut) + path + " " * cut)
                self.assertEqual(self.reason(), f"a note names a path in this folder: {note}")

    def test_astra_names_in_notes_and_items(self) -> None:
        note = self.vault / "review.md"
        item = self.items / "L1.md"
        legacy = "20261111T110829Z-2404584"
        _ = note.write_text(f"/{SESSION}/log and /tmp/claude/astra/behavior-a1_bc234/review.md and {legacy}")
        _ = item.write_text('---\nid: "L1"\n---\n\nSee consultation-q_31abcd.\n')
        doc = scratch_references.DOCS / "guide.md"
        _ = doc.write_text(rf"/{OTHER}/log BEHAVIOR-A1\_bC235 behavior\-a1\_bc236 behavior-behavior-abc12345 {legacy.lower()[:-1]}1")
        found = scratch_references.read()
        self.assertEqual(found.keep_reason(OTHER), "")
        for name, source in ((SESSION, note), (legacy, note), ("behavior-a1_bc234", note), ("consultation-q_31abcd", item),
                             ("behavior-a1_bc235", doc), ("behavior-a1_bc236", doc),
                             ("behavior-abc12345", doc), (legacy[:-1] + "1", doc)):
            self.assertIn(str(source), found.keep_reason(name))

    def test_a_file_that_cannot_be_read_keeps_each_folder(self) -> None:
        damaged = self.items / "L1.md"
        _ = damaged.write_text("---\nid: ")
        self.assertIn(f"{damaged}: the List item is damaged", self.reason())
        _ = damaged.write_text('---\nid: "L1"\n---\n\n')
        self.assertEqual(self.reason(), "")
        for folder in (self.vault / "issues", self.items):
            with self.subTest(folder=folder):
                away = folder.rename(self.vault.parent / "away")
                self.assertIn("cannot be read", self.reason())
                _ = away.rename(folder)
                self.assertEqual(self.reason(), "")

    def test_a_vault_folder_that_cannot_be_read_keeps_each_folder(self) -> None:
        folder = self.vault / "study"
        folder.mkdir()
        mode = folder.stat().st_mode
        folder.chmod(0)
        self.addCleanup(folder.chmod, mode)
        self.assertEqual(self.reason(), f"the notes and the List cannot be read: [Errno 13] Permission denied: '{folder}'")

    def test_a_vault_folder_with_the_name_list_holds_no_list_items(self) -> None:
        note = self.vault / "study/list/L1.md"
        note.parent.mkdir(parents=True)
        _ = note.write_text("---\nid: ")
        self.assertEqual(self.reason(), "")

    def test_a_note_that_moves_away_after_a_read_still_names_the_session(self) -> None:
        note = self.vault / "note.md"
        _ = note.write_text(f"/tmp/claude/session/{SESSION}/shot.png")
        named = f"a note names a path in this folder: {note}"
        self.assertEqual(self.reason(), named)
        _ = note.rename(self.vault.parent / "away.md")
        self.assertEqual(self.reason(), named)

    def test_the_vault_reads_a_linked_file_and_skips_other_links(self) -> None:
        outside = self.vault.parent / "outside"
        outside.mkdir()
        target = outside / "note.md"
        _ = target.write_text(f"/tmp/claude/session/{SESSION}/shot.png")
        (self.vault / "folder").symlink_to(outside)
        (self.vault / "broken").symlink_to(outside / "absent")
        (self.vault / "loop").symlink_to(self.vault / "loop")
        self.assertEqual(self.reason(), "")
        link = self.vault / "link.md"
        link.symlink_to(target)
        self.assertEqual(self.reason(), f"a note names a path in this folder: {link}")

    def test_a_link_in_a_list_folder_keeps_each_folder(self) -> None:
        outside = self.vault.parent / "outside"
        outside.mkdir()
        note = outside / "note.md"
        _ = note.write_text("text")
        link = self.items / "link"
        for target in (note, outside, outside / "absent"):
            with self.subTest(target=target):
                link.symlink_to(target)
                self.assertIn(f"{link}: a List folder holds a link", self.reason())
                link.unlink()
                self.assertEqual(self.reason(), "")

    def test_a_file_that_changes_in_each_read_keeps_each_folder(self) -> None:
        note = self.vault / "note.md"
        _ = note.write_text("text")

        def change(text: bytes) -> set[str]:
            _ = note.write_bytes(text + b" more")
            return set()

        with mock.patch.object(scratch_references, "named_sessions", side_effect=change):
            self.assertIn(f"{note} changed during the read", self.reason())


if __name__ == "__main__":
    _ = unittest.main()

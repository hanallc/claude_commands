#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for the files that name a session folder (List 6245)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override
from unittest import mock

from scripts.lib.git_test_support import commit_repository, fixture_git_environment, make_fixture_repository
from scripts.lib.removal_bwrap_test_support import RemovalSandbox
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint import scratch_references
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import record_store
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.worktree import worktree_records

SESSION = fixture_runtime_id("named-session")
OTHER = fixture_runtime_id("other-session")
KEEPER = fixture_runtime_id("list-keeper")


def configure_reference_repository(sandbox: RemovalSandbox) -> Path:
    """Restrict the console to the private proof repository."""
    config = sandbox.host_path(sandbox.home / "config")
    _ = write_config_fixture(config / "build_targets.conf", "repositories=proof\n")
    settings = config / "build_folders.conf"
    lines = settings.read_text().splitlines(keepends=True)
    _ = settings.write_text("".join(line for line in lines if not line.startswith("main_checkout.")
                                    or line.startswith("main_checkout.proof=")))
    return sandbox.host_path(sandbox.home / "rust/proof")


# The proof runs the sweep from the read-only source tree. Give it private documents.
PRIVATE_DOCS = """
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[0]).parents[2]))
from scripts.lint import scratch_references
from scripts.lint.memory_test_support import write_config_fixture
scratch_references.DOCS = Path.home() / "docs"
"""


def configure_folder_references(sandbox: RemovalSandbox) -> None:
    repo = configure_reference_repository(sandbox)
    env = fixture_git_environment(sandbox.fixture)
    head = commit_repository(repo, "Start", allow_empty=True, env=env)
    _ = subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", head],
                       check=True, timeout=TEST_HANG_GUARD_SECS, env=env)
    home = sandbox.host_path(sandbox.home)
    (home / "docs").mkdir()
    (home / "rust/hanadocs/issues").mkdir(parents=True, exist_ok=True)
    (home / ".local/state/showrunner" / KEEPER / "list").mkdir(parents=True, exist_ok=True)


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
        self.enterContext(mock.patch.dict(os.environ, {
            "SESSION_TEMP_ROOT": str(home / "sessions"), "UNIT_QUEUE_STATE_DIR": str(home / "queues"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude")}))
        _ = self.enterContext(mock.patch.object(worktree_records, "built_repository_words", return_value=()))
        _ = self.enterContext(mock.patch.object(worktree_records, "main_checkout_words", return_value=()))
        self.enterContext(mock.patch.dict(scratch_references.live_files, clear=True))
        self.enterContext(mock.patch.dict(scratch_references.main_trees, clear=True))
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

        target = Path.home() / "sessions/builds" / ("a" * 200) / ("b" * 200) / ("c" * 200) / "target"
        with self.subTest(path=target), mock.patch.object(scratch_references, "BLOCK_BYTES", len(bytes(target)) - 3):
            _ = note.write_text(str(target))
            self.assertIn(str(note), scratch_references.read().path_reason(target))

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

    def test_only_the_tree_on_origin_main_names_folders(self) -> None:
        repo = Path.home() / "repo"
        env = fixture_git_environment(Path.home())
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        make_fixture_repository(repo, "Test", "test@example.invalid")
        _ = self.enterContext(mock.patch.object(worktree_records, "built_repository_words", return_value=("sample",)))
        _ = self.enterContext(mock.patch.object(worktree_records, "main_checkout_for_word", return_value=repo))
        note = repo / "guide.md"
        _ = note.write_text(rf"/{SESSION} behavior\-abc12345")
        root = Path("/sessions.[local]+")
        self.enterContext(mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(root)}))
        with note.open("a") as stream:
            _ = stream.write(f"\n{root}/builds/clone/target\n{str(root).replace('local', r'lo\cal')}/other/file\n")
        head = commit_repository(repo, "Write the guide")
        _ = note.write_text(f"/{OTHER}")
        self.assertIn("refs/remotes/origin/main", self.reason())
        branch = repo / ".git/refs/heads/refs/remotes/origin/main"
        branch.parent.mkdir(parents=True)
        _ = branch.write_text(head + "\n")
        with self.subTest(source="only a local branch"), mock.patch.dict(scratch_references.main_trees, clear=True):
            self.assertIn("refs/remotes/origin/main", self.reason())
        remote = repo / ".git/refs/remotes/origin/main"
        remote.parent.mkdir(parents=True)
        _ = branch.rename(remote)
        with (repo / ".git/config").open("a") as stream:
            _ = stream.write("[color]\n    grep = always\n")
        _ = (repo / ".git/shallow").write_text(head + "\n")
        found = scratch_references.read()
        for name in (SESSION, "behavior-abc12345"):
            with self.subTest(source="colored Git output", name=name):
                self.assertIn("origin/main:guide.md", found.keep_reason(name))
        with self.subTest(source="plain folder"):
            for folder in ("builds", "other"):
                self.assertIn("origin/main:guide.md", found.path_reason(root / folder))
        self.assertEqual(found.keep_reason(OTHER), "")
        _ = (repo / ".git/config").write_text("[broken")
        self.assertIn(str(repo), self.reason())

    def test_live_sources(self) -> None:
        home = Path.home()
        projects = home / ".claude/projects"
        memory = projects / "project/memory"
        unit = home / "sessions/example/unit"
        state = record_store.list_root()
        for path in (unit / "list.json", unit / "tmp/note.md", state / "behavior_checks/session/a",
                     state / "family-moves/session/a"):
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(f"/{OTHER}")
        for owner, folder in (("behavior_checks", "list"), ("family-moves", "archive")):
            excluded = state / owner / folder
            excluded.mkdir()
            _ = (excluded / "note").write_text(f"/{OTHER}")
            with self.subTest(owner=owner), mock.patch.dict(scratch_references.read_files, clear=True):
                self.assertEqual(scratch_references.read().keep_reason(OTHER), "")
        memory.mkdir(parents=True)
        (home / ".claude2").mkdir()
        (home / ".claude2/projects").symlink_to(projects)
        (memory / "broken").symlink_to(home / "absent")
        (memory / "folder").symlink_to(unit)
        target = home / "target"
        (memory / "linked").symlink_to(target)
        for index, path in enumerate((memory / "log.md", state / KEEPER / "session/work/out.txt",
                                      unit / "handoff.md", home / "queues/tasks.json", target)):
            with self.subTest(path=path):
                path.parent.mkdir(parents=True, exist_ok=True)
                name = fixture_runtime_id(f"note-{index}")
                review = f"consultation-{index:08d}"
                _ = path.write_text(f"/{name} {review}")
                found = scratch_references.read()
                self.assertIn(str(path), found.keep_reason(name))
                self.assertIn(str(path), found.keep_reason(review))
                self.assertEqual(found.keep_reason(OTHER), "")

    def test_session_paths(self) -> None:
        root = Path.home() / "sessions"
        note = self.vault / "paths.md"
        _ = note.write_text(
            rf"{root}/{{first,second}}/clone\/target/log. {root}/third: {root}/fourth/ "
            + f"({root}/fifth), {root}/sixth| {root}-old/other {root.parent}/mysessions/other "
            + f"{root}/{{nested,{{a,b}}}}/log {root}/*/target")
        found = scratch_references.read()
        for path in ("first", "second/clone/target", "first/clone/target/log", "third", "fourth", "fifth", "sixth"):
            with self.subTest(path=path):
                self.assertIn(str(note), found.path_reason(root / path))
        for path in ("other", "first/clone/targets", "third/target", "nested", "a", "unknown/target"):
            with self.subTest(path=path):
                self.assertEqual(found.path_reason(root / path), "")

    def test_live_replacements_keep_each_name(self) -> None:
        note = Path.home() / "sessions/example/unit/handoff.md"
        note.parent.mkdir(parents=True)
        _ = note.write_text(f"/{SESSION}")
        parse = scratch_references.named_sessions

        def replace(text: bytes) -> set[str]:
            if text.startswith(b"/"):
                new = note.with_suffix(".new")
                _ = new.write_text(f"/{OTHER} {len(text)}")
                _ = new.replace(note)
            return parse(text)

        with mock.patch.object(scratch_references, "named_sessions", side_effect=replace):
            found = scratch_references.read()
        self.assertFalse(found.fault)
        for name in (SESSION, OTHER):
            self.assertIn(str(note), found.keep_reason(name))

        note.unlink()
        first, second = Path.home() / "first", Path.home() / "second"
        _ = first.write_text("behavior-old_1234")
        _ = second.write_text("behavior-new_1234")
        note.symlink_to(first)

        def relink(text: bytes) -> set[str]:
            if text == b"behavior-old_1234":
                link = note.with_suffix(".new")
                link.symlink_to(second)
                _ = link.replace(note)
            return parse(text)

        with mock.patch.object(scratch_references, "named_sessions", side_effect=relink):
            found = scratch_references.read()
        for name, target in (("behavior-old_1234", first), ("behavior-new_1234", second)):
            self.assertIn(str(target), found.keep_reason(name))

    def test_a_file_that_cannot_be_read_keeps_each_folder(self) -> None:
        queue = Path.home() / "queues"
        _ = queue.write_text("wrong type")
        with self.subTest(source="queue file"):
            self.assertIn(str(queue), self.reason())
        queue.unlink()
        queue.mkdir()
        queue.chmod(0)
        try:
            found = scratch_references.read()
            for name in (SESSION, "behavior-abc12345"):
                self.assertIn(str(queue), found.keep_reason(name))
        finally:
            queue.chmod(0o700)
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

        note = queue / "handoff.md"
        _ = note.write_text("live note")
        parse = scratch_references.named_sessions

        def replace_parent(text: bytes) -> set[str]:
            if text == b"live note":
                _ = queue.rename(queue.with_name("old-queue"))
                _ = queue.write_text("file")
            return parse(text)

        with self.subTest(source="note parent became a file"), mock.patch.object(
                scratch_references, "named_sessions", side_effect=replace_parent):
            self.assertIn(str(note), scratch_references.read().fault)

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

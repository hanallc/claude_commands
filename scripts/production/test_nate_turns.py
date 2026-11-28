"""Test transcript search against native Claude turn records."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.lib import file_lock, transcripts
from scripts.lib.transcript_test_support import compressed_copy
from scripts.production import nate_turns


ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-11-28T12:00:00.000Z"
WORDS = "Keep the build slot."


def typed_turn(content: object = WORDS, **fields: object) -> dict[str, object]:
    return {
        "type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
        "timestamp": STAMP, "message": {"role": "user", "content": content}, **fields,
    }


class NateTurnTests(unittest.TestCase):
    def test_search_keeps_typed_and_queued_turns_and_drops_generated_turns(self) -> None:
        records = [
            typed_turn(),
            typed_turn([{"type": "text", "text": WORDS}, {"type": "text", "text": "Keep its number."}],
                       promptSource="queued"),
            typed_turn(type="assistant"),
            typed_turn(isMeta=True),
            typed_turn(isCompactSummary=True),
            typed_turn(isSidechain=True),
            typed_turn(isSynthetic=True),
            typed_turn(origin={"kind": "peer"}),
            typed_turn("Another Claude session sent a message\n" + WORDS),
            typed_turn(f"<task-notification>{WORDS}</task-notification>"),
            typed_turn(f"<system-reminder>{WORDS}</system-reminder>"),
            typed_turn(f'<pasted_content id="1">{WORDS}</pasted_content>'),
            typed_turn(pastedContents={"1": {"text": WORDS}}),
            typed_turn([{"type": "tool_result", "content": WORDS}]),
            typed_turn("[Request interrupted by user]"),
            typed_turn("[Request interrupted by user for tool use]"),
            typed_turn(timestamp="2026-11-28T12:00:00"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session.jsonl"
            _ = path.write_text("".join(json.dumps(row) + "\n" for row in records) + '{"turnOrigin":"human"\n')
            turns = nate_turns.read_transcript_turns(path)
            self.assertEqual([(row.line, row.words.text) for row in turns],
                             [(1, WORDS), (2, f"{WORDS}\nKeep its number.")])
            self.assertEqual([row.path for row in turns], [path, path])
            self.assertEqual([row.words.time.isoformat() for row in turns], ["2026-11-28T12:00:00+00:00"] * 2)

    def test_cold_and_warm_search_return_the_same_rows(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            projects = home / ".claude/projects/project"
            projects.mkdir(parents=True)
            (home / ".claude2").symlink_to(home / ".claude", target_is_directory=True)
            plain = projects / "plain.jsonl"
            archived = projects / "archived.jsonl"
            for path in (plain, archived):
                _ = path.write_text("\n".join(map(json.dumps, [typed_turn("Skip this."), typed_turn()])) + "\n")
            archive = compressed_copy(archived)
            other_checkout = home / "other"
            (other_checkout / "scripts/lib").mkdir(parents=True)
            (other_checkout / "scripts/lib/py").touch()
            command = [str(ROOT / "scripts/lib/py"), str(ROOT / "scripts/production/nate_turns.py"), "--", "BUILD SLOT"]
            env = {**os.environ, "HOME": str(home), "CLAUDE_CONFIG_DIR": "",
                   "SHOWRUNNER_STATE_DIR": str(home / "state")}

            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(subprocess.check_output, command, cwd=other_checkout, env=env,
                                        text=True, timeout=10)
                second = subprocess.check_output(command, cwd=other_checkout, env=env, text=True, timeout=10)
                cold = first.result()
            self.assertFalse((home / "state").exists())
            _ = subprocess.run([str(ROOT / "scripts/lib/py"), "-c",
                                "from scripts.production.nate_turns import refresh_index; refresh_index()"],
                               cwd=ROOT, env=env, check=True, timeout=10)
            warm = subprocess.check_output(command, cwd=other_checkout, env=env, text=True, timeout=10)
            self.assertEqual(cold, second)
            self.assertEqual(cold, warm)
            self.assertEqual([json.loads(line) for line in cold.splitlines()], [
                {"path": str(path), "line": 2, "timestamp": "2026-11-28T12:00:00+00:00", "text": WORDS}
                for path in (archive, plain)
            ])


class NateTurnIndexTests(unittest.TestCase):
    def fixture(self) -> tuple[Path, Path]:
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        projects = home / ".claude/projects/project"
        projects.mkdir(parents=True)
        state = home / "state"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": "", "SHOWRUNNER_STATE_DIR": str(state),
        })))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=home))
        return projects, state / "nate-turns.json"

    def search(self) -> list[nate_turns.NateTurn]:
        return nate_turns.find_turns(re.compile("build slot", re.IGNORECASE))

    def test_read_only_search_leaves_state_files_unchanged(self) -> None:
        projects, index = self.fixture()
        paths = [projects / "first.jsonl", projects / "second.jsonl"]
        for path in paths:
            _ = path.write_text(json.dumps(typed_turn()) + "\n")
        index.parent.mkdir()
        _ = index.write_text("corrupt")
        index.chmod(0o400)
        index.parent.chmod(0o500)
        try:
            self.assertEqual([turn.path for turn in self.search()], paths)
            self.assertEqual(list(index.parent.iterdir()), [index])
            self.assertEqual(index.read_text(), "corrupt")
        finally:
            index.parent.chmod(0o700)

    def test_search_returns_while_another_process_holds_the_writer_lock(self) -> None:
        projects, index = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        index.parent.mkdir()
        with file_lock.exclusive(index.with_suffix(".lock")):
            command = [str(ROOT / "scripts/lib/py"), str(ROOT / "scripts/production/nate_turns.py"), "--", "build slot"]
            env = {**os.environ, "HOME": str(projects.parents[2])}
            output = subprocess.check_output(command, env=env, text=True, timeout=8)
            self.assertIn(str(path), output)
            self.assertFalse(index.exists())

    def test_search_excludes_a_symlink_outside_the_project_roots(self) -> None:
        projects, _ = self.fixture()
        outside = projects.parents[2] / "outside.jsonl"
        _ = outside.write_text(json.dumps(typed_turn()) + "\n")
        (projects / "alias.jsonl").symlink_to(outside)
        self.assertEqual(self.search(), [])

    def test_search_finds_a_transcript_archived_during_discovery(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        archive = path.with_suffix(".jsonl.zst")
        glob = Path.glob

        def replace_after_scan(root: Path, pattern: str) -> list[Path]:
            found = list(glob(root, pattern))
            if root == projects.parent and path.exists():
                self.assertEqual(compressed_copy(path), archive)
            return found

        with mock.patch.object(Path, "glob", autospec=True, side_effect=replace_after_scan):
            self.assertEqual([turn.path for turn in self.search()], [archive])

    def test_search_skips_files_removed_after_stat(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        stat = Path.stat

        def remove_after_stat(file: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            status = stat(file, follow_symlinks=follow_symlinks)
            if file == path:
                path.unlink()
            return status

        for warm in (False, True):
            with self.subTest(warm=warm):
                _ = path.write_text(json.dumps(typed_turn()) + "\n")
                if warm:
                    nate_turns.refresh_index()
                    self.assertEqual([turn.path for turn in self.search()], [path])
                with mock.patch.object(Path, "stat", autospec=True, side_effect=remove_after_stat):
                    self.assertEqual(self.search(), [])

    def test_search_finds_escaped_turn_origin(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        row = json.dumps(typed_turn())
        _ = path.write_text(row.replace('"turnOrigin"', r'"\u0074urnOrigin"') + "\n"
                            + row.replace('"human"', r'"\u0068uman"') + "\n")
        self.assertEqual([turn.line for turn in self.search()], [1, 2])

    def test_warm_search_does_not_read_an_unchanged_transcript(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        cold = self.search()
        nate_turns.refresh_index()
        self.assertEqual([turn.path for turn in cold], [path])
        with mock.patch.object(transcripts, "transcript_source_lines", side_effect=AssertionError("Read on warm search")):
            self.assertEqual(self.search(), cold)

    def test_search_reads_changed_and_new_transcripts(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        new = projects / "second.jsonl"
        _ = path.write_text(json.dumps(typed_turn("Skip this.")) + "\n")
        nate_turns.refresh_index()
        self.assertEqual(self.search(), [])
        previous = path.stat()
        _ = path.write_text(json.dumps(typed_turn("build slot")) + "\n")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        self.assertEqual(path.stat().st_size, previous.st_size)
        self.assertEqual([turn.path for turn in self.search()], [path])
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        self.assertEqual([turn.words.text for turn in self.search()], [WORDS])
        nate_turns.refresh_index()
        _ = new.write_text(json.dumps(typed_turn()) + "\n")
        with mock.patch.object(transcripts, "transcript_source_lines", wraps=transcripts.transcript_source_lines) as read:
            self.assertEqual([turn.path for turn in self.search()], [path, new])
        read.assert_called_once_with(new)

    def test_search_removes_rows_for_a_deleted_transcript(self) -> None:
        projects, index = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        nate_turns.refresh_index()
        self.assertEqual([turn.path for turn in self.search()], [path])
        path.unlink()
        self.assertEqual(self.search(), [])
        nate_turns.refresh_index()
        self.assertNotIn(str(path), index.read_text())

    def test_search_rebuilds_a_corrupt_or_old_index(self) -> None:
        projects, index = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        cold = self.search()
        nate_turns.refresh_index()
        for invalid in ('{"version":', '{"version":1,"transcripts":{}}', '{"version":2,"transcripts":{"bad":[]}}'):
            with self.subTest(invalid=invalid):
                _ = index.write_text(invalid)
                self.assertEqual(self.search(), cold)
                self.assertEqual(index.read_text(), invalid)
                nate_turns.refresh_index()
                self.assertIn(str(path), index.read_text())
                with mock.patch.object(transcripts, "transcript_source_lines",
                                       side_effect=AssertionError("Read after index repair")):
                    self.assertEqual(self.search(), cold)

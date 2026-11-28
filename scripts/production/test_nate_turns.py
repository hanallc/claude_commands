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

from scripts.lib import transcripts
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

    def test_warm_search_does_not_read_an_unchanged_transcript(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        cold = self.search()
        self.assertEqual([turn.path for turn in cold], [path])
        with mock.patch.object(transcripts, "transcript_lines", side_effect=AssertionError("Read on warm search")):
            self.assertEqual(self.search(), cold)

    def test_search_reads_changed_and_new_transcripts(self) -> None:
        projects, _ = self.fixture()
        path = projects / "first.jsonl"
        new = projects / "second.jsonl"
        _ = path.write_text(json.dumps(typed_turn("Skip this.")) + "\n")
        self.assertEqual(self.search(), [])
        previous = path.stat()
        _ = path.write_text(json.dumps(typed_turn("build slot")) + "\n")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        self.assertEqual(path.stat().st_size, previous.st_size)
        self.assertEqual([turn.path for turn in self.search()], [path])
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        self.assertEqual([turn.words.text for turn in self.search()], [WORDS])
        _ = new.write_text(json.dumps(typed_turn()) + "\n")
        with mock.patch.object(transcripts, "transcript_lines", wraps=transcripts.transcript_lines) as read:
            self.assertEqual([turn.path for turn in self.search()], [path, new])
        read.assert_called_once_with(new)

    def test_search_removes_rows_for_a_deleted_transcript(self) -> None:
        projects, index = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        self.assertEqual([turn.path for turn in self.search()], [path])
        path.unlink()
        self.assertEqual(self.search(), [])
        self.assertNotIn(str(path), index.read_text())

    def test_search_rebuilds_a_corrupt_or_old_index(self) -> None:
        projects, index = self.fixture()
        path = projects / "first.jsonl"
        _ = path.write_text(json.dumps(typed_turn()) + "\n")
        cold = self.search()
        for invalid in ('{"version":', '{"version":0,"transcripts":{}}', '{"version":1,"transcripts":{"bad":[]}}'):
            with self.subTest(invalid=invalid):
                _ = index.write_text(invalid)
                self.assertEqual(self.search(), cold)
                self.assertIn(str(path), index.read_text())
                with mock.patch.object(transcripts, "transcript_lines",
                                       side_effect=AssertionError("Read after index repair")):
                    self.assertEqual(self.search(), cold)

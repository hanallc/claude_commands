"""Tests for the queued and imported lines of the prompt record (List 923)."""
from __future__ import annotations

import fcntl
import json
import os
import pwd
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, cast, override
from unittest.mock import patch

from scripts.hooks import conversation_pause, prompt_steps
from scripts.lib import prompt_ledger, script_prompts
from scripts.production import behavior_request, prompt_record

NOW = datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
DELIVERED = NOW + timedelta(minutes=2)


def typed_row(text: str, moment: datetime) -> dict[str, object]:
    return {"type": "user", "origin": {"kind": "human"}, "turnOrigin": "human", "promptSource": "typed",
            "timestamp": moment.isoformat(), "message": {"role": "user", "content": text}}


def queued_row(text: str, moment: datetime, command_id: str) -> dict[str, object]:
    return {"type": "attachment", "isSidechain": False, "timestamp": moment.isoformat(),
            "attachment": {"type": "queued_command", "prompt": text, "source_uuid": command_id, "commandMode": "prompt",
                           "origin": {"kind": "human"}, "timestamp": moment.isoformat(), "humanTurn": True}}


def absorbed_row(command_id: str, moment: datetime = DELIVERED) -> dict[str, object]:
    return {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn",
            "commandUuid": command_id, "timestamp": moment.isoformat()}


def tool_row(text: str) -> dict[str, object]:
    return {"type": "user", "toolUseResult": text, "message": {"role": "user", "content": text}}


class PromptRecordTests(unittest.TestCase):
    home: Path = Path()
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="prompt-record-")))
        self.home = root / "home"
        self.folder = root / "ledger"
        config = root / "config"
        config.mkdir()
        _ = (config / "prompt_ledger.conf").write_text(
            f"# text: nonempty path\ndirectory={self.folder}\n# whole: 1..120\nmatch_seconds=10\n")
        self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "CONVERSATION_PAUSE_STATE_DIR": str(root / "pause"),
            "NOTIFIER_STATE_DIR": str(root / "notifier"), "CLAUDE_CODE_SESSION_ID": "", "HERDR_PANE_ID": "",
            "CLAUDE_PROBE_SESSION": "",
        }))
        _ = self.enterContext(patch.object(prompt_ledger, "start_daily_check"))
        _ = self.enterContext(patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))))

    def session(self, name: str, *rows: dict[str, object], account: str = ".claude3") -> Path:
        path = self.home / account / "projects" / "-fixture" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            _ = stream.write("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def lines(self) -> list[dict[str, str]]:
        return [cast(dict[str, str], json.loads(text)) for path in prompt_ledger.month_files(self.folder)
                for text in path.read_text().splitlines()]

    def sources(self) -> list[tuple[str, str, str]]:
        """The lines of the transcript readers, without the typed lines of the prompt hook."""
        return [(line["session_id"], line["prompt_sha256"], line["source"]) for line in self.lines()
                if line["source"] != "typed"]

    def submit(self, path: Path, text: str, pane: str) -> None:
        """Run the prompt hook steps of the session in the pane for one submitted prompt."""
        with patch.dict(os.environ, {"HERDR_PANE_ID": pane, "CLAUDE_CODE_SESSION_ID": path.stem}):
            source = conversation_pause.prompt_source(text, frozenset, tuple)
            prompt_steps.record_arrival(prompt_steps.SubmittedPrompt(path.stem, text, source, str(path)))

    def quotes(self, path: Path) -> list[str]:
        return [words.text for words in behavior_request.transcript_words(path)]

    def test_the_import_adds_the_prompts_of_the_last_days_once(self) -> None:
        old = NOW - timedelta(days=8)
        first = self.session("s1", typed_row("old words", old), typed_row("go for it", NOW - timedelta(days=2)),
                             tool_row("go for it"), queued_row("queued words", NOW - timedelta(hours=1), "queued"),
                             absorbed_row("queued"), queued_row("undelivered words", NOW - timedelta(minutes=6), "undelivered"))
        second = self.session("s2", typed_row("other words", NOW - timedelta(minutes=5)), account=".claude")
        stale = self.session("s3", typed_row("stale words", old))
        os.utime(stale, (old.timestamp(), old.timestamp()))
        self.assertEqual(prompt_record.import_recent(NOW), 3)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("go for it"), "imported"),
                                          ("s1", prompt_ledger.digest("queued words"), "imported"),
                                          ("s2", prompt_ledger.digest("other words"), "imported")])
        self.assertTrue(all(line["imported_at"] == "2026-11-30T20:00:00.000+00:00" for line in self.lines()))
        self.assertEqual(prompt_ledger.chain(self.folder)[0], [])
        state = cast(object, json.loads((self.folder / prompt_record.STATE_NAME).read_text()))
        self.assertEqual(state, {"start": NOW.isoformat(), "offsets": {
            "s1": first.stat().st_size, "s2": second.stat().st_size, "s3": stale.stat().st_size}, "queues": {
            "s1": {"oldest_attachment": first.read_bytes().rindex(b'{"type": "attachment"'),
                   "removes_without_attachment": []},
            "s2": {"removes_without_attachment": []},
        }})
        index = prompt_ledger.Index.current()
        self.assertTrue(index.has("s1", "go for it", NOW - timedelta(days=2)))
        self.assertFalse(index.has("s1", "old words", old))
        _ = self.session("s1", typed_row("new words", NOW))
        self.assertEqual(prompt_record.import_recent(NOW + timedelta(days=1)), 0)
        self.assertEqual(len(self.lines()), 3)

    def test_a_running_import_keeps_a_second_one_out(self) -> None:
        _ = self.session("s1", typed_row("go for it", NOW))
        self.folder.mkdir(parents=True)
        with (self.folder / prompt_record.IMPORT_LOCK_NAME).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(prompt_record.import_recent(NOW), 0)
        self.assertEqual(self.lines(), [])
        self.assertFalse((self.folder / prompt_record.STATE_NAME).exists())

    def test_a_quote_check_during_the_import_waits_and_counts_the_quote(self) -> None:
        path = self.session("s1", typed_row("go for it", NOW - timedelta(minutes=5)))
        self.folder.mkdir(parents=True)
        counted: list[list[str]] = []
        check = threading.Thread(target=lambda: counted.append(
            [words.text for words in behavior_request.transcript_words(path)]))
        with (self.folder / prompt_record.IMPORT_LOCK_NAME).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            check.start()
            check.join(0.5)
            self.assertTrue(check.is_alive(), "the check waits while the import runs")
            run_import = cast(Callable[[Path, datetime, int], int], getattr(prompt_record, "_import"))
            self.assertEqual(run_import(self.folder, NOW, prompt_record.IMPORT_DAYS), 1)
        check.join(10)
        self.assertFalse(check.is_alive())
        self.assertEqual(counted, [["go for it"]])

    def test_a_quote_check_with_no_import_does_not_wait(self) -> None:
        path = self.session("s1", typed_row("go for it", NOW - timedelta(minutes=5)))
        self.assertEqual(list(behavior_request.transcript_words(path)), [])

    def test_queued_words_are_recorded_from_the_offset_once(self) -> None:
        path = self.session("s1", queued_row("before the import", NOW - timedelta(hours=1), "before"),
                            absorbed_row("before"))
        record_queued = prompt_record.record_queued
        record_queued(path)
        self.assertEqual(self.lines(), [], "before the import the record has no start")
        _ = prompt_record.import_recent(NOW)
        # A queued row written after the read can carry a time before the start; it is new all the same.
        _ = self.session("s1", tool_row("tool output"),
                         queued_row("hold the fixture", NOW - timedelta(seconds=30), "hold"),
                         {"type": "queue-operation", "operation": "enqueue", "commandUuid": "hold",
                          "timestamp": NOW.isoformat()})
        prompt_ledger.append("s1", "hold the fixture", NOW)
        record_queued(path)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("before the import"), "imported")])
        _ = self.session("s1", absorbed_row("hold"))
        partial = json.dumps(queued_row("half written", NOW, "partial"))
        prompt_ledger.append("s1", "half written", NOW)
        with path.open("a") as stream:
            _ = stream.write(partial[:40])
        record_queued(path)
        record_queued(path)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("before the import"), "imported"),
                                          ("s1", prompt_ledger.digest("hold the fixture"), "queued")])
        with path.open("a") as stream:
            _ = stream.write(partial[40:] + "\n")
        _ = self.session("s1", absorbed_row("partial"))
        record_queued(path)
        self.assertEqual(self.sources()[-1], ("s1", prompt_ledger.digest("half written"), "queued"))
        self.assertEqual(len(self.sources()), 3)
        self.assertEqual(prompt_ledger.chain(self.folder)[0], [])

        moment = NOW + timedelta(minutes=1)
        pasted = "<pasted_content>\nHide the queued row.\n</pasted_content>"
        mixed = f"Keep the queued row.\n{pasted}"
        _ = self.session("s1", queued_row(pasted, moment, "paste"), absorbed_row("paste"),
                         queued_row(mixed, moment, "mixed"), absorbed_row("mixed"))
        prompt_ledger.append("s1", mixed, moment + timedelta(seconds=30))
        record_queued(path)
        self.assertEqual(len(self.sources()), 4)
        self.assertEqual(self.sources()[-1], ("s1", prompt_ledger.digest(mixed), "queued"))
        self.assertEqual(behavior_request.verified_dates(path, {"Keep the queued row.", "Hide the queued row."}),
                         {"Keep the queued row.": moment.date()})

    def test_a_session_new_to_the_record_keeps_its_rows_before_the_start_out(self) -> None:
        _ = prompt_record.import_recent(NOW)
        path = self.session("s9", queued_row("forged before", NOW - timedelta(minutes=1), "before"),
                            absorbed_row("before"), queued_row("typed after", NOW + timedelta(minutes=1), "after"),
                            absorbed_row("after"))
        prompt_ledger.append("s9", "typed after", NOW + timedelta(minutes=1))
        prompt_record.record_queued(path)
        self.assertEqual(self.sources(), [("s9", prompt_ledger.digest("typed after"), "queued")])

    def test_delivery_reads_only_from_the_oldest_open_attachment(self) -> None:
        path = self.session("s1")
        history = (json.dumps(tool_row("x" * 1024)) + "\n").encode() * 8192
        _ = path.write_bytes(history)
        _ = self.session("s1", queued_row("Keep the fixture.", NOW, "oldest"))
        attachment_bytes = path.stat().st_size - len(history)
        self.assertEqual(prompt_record.import_recent(NOW), 0)
        prompt_ledger.append("s1", "Keep the fixture.", NOW)
        offset = path.stat().st_size
        _ = self.session("s1", absorbed_row("oldest"))
        remove_bytes = path.stat().st_size - offset

        read_start: list[int] = []
        bytes_read = 0
        complete_lines = cast(Callable[[BinaryIO, int], Iterator[bytes]], getattr(prompt_record, "_complete_lines"))

        def count_lines(stream: BinaryIO, end: int) -> Iterator[bytes]:
            nonlocal bytes_read
            read_start.append(stream.tell())
            for line in complete_lines(stream, end):
                bytes_read += len(line)
                yield line

        with patch.object(prompt_record, "_complete_lines", side_effect=count_lines):
            prompt_record.record_queued(path)
        self.assertEqual(read_start, [offset, len(history)])
        self.assertEqual(bytes_read, attachment_bytes + 2 * remove_bytes)
        self.assertLess(bytes_read, 1024)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("Keep the fixture."), "queued")])

    def test_old_state_keeps_a_remove_written_before_its_attachment(self) -> None:
        path = self.session("s1", absorbed_row("early"))
        self.folder.mkdir()
        _ = (self.folder / prompt_record.STATE_NAME).write_text(json.dumps({
            "start": NOW.isoformat(), "offsets": {"s1": path.stat().st_size},
        }))
        _ = self.session("s1", absorbed_row("later"))
        prompt_record.record_queued(path)
        # The checkpoint keeps no delivery time, and a slow prompt hook writes later than the match seconds.
        for text in ("Keep both prompts.", "Keep this prompt too."):
            prompt_ledger.append("s1", text, NOW + timedelta(seconds=30))
        _ = self.session("s1", queued_row("Keep both prompts.", NOW, "early"),
                         queued_row("Keep this prompt too.", NOW, "later"))
        prompt_record.record_queued(path)
        prompt_record.record_queued(path)
        self.assertEqual(self.sources(), [
            ("s1", prompt_ledger.digest("Keep both prompts."), "queued"),
            ("s1", prompt_ledger.digest("Keep this prompt too."), "queued"),
        ])

    def test_only_a_session_file_in_an_account_is_read(self) -> None:
        _ = prompt_record.import_recent(NOW)
        outside = self.home / "elsewhere" / "s1.jsonl"
        outside.parent.mkdir(parents=True)
        _ = outside.write_text("".join(json.dumps(row) + "\n" for row in (
            queued_row("hold it", NOW + timedelta(minutes=1), "hold"), absorbed_row("hold"))))
        prompt_record.record_queued(outside)
        self.assertEqual(self.lines(), [])

    def test_queued_words_are_recorded_only_from_the_session_transcript(self) -> None:
        _ = prompt_record.import_recent(NOW)
        path = self.session("s1", queued_row("hold it", NOW + timedelta(minutes=1), "hold"), absorbed_row("hold"))
        prompt_ledger.append("s1", "hold it", NOW + timedelta(minutes=1))
        for session in ("s2", "s1"):
            self.assertEqual(prompt_record.main(["queued", session, str(path)]), 0)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("hold it"), "queued")])

    def test_delegated_words_typed_into_a_busy_session_are_no_quote(self) -> None:
        _ = prompt_record.import_recent(NOW)
        path = self.session("s1")
        words = "go: resume the fixture"
        moment = datetime.now(UTC) - timedelta(seconds=1)
        script_prompts.record("w0:p2", words)
        self.submit(path, words, "w0:p2")
        _ = self.session("s1", queued_row(words, moment, "delegated"), absorbed_row("delegated", datetime.now(UTC)))
        prompt_record.record_queued(path)
        self.assertEqual({line["source"] for line in self.lines()}, {"script"})
        self.assertEqual(self.quotes(path), [])
        self.assertEqual(prompt_ledger.chain(self.folder)[0], [])

    def test_a_queued_prompt_that_nate_typed_keeps_its_mark(self) -> None:
        _ = prompt_record.import_recent(NOW)
        path = self.session("s1")
        words = "go: resume the fixture"
        moment = datetime.now(UTC) - timedelta(seconds=1)
        self.submit(path, words, "w0:p2")
        _ = self.session("s1", queued_row(words, moment, "typed"), absorbed_row("typed", datetime.now(UTC)))
        prompt_record.record_queued(path)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest(words), "queued")])
        self.assertEqual(self.quotes(path), [words])

    def test_a_queued_prompt_without_proof_of_its_source_is_no_quote(self) -> None:
        _ = prompt_record.import_recent(NOW)
        moment = NOW + timedelta(minutes=1)
        path = self.session("s1", queued_row("go", moment, "unknown"), absorbed_row("unknown"))
        # The same words that nate types before or after the delivery prove nothing about it.
        for typed_at in (moment - timedelta(minutes=1), moment + timedelta(minutes=2)):
            prompt_ledger.append("s1", "go", typed_at)
        prompt_record.record_queued(path)
        self.assertEqual(self.sources(), [("s1", prompt_ledger.digest("go"), "unproved")])
        self.assertEqual(self.quotes(path), [])

    def test_equal_words_from_a_script_and_from_nate_keep_their_own_source(self) -> None:
        _ = prompt_record.import_recent(NOW)
        path = self.session("s1")
        first, second, delivered = (NOW + timedelta(minutes=minutes) for minutes in (1, 2, 3))
        with prompt_ledger.writing(self.folder) as write:
            write(prompt_ledger.Entry("s1", "go", first, "script"))
            write(prompt_ledger.Entry("s1", "go", second, "typed"))
        _ = self.session("s1", queued_row("go", first, "script"), absorbed_row("script", delivered),
                         queued_row("go", second, "nate"), absorbed_row("nate", delivered))
        prompt_record.record_queued(path)
        self.assertEqual([line["source"] for line in self.lines()], ["script", "typed", "script", "queued"])

    def test_a_reader_in_another_session_before_the_stop_hook_gives_the_same_source(self) -> None:
        _ = prompt_record.import_recent(NOW)
        moment = datetime.now(UTC) - timedelta(minutes=2)
        path = self.session("s1")
        script_prompts.record("w0:p2", "go: delegated")
        self.submit(path, "go: delegated", "w0:p2")
        # A slow prompt hook writes its line later than the match seconds, so the reader needs the queued line.
        prompt_ledger.append("s1", "go: typed", moment + timedelta(seconds=30))
        _ = self.session("s1", queued_row("go: delegated", moment, "delegated"), queued_row("go: typed", moment, "typed"),
                         absorbed_row("delegated", datetime.now(UTC)), absorbed_row("typed", datetime.now(UTC)))
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p9", "CLAUDE_CODE_SESSION_ID": "s2"}):
            self.assertEqual(self.quotes(path), ["go: typed"])
        before = self.lines()
        prompt_record.record_queued(path)
        self.assertEqual(self.lines(), before)
        self.assertEqual(self.sources()[-2:], [("s1", prompt_ledger.digest("go: delegated"), "script"),
                                               ("s1", prompt_ledger.digest("go: typed"), "queued")])

    def test_the_stop_hook_starts_the_queued_read_in_its_own_process(self) -> None:
        hook = import_module("scripts.hooks.stop-conversation-pause")
        record = cast(Callable[[str, str], None], getattr(hook, "_record_queued"))
        with patch.object(subprocess, "Popen") as popen:
            record("s1", "")
            popen.assert_not_called()
            record("s1", "/fixture/s1.jsonl")
        command = cast(list[str], popen.call_args.args[0])
        self.assertEqual(Path(command[1]).resolve(), Path(prompt_record.__file__).resolve())
        self.assertEqual(command[2:], ["queued", "s1", "/fixture/s1.jsonl"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


if __name__ == "__main__":
    _ = unittest.main()

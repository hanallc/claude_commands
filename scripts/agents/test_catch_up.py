"""The catch-up reader prints the last blocks of a saved conversation of either family."""
from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.agents import catch_up
from scripts.lib import transcripts

CODEX_ID = "01a18dbb-0000-7000-8000-00000000c0de"
CLAUDE_ID = "c27e8199-0000-4000-8000-0000000c1a0d"


def codex_item(minute: int, payload: dict[str, object], kind: str = "response_item") -> dict[str, object]:
    return {"timestamp": f"2026-11-13T21:{minute:02d}:00.000Z", "type": kind, "payload": payload}


def codex_message(minute: int, role: str, text: str) -> dict[str, object]:
    part = "output_text" if role == "assistant" else "input_text"
    return codex_item(minute, {"type": "message", "role": role, "content": [{"type": part, "text": text}]})


def claude_record(minute: int, kind: str, content: object, **fields: object) -> dict[str, object]:
    return {"timestamp": f"2026-11-13T22:{minute:02d}:00.000Z", "type": kind,
            "message": {"role": kind, "content": content}, **fields}


CODEX_RECORDS: list[dict[str, object]] = [
    codex_message(1, "user", "Track item 35."),
    codex_item(2, {"replacement_history": [{"type": "compaction", "encrypted_content": "sealed"}]}, "compacted"),
    codex_message(3, "developer", "Hidden instructions."),
    codex_item(4, {"type": "reasoning", "encrypted_content": "sealed"}),
    codex_message(5, "assistant", "I will read the list."),
    codex_item(6, {"type": "custom_tool_call", "name": "exec", "input": "cat\n  current.md"}),
    codex_item(7, {"type": "custom_tool_call_output", "output": [{"type": "input_text", "text": "next-item-number: 92"}]}),
    codex_item(8, {"type": "function_call", "name": "wait", "arguments": '{"cell_id":"382"}'}),
    codex_item(9, {"type": "function_call_output", "output": "Script completed"}),
    codex_item(10, {"type": "token_count"}, "event_msg"),
    codex_message(11, "assistant", "Item 35 stays open."),
]

CLAUDE_RECORDS: list[dict[str, object]] = [
    claude_record(1, "user", "This session is being continued.", isCompactSummary=True),
    claude_record(2, "user", [{"type": "text", "text": "Continue the transfer."}]),
    claude_record(3, "user", "Skill text.", isMeta=True),
    claude_record(4, "assistant", [{"type": "thinking", "thinking": "private"},
                                   {"type": "text", "text": "I will read the row."},
                                   {"type": "tool_use", "name": "Bash", "input": {"command": "staff.py show"}}]),
    claude_record(5, "user", [{"type": "tool_result", "content": [{"type": "text", "text": "morty row"}]}]),
    claude_record(6, "assistant", [{"type": "text", "text": "A helper answer."}], isSidechain=True),
    {"timestamp": "2026-11-13T22:07:00.000Z", "type": "system", "subtype": "compact_boundary"},
    claude_record(8, "assistant", [{"type": "text", "text": "The row is correct."}]),
]


class CatchUpTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.home: Path = Path()
        self.codex: Path = Path()
        self.claude: Path = Path()

    @override
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        environment = {key: value for key, value in os.environ.items() if key not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")}
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(
            os.environ, {**environment, "HOME": str(self.home), "USER_ZONE": "UTC", "CONF_DIR": str(self.home / "config")},
            clear=True)))
        (self.home / "config").mkdir()
        self.write_config(150)
        self.codex = self.write(".codex/sessions/2026/11/13", f"rollout-2026-11-13T12-00-00-{CODEX_ID}.jsonl", CODEX_RECORDS)
        self.claude = self.write(".claude5/projects/-home-fixture", f"{CLAUDE_ID}.jsonl", CLAUDE_RECORDS)

    def write_config(self, blocks: int) -> None:
        _ = (self.home / "config/catch_up.conf").write_text(
            "".join(f"# whole: 1..1073741824\n{key}={value}\n" for key, value in
                    (("blocks", blocks), ("message_chars", 4000), ("tool_chars", 200), ("window_bytes", 8388608)))
            + "# whole: 0..\nnear_minutes=8\n",
            encoding="utf-8")

    def write(self, folder: str, name: str, records: list[dict[str, object]]) -> Path:
        path = self.home / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("".join(json.dumps(record) + "\n" for record in records) + "not json\n")
        return path

    def labels(self, path: Path, count: int = 50, window: int = 8388608) -> list[tuple[str, str]]:
        return [(block.label, block.text) for block in catch_up.last_blocks(path, count, window)]

    def since_compaction_output(self, native_id: str, *options: str) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(catch_up.main([native_id, "--since-compaction", *options]), 0)
        return output.getvalue()

    def test_since_compaction_starts_at_the_latest_claude_summary(self) -> None:
        self.write_config(2)
        boundary: dict[str, object] = {"type": "system", "subtype": "compact_boundary"}
        first = [boundary, *CLAUDE_RECORDS[:6]]
        second: list[dict[str, object]] = [
            boundary, {"type": "attachment"},
            claude_record(9, "user", "Second summary.", isCompactSummary=True),
            claude_record(10, "user", "Continue from the summary."),
            claude_record(11, "assistant", [{"type": "text", "text": "The transfer is complete."}]),
        ]
        path = self.write(str(self.claude.parent), self.claude.name, first)
        self.assertTrue(self.since_compaction_output(f"session:{CLAUDE_ID}").startswith(
            f"{path.resolve()}: 5 blocks, times in UTC\n"
            + "\n[11-13 22:01:00] compaction summary\nThis session is being continued.\n"))

        _ = self.write(str(self.claude.parent), self.claude.name, [*first, *second])
        self.assertEqual(self.since_compaction_output(f"session:{CLAUDE_ID}"),
                         f"{path.resolve()}: 3 blocks, times in UTC\n"
                         + "\n[11-13 22:09:00] compaction summary\nSecond summary.\n"
                         + "\n[11-13 22:10:00] user\nContinue from the summary.\n"
                         + "\n[11-13 22:11:00] assistant\nThe transfer is complete.\n")

    def test_since_compaction_respects_a_claude_boundary_without_a_summary(self) -> None:
        self.write_config(1)
        self.assertEqual(self.since_compaction_output(f"session:{CLAUDE_ID}"),
                         f"{self.claude.resolve()}: 1 blocks, times in UTC\n"
                         + "\n[11-13 22:08:00] assistant\nThe row is correct.\n")

    def test_since_compaction_doubles_the_window_and_skips_a_partial_line(self) -> None:
        before, compaction, partial, after = (
            (json.dumps(record) + "\n").encode() for record in (
                codex_message(1, "user", "x" * 4000),
                codex_item(2, {}, "compacted"),
                codex_item(3, {}, "compacted"),
                codex_message(4, "assistant", "The task is complete."),
            )
        )
        data = before + compaction + b"invalid " + partial + after
        window = len(partial) + len(after)
        with (
            io.BytesIO(data) as stream,
            mock.patch.object(transcripts, "open_transcript", return_value=nullcontext(stream)),
            mock.patch.object(stream, "seek", wraps=stream.seek) as seek,
            mock.patch.object(catch_up, "record_blocks", wraps=catch_up.record_blocks) as record_blocks,
        ):
            blocks = catch_up.blocks_since_compaction(self.codex, 1, window)
        seek.assert_any_call(len(data) - window - 1)
        seek.assert_any_call(len(data) - 2 * window - 1)
        self.assertEqual(record_blocks.call_args_list,
                         [mock.call(compaction), mock.call(b"invalid " + partial), mock.call(after)])
        self.assertEqual([(block.label, block.at, block.text) for block in blocks], [
            ("compaction", "2026-11-13T21:02:00.000Z", "The Codex summary is encrypted."),
            ("assistant", "2026-11-13T21:04:00.000Z", "The task is complete."),
        ])

    def test_window_keeps_a_compaction_at_its_exact_start(self) -> None:
        before, compaction, after = (
            (json.dumps(record) + "\n").encode() for record in (
                codex_message(1, "user", "Earlier turn."),
                codex_item(2, {}, "compacted"),
                codex_message(3, "assistant", "Later turn."),
            )
        )
        window = len(compaction) + len(after)
        with (
            io.BytesIO(before + compaction + after) as stream,
            mock.patch.object(transcripts, "open_transcript", return_value=nullcontext(stream)),
            mock.patch.object(stream, "seek", wraps=stream.seek) as seek,
        ):
            blocks = catch_up.blocks_since_compaction(self.codex, 2, window)
            self.assertEqual([block.label for block in blocks], ["compaction", "assistant"])
            self.assertEqual(seek.call_args_list, [mock.call(0, 2), mock.call(len(before) - 1), mock.call(len(before))])
            seek.reset_mock()

            self.assertEqual(catch_up.last_blocks(self.codex, 2, window), blocks)
            self.assertEqual(seek.call_args_list, [mock.call(0, 2), mock.call(len(before) - 1)])

    def test_since_compaction_keeps_the_codex_time_and_later_turns(self) -> None:
        self.write_config(6)
        output = self.since_compaction_output(f"codex:{CODEX_ID}")
        self.assertEqual(output, f"{self.codex.resolve()}: 7 blocks, times in UTC\n"
                         + "[11-13 21:02:00] compaction: The Codex summary is encrypted.\n"
                         + "\n[11-13 21:05:00] assistant\nI will read the list.\n"
                         + "[11-13 21:06:00] tool exec: cat current.md\n"
                         + "[11-13 21:07:00] result: next-item-number: 92\n"
                         + '[11-13 21:08:00] tool wait: {"cell_id":"382"}\n'
                         + "[11-13 21:09:00] result: Script completed\n"
                         + "\n[11-13 21:11:00] assistant\nItem 35 stays open.\n")

    def test_since_compaction_prints_one_line_for_a_codex_compaction(self) -> None:
        self.write_config(1)
        path = self.write(str(self.codex.parent), self.codex.name, [
            codex_message(1, "user", "Earlier turn."),
            codex_item(2, {}, "compacted"),
            codex_item(3, {"type": "item_completed", "item": {"type": "ContextCompaction", "id": "item-1"}},
                       "event_msg"),
            codex_message(4, "assistant", "Later turn."),
        ])
        self.assertEqual(self.since_compaction_output(f"codex:{CODEX_ID}"),
                         f"{path.resolve()}: 2 blocks, times in UTC\n"
                         + "[11-13 21:02:00] compaction: The Codex summary is encrypted.\n"
                         + "\n[11-13 21:04:00] assistant\nLater turn.\n")

    def test_since_compaction_uses_the_latest_codex_record_and_configured_limits(self) -> None:
        self.write_config(2)
        path = self.write(str(self.codex.parent), self.codex.name, [
            *CODEX_RECORDS,
            codex_item(12, {"replacement_history": []}, "compacted"),
            codex_item(13, {"type": "custom_tool_call", "name": "exec", "input": "x" * 201}),
            codex_message(14, "assistant", "y" * 4001),
        ])
        self.assertEqual(self.since_compaction_output(f"codex:{CODEX_ID}"),
                         f"{path.resolve()}: 3 blocks, times in UTC\n"
                         + "[11-13 21:12:00] compaction: The Codex summary is encrypted.\n"
                         + f"[11-13 21:13:00] tool exec: {'x' * 200}…\n"
                         + f"\n[11-13 21:14:00] assistant\n{'y' * 4000}\n[1 more characters]\n")

    def test_since_compaction_reads_from_the_start_without_a_compaction(self) -> None:
        self.write_config(1)
        claude_records = [claude_record(1, "user", "Start."),
                          claude_record(2, "assistant", [{"type": "text", "text": "The task is complete."}])]
        codex_records = [codex_message(1, "user", "Start."),
                         codex_message(2, "assistant", "The task is complete.")]
        for native_id, path, records, hour in (
            (f"codex:{CODEX_ID}", self.codex, codex_records, 21),
            (f"session:{CLAUDE_ID}", self.claude, claude_records, 22),
        ):
            with self.subTest(native_id=native_id):
                _ = self.write(str(path.parent), path.name, records)
                self.assertEqual(self.since_compaction_output(native_id, "--blocks", "1"),
                                 f"{path.resolve()}: 2 blocks, times in UTC\n"
                                 + f"\n[11-13 {hour}:01:00] user\nStart.\n"
                                 + f"\n[11-13 {hour}:02:00] assistant\nThe task is complete.\n")

    def test_since_compaction_fills_to_the_configured_total_in_transcript_order(self) -> None:
        path = self.write(str(self.codex.parent), self.codex.name, [
            codex_message(1, "user", "Start the task."),
            codex_message(2, "assistant", "I will read the list."),
            codex_message(3, "assistant", "I read the list."),
            codex_item(4, {}, "compacted"),
            codex_message(5, "user", "Check item 35."),
            codex_message(6, "assistant", "Item 35 stays open."),
        ])
        self.write_config(5)
        self.assertEqual(self.since_compaction_output(f"codex:{CODEX_ID}", "--blocks", "1"),
                         f"{path.resolve()}: 5 blocks, times in UTC\n"
                         + "\n[11-13 21:02:00] assistant\nI will read the list.\n"
                         + "\n[11-13 21:03:00] assistant\nI read the list.\n"
                         + "[11-13 21:04:00] compaction: The Codex summary is encrypted.\n"
                         + "\n[11-13 21:05:00] user\nCheck item 35.\n"
                         + "\n[11-13 21:06:00] assistant\nItem 35 stays open.\n")

        for count in (2, 1):
            with self.subTest(count=count):
                self.write_config(count)
                self.assertEqual(self.since_compaction_output(f"codex:{CODEX_ID}", "--blocks", "9"),
                                 f"{path.resolve()}: 3 blocks, times in UTC\n"
                                 + "[11-13 21:04:00] compaction: The Codex summary is encrypted.\n"
                                 + "\n[11-13 21:05:00] user\nCheck item 35.\n"
                                 + "\n[11-13 21:06:00] assistant\nItem 35 stays open.\n")

    def test_since_compaction_extends_the_window_only_until_fill_is_complete(self) -> None:
        compaction = (json.dumps(codex_item(3, {}, "compacted")) + "\n").encode()
        after = (json.dumps(codex_message(4, "assistant", "The task is complete.")) + "\n").encode()
        window = len(compaction) + len(after) + 1
        earlier = (json.dumps(codex_message(2, "user", "p" * window)) + "\n").encode()
        oldest = (json.dumps(codex_message(1, "user", "x" * 4000)) + "\n").encode()
        compaction_offset = len(oldest) + len(earlier)
        with (
            io.BytesIO(oldest + earlier + compaction + after) as stream,
            mock.patch.object(transcripts, "open_transcript", return_value=nullcontext(stream)),
            mock.patch.object(stream, "seek", wraps=stream.seek) as seek,
            mock.patch.object(catch_up, "record_blocks", wraps=catch_up.record_blocks) as record_blocks,
        ):
            blocks = catch_up.blocks_since_compaction(self.codex, 3, window)
        self.assertEqual([block.label for block in blocks], ["user", "compaction", "assistant"])
        seek.assert_any_call(compaction_offset - window - 1)
        seek.assert_any_call(compaction_offset - 2 * window - 1)
        self.assertNotIn(mock.call(0), seek.call_args_list)
        self.assertEqual(record_blocks.call_args_list, [mock.call(compaction), mock.call(after), mock.call(earlier)])

    def test_since_compaction_skips_empty_blocks_when_filling(self) -> None:
        self.write_config(4)
        path = self.write(str(self.codex.parent), self.codex.name, [
            codex_message(1, "user", "Check item 35."),
            codex_message(2, "assistant", "I read the list."),
            codex_item(3, {"type": "function_call_output", "output": ""}),
            codex_item(4, {}, "compacted"),
            codex_item(5, {"type": "custom_tool_call_output", "output": "  \n"}),
            codex_message(6, "assistant", "Item 35 stays open."),
        ])
        self.assertEqual(self.since_compaction_output(f"codex:{CODEX_ID}"),
                         f"{path.resolve()}: 4 blocks, times in UTC\n"
                         + "\n[11-13 21:01:00] user\nCheck item 35.\n"
                         + "\n[11-13 21:02:00] assistant\nI read the list.\n"
                         + "[11-13 21:04:00] compaction: The Codex summary is encrypted.\n"
                         + "\n[11-13 21:06:00] assistant\nItem 35 stays open.\n")

    def test_codex_blocks_keep_messages_tools_and_the_compaction_time(self) -> None:
        self.assertEqual(self.labels(self.codex), [
            ("user", "Track item 35."),
            ("compaction", "The Codex summary is encrypted."),
            ("assistant", "I will read the list."),
            ("tool exec", "cat\n  current.md"),
            ("result", "next-item-number: 92"),
            ("tool wait", '{"cell_id":"382"}'),
            ("result", "Script completed"),
            ("assistant", "Item 35 stays open."),
        ])

    def test_claude_blocks_keep_the_summary_and_skip_helper_and_command_text(self) -> None:
        self.assertEqual(self.labels(self.claude), [
            ("compaction summary", "This session is being continued."),
            ("user", "Continue the transfer."),
            ("assistant", "I will read the row."),
            ("tool Bash", '{"command": "staff.py show"}'),
            ("result", "morty row"),
            ("assistant", "The row is correct."),
        ])

    def test_a_small_window_reads_the_same_last_blocks(self) -> None:
        whole = self.labels(self.codex)
        for count in (1, 3, len(whole), len(whole) + 5):
            with self.subTest(count=count):
                self.assertEqual(self.labels(self.codex, count, window=40), whole[-count:])

    def test_the_address_kind_selects_the_family_and_an_id_alone_takes_the_newest(self) -> None:
        shared = "00000000-0000-4000-8000-00000000beef"
        codex = self.write(".codex/archived_sessions", f"rollout-2026-11-01T00-00-00-{shared}.jsonl", CODEX_RECORDS)
        claude = self.write(".claude/projects/-home-fixture", f"{shared}.jsonl", CLAUDE_RECORDS)
        os.utime(codex, (1000, 1000))
        os.utime(claude, (2000, 2000))
        self.assertEqual(catch_up.find_transcript(f"codex:{shared}"), codex.resolve())
        self.assertEqual(catch_up.find_transcript(f"session:{shared}"), claude.resolve())
        self.assertEqual(catch_up.find_transcript(shared), claude.resolve())
        self.assertEqual(catch_up.find_transcript(f"codex:{CODEX_ID}"), self.codex.resolve())
        with self.assertRaises(catch_up.NoSavedTranscript):
            _ = catch_up.find_transcript(f"session:{CODEX_ID}")
        for address in ("worker:unit/name", "codex:", "codex:*", "session:../x"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                _ = catch_up.find_transcript(address)

    def test_one_codex_transcript_reached_through_two_account_homes_is_one_file(self) -> None:
        (self.home / ".codex1").mkdir()
        (self.home / ".codex1/sessions").symlink_to(self.home / ".codex/sessions", target_is_directory=True)
        self.assertEqual(catch_up.find_transcript(CODEX_ID), self.codex.resolve())

    def test_output_shortens_tool_lines_and_long_messages(self) -> None:
        long_call = codex_item(12, {"type": "custom_tool_call", "name": "exec", "input": "x" * 300})
        long_message = codex_message(13, "assistant", "y" * 50)
        path = self.write(".codex/sessions/2026/11/14", f"rollout-2026-11-14T00-00-00-{CODEX_ID}.jsonl",
                          [*CODEX_RECORDS, long_call, long_message])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(catch_up.main([f"codex:{CODEX_ID}", "--blocks", "3", "--chars", "20"]), 0)
        self.assertEqual(output.getvalue(), (
            f"{path.resolve()}: last 3 blocks, times in UTC\n"
            + "\n[11-13 21:11:00] assistant\nItem 35 stays open.\n"
            + f"[11-13 21:12:00] tool exec: {'x' * 200}…\n"
            + f"\n[11-13 21:13:00] assistant\n{'y' * 20}\n[30 more characters]\n"))

    def test_a_missing_transcript_prints_one_line_and_fails(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(catch_up.main(["codex:00000000-0000-4000-8000-000000000000"]), 1)
        self.assertEqual(errors.getvalue(),
                         "catch_up.py: no saved transcript for codex:00000000-0000-4000-8000-000000000000\n")

    def test_codex_user_prompts_near_a_time(self) -> None:
        _ = self.write(str(self.codex.parent), self.codex.name, [
            *CODEX_RECORDS,
            codex_message(18, "user", "At the edge."),
            codex_message(19, "user", '<system-reminder source="script">A relay.</system-reminder>'),
            codex_message(20, "user", "Use the original prompt.\n<environment_context>cwd</environment_context>"),
            codex_message(21, "user", "<environment_context>cwd</environment_context>"),
            codex_message(23, "user", "Outside the window."),
        ])
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}):
            self.assertEqual(catch_up.main([f"codex:{CODEX_ID}", "--user-prompts", "--near",
                                            "2026-11-13T16:20:00-05:00", "--minutes", "2"]), 0)
        self.assertEqual(output.getvalue(),
                         "[11-13 13:18:00]\nAt the edge.\n"
                         + "[11-13 13:20:00]\nUse the original prompt.\n")

    def test_claude_user_prompts_skip_tool_results_and_hook_text(self) -> None:
        queued = {"type": "queued_command", "origin": {"kind": "human"}, "humanTurn": True, "commandMode": "prompt"}
        _ = self.write(str(self.claude.parent), self.claude.name, [
            *CLAUDE_RECORDS,
            claude_record(6, "user", [{"type": "tool_result", "content": "tool output"},
                                      {"type": "text", "text": "tool annotation"}]),
            claude_record(7, "user", "Check the row."),
            claude_record(8, "user", "<system-reminder>Hook output.</system-reminder>"),
            claude_record(9, "user", "Outside the default window."),
            {"type": "attachment", "timestamp": "2026-11-13T22:10:00Z", "attachment": {
                **queued, "source_uuid": "fixture-command", "timestamp": "2026-11-13T22:03:23Z",
                "prompt": "Read the next item."}},
            {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn",
             "commandUuid": "fixture-command", "timestamp": "2026-11-13T22:10:00Z"},
            {"type": "attachment", "timestamp": "2026-11-13T22:10:00Z", "attachment": {
                **queued, "timestamp": "2026-11-13T22:04:35Z", "prompt": "Keep this old prompt."}},
        ])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(catch_up.main([f"session:{CLAUDE_ID}", "--user-prompts", "--near",
                                            "2026-11-13T22:00:00"]), 0)
        self.assertEqual(output.getvalue(), "[11-13 22:02:00]\nContinue the transfer.\n"
                         + "[11-13 22:03:23]\nRead the next item.\n"
                         + "[11-13 22:04:35]\nKeep this old prompt.\n"
                         + "[11-13 22:07:00]\nCheck the row.\n")

    def test_claude_user_prompts_skip_generated_records(self) -> None:
        teammate = '<teammate-message teammate_id="fixture">Peer message.</teammate-message>'
        empty_paste = ('<pasted_content id="fixture">\n'
                       + '<system-reminder>Script prompt.</system-reminder>\n'
                       + '</pasted_content id="fixture">')
        paste = '<pasted_content id="fixture">\nSample text.\n</pasted_content id="fixture">'
        mixed = f"Keep this prompt.\n{paste}\nShow the last row."
        for name, record, expected in (
            ("tool source", claude_record(2, "user", "Tool message.", sourceToolAssistantUUID="fixture-assistant"), ""),
            ("teammate", claude_record(2, "user", teammate), ""),
            ("empty paste", claude_record(2, "user", empty_paste), ""),
            ("paste with typed words", claude_record(2, "user", mixed, pastedContents={"fixture": "Sample text."}),
             f"[11-13 22:02:00]\n{mixed}\n"),
        ):
            with self.subTest(name=name):
                _ = self.write(str(self.claude.parent), self.claude.name, [record])
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(catch_up.main([f"session:{CLAUDE_ID}", "--user-prompts", "--near",
                                                    "2026-11-13T22:00:00"]), 0)
                self.assertEqual(output.getvalue(), expected)

    def test_codex_user_prompts_keep_typed_parts_next_to_context(self) -> None:
        typed = "Use the original prompt."
        for context in ("<environment_context>cwd</environment_context>",
                        "# AGENTS.md instructions\n\n<INSTRUCTIONS>Context.</INSTRUCTIONS>"):
            for parts in ((context, typed), (typed, context)):
                with self.subTest(parts=parts):
                    _ = self.write(str(self.codex.parent), self.codex.name, [
                        codex_item(20, {"type": "message", "role": "user",
                                        "content": [{"type": "input_text", "text": part} for part in parts]}),
                    ])
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(catch_up.main([f"codex:{CODEX_ID}", "--user-prompts", "--near",
                                                        "2026-11-13T21:20:00"]), 0)
                    self.assertEqual(output.getvalue(), f"[11-13 21:20:00]\n{typed}\n")

    def test_user_prompts_refuse_a_bad_time(self) -> None:
        for value in ("yesterday", "2026-11-13", "2026-11-13T25:00:00Z"):
            with self.subTest(value=value):
                errors = io.StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
                    _ = catch_up.main([f"codex:{CODEX_ID}", "--user-prompts", "--near", value])
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("--near requires an ISO time, for example 2026-11-24T13:30:00-08:00", errors.getvalue())


if __name__ == "__main__":
    _ = unittest.main()

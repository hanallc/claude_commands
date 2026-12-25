"""Tests for the chained record of typed prompts (List 923)."""
from __future__ import annotations

import json
import os
import pwd
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import patch

from scripts.hooks import prompt_steps
from scripts.lib import prompt_ledger
from scripts.production import prompt_record, staff
from scripts.production.staff_test_support import duty_holder_fixture

START = datetime(2026, 11, 30, 23, 59, 50, tzinfo=UTC)
TODAY = date(2026, 11, 30)


class PromptLedgerTests(unittest.TestCase):
    folder: Path = Path()

    @override
    def setUp(self) -> None:
        import tempfile
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="prompt-ledger-")))
        self.folder = root / "ledger"
        config = root / "config"
        config.mkdir()
        settings = (f"# text: nonempty path\ndirectory={self.folder}\n# whole: 1..120\nmatch_seconds=10\n"
                    + "# text: nonempty name\nalert_to=prompt-ledger-alerts\n")
        _ = (config / "prompt_ledger.conf").write_text(settings)
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)}))

    def add(self, count: int, start: datetime = START, session: str = "s1") -> None:
        """Append prompts, each written at its own time."""
        for number in range(count):
            moment = start + timedelta(seconds=number)
            with self.clock(moment):
                prompt_ledger.append(session, f"prompt {number}", moment)

    def clock(self, moment: datetime) -> AbstractContextManager[object]:
        return patch.object(prompt_ledger, "_now", return_value=moment)

    def lines(self, name: str) -> list[str]:
        return (self.folder / name).read_text().splitlines()

    def test_lines_chain_across_a_month_change_and_hold_no_prompt_text(self) -> None:
        self.add(20)
        self.assertEqual([path.name for path in prompt_ledger.month_files(self.folder)], ["2026-11.jsonl", "2026-12.jsonl"])
        self.assertEqual(prompt_ledger.check(self.folder, TODAY), [])
        first = cast(dict[str, str], json.loads(self.lines("2026-12.jsonl")[0]))
        self.assertEqual(first["previous"], prompt_ledger.digest(self.lines("2026-11.jsonl")[-1]))
        self.assertEqual(cast(dict[str, str], json.loads(self.lines("2026-11.jsonl")[0]))["previous"], prompt_ledger.GENESIS)
        self.assertNotIn("prompt 3", "".join(path.read_text() for path in prompt_ledger.month_files(self.folder)))
        self.assertEqual(oct((self.folder / "2026-11.jsonl").stat().st_mode & 0o777), "0o600")

    def test_a_clock_that_goes_back_keeps_writing_the_newest_file(self) -> None:
        self.add(12)
        with self.clock(START - timedelta(days=3)):
            prompt_ledger.append("s1", "late", START - timedelta(days=3))
        self.assertEqual(len(self.lines("2026-11.jsonl")), 10)
        self.assertEqual(len(self.lines("2026-12.jsonl")), 3)
        self.assertEqual(prompt_ledger.check(self.folder, TODAY), [])

    def test_check_finds_a_changed_a_removed_and_an_added_line(self) -> None:
        cases: dict[str, Callable[[list[str]], list[str]]] = {
            "changed": lambda lines: [lines[0].replace("s1", "s2"), *lines[1:]],
            "removed": lambda lines: [lines[0], *lines[2:]],
            "added": lambda lines: [*lines[:2], lines[1], *lines[2:]],
            "unreadable": lambda lines: [*lines[:2], "{", *lines[2:]],
        }
        for name, change in cases.items():
            with self.subTest(change=name):
                for path in prompt_ledger.month_files(self.folder):
                    path.unlink()
                (self.folder / prompt_ledger.CHECKED_NAME).unlink(missing_ok=True)
                self.add(5, START - timedelta(days=1))
                path = self.folder / "2026-11.jsonl"
                _ = path.write_text("\n".join(change(self.lines(path.name))) + "\n")
                self.assertNotEqual(prompt_ledger.check(self.folder, TODAY), [])

    def test_check_finds_a_removed_month_file_and_a_removed_last_line(self) -> None:
        self.add(20)
        self.assertEqual(prompt_ledger.check(self.folder, TODAY), [])
        newest = self.folder / "2026-12.jsonl"
        _ = newest.write_text("\n".join(self.lines(newest.name)[:-1]) + "\n")
        self.assertIn("went away", prompt_ledger.check(self.folder, TODAY)[0].reason)
        (self.folder / "2026-11.jsonl").unlink()
        self.assertTrue(any("line before" in item.reason for item in prompt_ledger.check(self.folder, TODAY)))

    def test_the_lock_keeps_the_chain_whole_under_parallel_appends(self) -> None:
        def write(session: str) -> None:
            for number in range(25):
                prompt_ledger.append(session, f"{session} {number}", START - timedelta(days=1))

        writers = [threading.Thread(target=write, args=(f"s{index}",)) for index in range(4)]
        with self.clock(START - timedelta(days=1)):
            for writer in writers:
                writer.start()
            for writer in writers:
                writer.join()
        self.assertEqual(len(self.lines("2026-11.jsonl")), 100)
        self.assertEqual(prompt_ledger.check(self.folder, TODAY), [])

    def test_index_matches_session_prompt_and_time_window(self) -> None:
        self.add(1)
        index = prompt_ledger.Index.current()
        self.assertTrue(index.has("s1", "prompt 0", START + timedelta(seconds=9)))
        self.assertTrue(index.has("s1", "prompt 0", START + timedelta(seconds=10, microseconds=-1)))
        self.assertFalse(index.has("s1", "prompt 0", START + timedelta(seconds=11)))
        self.assertFalse(index.has("s1", "prompt 0", START - timedelta(minutes=5)))
        self.assertFalse(index.has("s2", "prompt 0", START))
        self.assertFalse(index.has("s1", "prompt 1", START))

    def test_daily_check_runs_once_a_day_and_sends_the_alert_on_a_break(self) -> None:
        self.add(3, START - timedelta(days=1))
        self.assertTrue(prompt_ledger.daily_due(self.folder, TODAY))
        with patch.object(prompt_ledger, "alert") as alert:
            self.assertEqual(prompt_ledger.main(["daily"]), 0)
        alert.assert_not_called()
        today = datetime.now(UTC).date()
        self.assertFalse(prompt_ledger.daily_due(self.folder, today))
        self.assertTrue(prompt_ledger.daily_due(self.folder, today + timedelta(days=1)))
        path = self.folder / "2026-11.jsonl"
        _ = path.write_text("\n".join(self.lines(path.name)[1:]) + "\n")
        with patch.object(prompt_ledger, "alert") as alert:
            self.assertEqual(prompt_ledger.main(["daily"]), 1)
        alert.assert_called_once()

    def test_chain_break_alert_sends_to_the_duty_holder(self) -> None:
        holder = duty_holder_fixture(staff.Duty.PROMPT_LEDGER_ALERTS)
        with (staff.supplied_snapshot(staff.StaffSnapshot((holder,))),
              patch("scripts.lib.prompt_ledger.subprocess.run") as send):
            prompt_ledger.alert((prompt_ledger.Break("", 3, "broken chain"),))
        send.assert_called_once()
        command = cast(list[str], send.call_args.args[0])
        self.assertEqual(command[command.index("--to") + 1], f"staff:{holder.id}")
        self.assertIn("broken chain", command[command.index("--text") + 1])

    def test_each_source_takes_only_its_own_keys(self) -> None:
        base = {"session_id": "s1", "prompt_sha256": "a" * 64, "time": "2026-11-30T20:00:00.000+00:00",
                "previous": prompt_ledger.GENESIS}
        console = {"item": "L923", "action": "go", "signature": "fixture"}
        for fields, valid in (({**base, "source": "typed"}, True), ({**base, "source": "queued"}, True),
                              ({**base, "source": "script"}, True), ({**base, "source": "unproved"}, True),
                              ({**base, "source": "imported", "imported_at": base["time"]}, True),
                              ({**base, "source": "imported"}, False),
                              ({**base, "source": "typed", "imported_at": base["time"]}, False),
                              ({**base, "source": "console", **console}, True),
                              ({**base, "source": "console"}, False), ({**base, "source": "agent"}, False), (base, False)):
            with self.subTest(fields=fields):
                self.assertEqual(prompt_ledger.parse(json.dumps(fields)) is not None, valid)

    def test_a_console_line_is_no_quote(self) -> None:
        self.folder.mkdir()
        fields = {"session_id": "s1", "prompt_sha256": prompt_ledger.digest("go"), "time": START.isoformat(),
                  "previous": prompt_ledger.GENESIS, "source": "console", "item": "L923", "action": "go",
                  "signature": "fixture"}
        _ = (self.folder / f"{START:%Y-%m}.jsonl").write_text(json.dumps(fields) + "\n")
        self.assertEqual(prompt_ledger.chain(self.folder)[0], [])
        self.assertFalse(prompt_ledger.Index.current().has("s1", "go", START))

    def test_the_prompt_hook_records_only_a_prompt_to_an_account_transcript(self) -> None:
        home = self.folder.parent / "home"
        transcript = home / ".claude3/projects/-fixture/s1.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        with (patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))),
              patch.object(prompt_ledger, "start_daily_check") as daily,
              patch.object(prompt_record, "start_import_if_new") as start_import):
            for session, path in (("s1", ""), ("s1", str(home / "s1.jsonl")), ("s2", str(transcript)),
                                  ("s1", str(transcript))):
                prompt_steps.record_in_ledger(session, "typed words", path)
        daily.assert_called_once()
        start_import.assert_called_once()
        lines = [cast(dict[str, str], json.loads(line))
                 for path in prompt_ledger.month_files(self.folder) for line in path.read_text().splitlines()]
        self.assertEqual([(line["session_id"], line["prompt_sha256"]) for line in lines],
                         [("s1", prompt_ledger.digest("typed words"))])

    def test_a_codex_prompt_is_recorded_only_with_its_rollout_in_an_account_home(self) -> None:
        thread, other = "019b0000-0000-7000-8000-000000000001", "019b0000-0000-7000-8000-000000000002"
        home = self.folder.parent / "home"
        name = f"rollout-2026-12-23T01-02-03-{thread}.jsonl"
        rollout = home / ".codex/sessions/2026/12/23" / name
        rollout.parent.mkdir(parents=True)
        rollout.touch()
        linked = home / ".codex1"
        linked.mkdir()
        (linked / "sessions").symlink_to(home / ".codex/sessions", target_is_directory=True)
        through_link = linked / "sessions/2026/12/23" / name
        with patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))):
            for session, path, recorded in (
                (thread, "", False),
                (thread, str(self.folder.parent / "fixture/.codex/sessions/2026/12/23" / name), False),
                (thread, str(home / "work/.codex/sessions/2026/12/23" / name), False),
                (thread, str(home / ".codex/sessions" / name), False),
                (thread, str(home / ".codex/archive/2026/12/23" / name), False),
                (thread, str(rollout.with_name(f"notes-{thread}.jsonl")), False),
                (other, str(rollout), False),
                (thread, str(rollout), True),
                (thread, str(through_link), True),
            ):
                with (self.subTest(session=session, path=path), patch.object(prompt_ledger, "append") as append,
                      patch.object(prompt_ledger, "start_daily_check"),
                      patch.object(prompt_record, "start_import_if_new")):
                    prompt_steps.record_in_ledger(session, "typed words", path)
                    self.assertEqual(append.called, recorded)


if __name__ == "__main__":
    _ = unittest.main()

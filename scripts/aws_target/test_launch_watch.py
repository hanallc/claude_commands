"""Replay the AWS launch journal in private state."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from threading import Barrier
from typing import cast, final
from unittest.mock import patch

from scripts.aws_target import cloud_gate, launch_watch
from scripts.buildlog import store
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lint.memory_test_support import write_config_fixture


@dataclass(frozen=True)
class Notice:
    receiver: str
    text: str
    key: str


@final
class LaunchJournal:
    def __init__(self, root: Path) -> None:
        self.directory = root / "build-targets" / "aws"
        self.directory.mkdir(parents=True)
        self.config = root / "config"
        checked_in = Path(__file__).resolve().parents[2] / "config" / "launch_watch.conf"
        _ = write_config_fixture(self.config / checked_in.name, checked_in.read_text(encoding="utf-8"))
        _ = write_config_fixture(self.config / "alerts.conf")
        self.environment = {
            "HOME": str(root),
            "XDG_STATE_HOME": str(root / "state"),
            "BUILD_TARGETS_STATE_DIR": str(self.directory.parent),
            "CONF_DIR": str(self.config),
        }
        self.notices: list[Notice] = []
        self.accept_notices = True

    def append(self, *rows: dict[str, object]) -> None:
        with store.locked_append(self.directory / launch_watch.JOURNAL) as journal:
            for row in rows:
                store.append_locked(journal, row)

    def watch(self) -> None:
        launch_watch.watch_once(self.directory, send=self.send)

    def send(self, receiver: str, text: str, key: str) -> bool:
        self.notices.append(Notice(receiver, text, key))
        return self.accept_notices

    def causes(self) -> dict[str, launch_watch.OpenCause]:
        return launch_watch.read_state(self.directory)["causes"]


def suite_refusal(word: str, at: float, *, step: str = "merge_gate", unit: str = "aws") -> dict[str, object]:
    return {"result": "fallback", "reason": f"{word!r} is not a valid SuiteMode", "error_code": "", "time": at,
            "mode": "gate", "gate_job": {"kind": "StepJob", "step": step, "unit": unit, "branch": "", "modules": 0}}


class LaunchWatchTests(unittest.TestCase):
    @cached_property
    def journal(self) -> LaunchJournal:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        return journal

    def test_replay_groups_suite_refusals_and_skips_capacity_and_success(self) -> None:
        sample = suite_refusal("merge-gate", 100)
        self.journal.append(
            sample, suite_refusal("targeted-test", 110, step="test_named"),
            {"time": 120, "result": "refused", "error_code": "InsufficientInstanceCapacity"},
            {"time": 121, "result": "refused", "error_code": "MaxSpotInstanceCountExceeded"},
            {"time": 122, "result": "refused", "error_code": "SpotMaxPriceTooLow"},
            {"time": 123, "result": "fallback", "error_code": "daily_limit"},
            {"time": 124, "result": "fallback", "error_code": "Spot", "reason": "Spot capacity unavailable"},
            {"time": 125, "result": "fallback", "error_code": "Spot",
             "reason": "Spot interruption on 2 attempts; daily_limit"},
            {"time": 126, "result": "launched"}, {"time": 127, "result": "finished"},
            {"time": 128, "result": "expired", "reason": "The run expired"},
            {"time": 129, "result": "refused", "error_code": "InsufficientSpotCapacity"},
            {"time": 130, "result": "fallback", "reason": cloud_gate.NO_REGIONAL_SPOT_CAPACITY},
            {"time": 131, "result": "fallback",
             "reason": f"Spot interruption on 1 attempts; {cloud_gate.NO_CLOUD_CAPACITY_CHOICE}"},
            {"time": 132, "result": "fallback", "reason": cloud_gate.NO_LIVE_SPOT_OFFER},
        )
        self.journal.watch()
        (key, cause), = self.journal.causes().items()
        self.assertEqual((cause["count"], cause["first_at"], cause["last_at"]), (2, 100, 110))
        self.assertEqual(cause["sample"], sample)
        self.assertEqual(cause.get("unit"), "aws")
        notice, = self.journal.notices
        self.assertEqual(notice.receiver, "bob")
        for text in (key, "<word> is not a valid SuiteMode", "Count: 2", "First: 1970-01-01T00:01:40.000Z",
                     "Steps: merge_gate, test_named", "Unit: aws"):
            self.assertIn(text, notice.text)

        self.journal.append(suite_refusal("another-suite", 130, step="test_named"))
        self.journal.watch()
        self.journal.watch()
        updated, = self.journal.causes().values()
        self.assertEqual((updated["count"], updated["last_at"]), (3, 130))
        self.assertEqual(self.journal.notices, [notice])

    def test_a_replacement_replays_only_unseen_occurrences(self) -> None:
        row = suite_refusal("merge-gate", 100)
        self.journal.append(row, row)
        self.journal.watch()
        journal = self.journal.directory / launch_watch.JOURNAL
        _ = journal.rename(journal.with_suffix(".old"))
        self.journal.append(row, row, row, suite_refusal("new-step", 90, step="test_named"))
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual((cause["count"], cause["first_at"], cause["last_at"]), (4, 90, 100))
        self.assertEqual(len(self.journal.notices), 1)

    def test_in_place_truncation_and_refill_read_the_new_rows(self) -> None:
        row = suite_refusal("merge-gate", 100)
        self.journal.append(row, row)
        self.journal.watch()
        journal = self.journal.directory / launch_watch.JOURNAL
        original = journal.stat()
        for index, (prefix, expected_count) in enumerate((((), 3), ((row, row, row), 5)), start=1):
            with self.subTest(prefix=len(prefix)):
                _ = journal.write_bytes(b"")
                self.journal.append(*prefix, suite_refusal("test-named", 100 + index))
                self.assertEqual(journal.stat().st_ino, original.st_ino)
                self.journal.watch()
                cause, = self.journal.causes().values()
                self.assertEqual((cause["count"], cause["last_at"]), (expected_count, 100 + index))
        self.assertEqual(len(self.journal.notices), 1)

    def test_legacy_state_reads_new_rows_without_recounting_old_rows(self) -> None:
        row = suite_refusal("merge-gate", 100)
        self.journal.append(row)
        self.journal.watch()
        state = launch_watch.read_state(self.journal.directory)
        cause, = state["causes"].values()
        del state["journal"]["anchor"]
        del cause["rows"]
        launch_watch.save_state(self.journal.directory, state)

        self.journal.append(suite_refusal("test-named", 110))
        self.journal.watch()
        path = self.journal.directory / launch_watch.JOURNAL
        _ = path.rename(path.with_suffix(".old"))
        self.journal.append(row, suite_refusal("test-named", 110))
        self.journal.watch()
        updated, = self.journal.causes().values()
        self.assertEqual((updated["count"], updated["last_at"]), (2, 110))
        self.assertEqual(len(self.journal.notices), 1)

    def test_refill_checks_the_configured_window_at_the_same_offset(self) -> None:
        _ = write_config_fixture(self.journal.config / "launch_watch.conf", "anchor_bytes=8192\n")
        journal = self.journal.directory / launch_watch.JOURNAL
        prefix = json.dumps({"time": 100, "result": "launched"}).encode().ljust(500, b" ") + b"\n"
        tail = json.dumps({"time": 110, "result": "launched", "evidence": "x" * 5000}).encode() + b"\n"
        _ = journal.write_bytes(prefix + tail)
        self.journal.watch()
        self.assertEqual(self.journal.notices, [])

        refusal = json.dumps(suite_refusal("merge-gate", 100)).encode().ljust(500, b" ") + b"\n"
        _ = journal.write_bytes(refusal + tail)
        self.journal.watch()
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual(cause["count"], 1)
        self.assertEqual(len(self.journal.notices), 1)

    def test_saved_cause_and_notice_redact_aws_identifiers(self) -> None:
        self.journal.append({"time": 100, "result": "refused", "error_code": "AuthFailure",
                             "reason": "Account 123456789012 cannot use ami-0123456789abcdef0",
                             "sample_only": "private detail", "details": [{"account": 987654321098, "image": "ami-12345678"}]})
        self.journal.watch()
        notice, = self.journal.notices
        self.assertIn("refused · AuthFailure · Account [redacted] cannot use [redacted]", notice.text)
        saved = (self.journal.directory / launch_watch.PROBLEMS).read_text()
        for text in ("123456789012", "ami-0123456789abcdef0", "987654321098", "ami-12345678"):
            self.assertNotIn(text, notice.text)
            self.assertNotIn(text, saved)
        self.assertNotIn("private detail", notice.text)
        cause, = self.journal.causes().values()
        self.assertEqual(cause["sample"]["details"], [{"account": "[redacted]", "image": "[redacted]"}])

    def test_sample_submits_the_watch_without_waiting_for_notices(self) -> None:
        self.journal.append(suite_refusal("merge-gate", 100))
        config = self.journal.config / "launch_watch.conf"
        _ = write_config_fixture(config, "submit_timeout_seconds=7\n")
        with patch("scripts.aws_target.launch_watch.subprocess.run") as run:
            launch_watch.start(self.journal.directory)
        run.assert_called_once()
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[:6], ["systemd-run", "--user", "--collect", "--no-block", "--quiet", "--"])
        self.assertEqual(command[-3:], ["-m", "scripts.aws_target.launch_watch", str(self.journal.directory)])
        self.assertEqual(cast(object, run.call_args.kwargs["timeout"]), 7)
        self.assertEqual(self.journal.causes(), {})

    def test_slow_notices_start_together_and_leave_state_available(self) -> None:
        self.journal.append(suite_refusal("merge-gate", 100),
                            {"time": 101, "result": "refused", "error_code": "AuthFailure"})
        both_sending = Barrier(2, timeout=5)

        def send(receiver: str, text: str, key: str) -> bool:
            if both_sending.wait() == 0:
                with exclusive(self.journal.directory / launch_watch.PROBLEMS_LOCK, wait=False) as lock:
                    self.assertIs(lock, LockResult.ACQUIRED)
                    self.assertTrue(all("pending_notice" in cause for cause in self.journal.causes().values()))
                self.journal.watch()
            _ = both_sending.wait()
            return self.journal.send(receiver, text, key)

        launch_watch.watch_once(self.journal.directory, send=send)
        self.assertEqual(len(self.journal.notices), 2)
        self.assertTrue(all("pending_notice" not in cause for cause in self.journal.causes().values()))

    def test_incomplete_row_remains_available_after_the_next_sample(self) -> None:
        self.journal.append({"time": 90, "result": "launched"})
        journal = self.journal.directory / launch_watch.JOURNAL
        with journal.open("ab") as handle:
            _ = handle.write(json.dumps(suite_refusal("merge-gate", 100)).encode())
        self.journal.watch()
        self.assertEqual(self.journal.causes(), {})
        self.assertEqual(self.journal.notices, [])

        with journal.open("ab") as handle:
            _ = handle.write(b"\n")
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual(cause["count"], 1)
        self.assertEqual(len(self.journal.notices), 1)

    def test_failed_send_retries_the_same_notice_without_recounting(self) -> None:
        self.journal.append(suite_refusal("merge-gate", 100))
        self.journal.accept_notices = False
        self.journal.watch()
        first, = self.journal.notices
        self.journal.accept_notices = True
        self.journal.watch()
        self.journal.watch()

        self.assertEqual(self.journal.notices, [first, first])
        cause, = self.journal.causes().values()
        self.assertEqual(cause["count"], 1)
        self.assertNotIn("pending_notice", cause)

    def test_send_timeout_uses_config_and_keeps_the_notice_pending(self) -> None:
        self.journal.append(suite_refusal("merge-gate", 100))
        config = self.journal.config / "launch_watch.conf"
        _ = write_config_fixture(config, "delivery_timeout_seconds=7\n")
        with (patch("scripts.aws_target.launch_watch.send_budget.seconds", return_value=9) as budget,
              patch("scripts.aws_target.launch_watch.session_send_argv", return_value=["send.py"]),
              patch("scripts.aws_target.launch_watch.subprocess.run", side_effect=subprocess.TimeoutExpired("send.py", 9)) as run):
            launch_watch.watch_once(self.journal.directory)
        budget.assert_called_once_with(7)
        self.assertEqual(cast(object, run.call_args.kwargs["timeout"]), 9)
        cause, = self.journal.causes().values()
        self.assertIn("pending_notice", cause)

    def test_switch_off_keeps_the_cause_and_silences_its_notice(self) -> None:
        _ = write_config_fixture(self.journal.config / "alerts.conf", "off=70\n")
        self.journal.append(suite_refusal("merge-gate", 100))
        self.journal.watch()
        _ = write_config_fixture(self.journal.config / "alerts.conf", "off=none\n")
        self.journal.append(suite_refusal("targeted-test", 110))
        self.journal.watch()

        cause, = self.journal.causes().values()
        self.assertEqual(cause["count"], 2)
        self.assertEqual(self.journal.notices, [])

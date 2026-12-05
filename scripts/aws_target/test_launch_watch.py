"""Replay the AWS launch journal in private state."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import cast, final
from unittest.mock import patch

from scripts.aws_target import launch_watch
from scripts.buildlog import store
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
        )
        self.journal.watch()
        (key, cause), = self.journal.causes().items()
        self.assertEqual((cause["count"], cause["first_at"], cause["last_at"]), (2, 100, 110))
        self.assertEqual(cause["sample"], sample)
        self.assertEqual(cause.get("unit"), "aws")
        notice, = self.journal.notices
        self.assertEqual(notice.receiver, "bob")
        for text in (key, "<word> is not a valid SuiteMode", "Count: 2", "First: 1970-01-01T00:01:40.000Z",
                     "Steps: merge_gate, test_named", "Unit: aws", "merge-gate"):
            self.assertIn(text, notice.text)

        self.journal.append(suite_refusal("another-suite", 130, step="test_named"))
        self.journal.watch()
        self.journal.watch()
        self.assertEqual(self.journal.causes(), {key: {**cause, "count": 3, "last_at": 130}})
        self.assertEqual(self.journal.notices, [notice])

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

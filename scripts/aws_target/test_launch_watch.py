"""Replay the AWS launch journal in private state."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import cast, final
from unittest.mock import patch

from scripts.alerts import active
from scripts.aws_target import cloud_gate, launch_problems, launch_watch
from scripts.buildlog import store
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import duty_holder_fixture

NOTICE_HOLDER = duty_holder_fixture(staff.Duty.AWS_NOTICES, "launch-holder")
COST_HOLDER = duty_holder_fixture(staff.Duty.AWS_COST_CHANGES, "cost-holder")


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
        _ = write_config_fixture(self.config / "aws_target.conf", "notification_recipient=aws-notices\n")
        _ = write_config_fixture(self.config / "alerts.conf")
        self.environment = {
            "HOME": str(root),
            "XDG_STATE_HOME": str(root / "state"),
            "BUILD_TARGETS_STATE_DIR": str(self.directory.parent),
            "CONF_DIR": str(self.config),
        }
        self.notices: list[Notice] = []
        self.accept_notices = True
        (self.directory / launch_watch.JOURNAL).touch()
        with (patch.dict(os.environ, self.environment),
              patch("scripts.aws_target.launch_watch.time.time", return_value=0)):
            self.watch()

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


def launch_refusal(at: float, *, code: str = 'AuthFailure', region: str = 'us-east-2') -> dict[str, object]:
    return {'time': at, 'result': 'refused', 'error_code': code, 'region': region, 'instance_type': 'm7a.4xlarge'}


class LaunchWatchTests(unittest.TestCase):
    @cached_property
    def journal(self) -> LaunchJournal:
        journal = LaunchJournal(Path(self.enterContext(tempfile.TemporaryDirectory())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, journal.environment)))
        _ = self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot((NOTICE_HOLDER, COST_HOLDER))))
        return journal

    def test_launch_notices_follow_open_causes_across_regions_and_types(self) -> None:
        east, west = 'us-east-2', 'us-west-2'
        large, small = 'm7a.8xlarge', 'm7a.4xlarge'
        cases = ((east, large, 'refused', 'InsufficientInstanceCapacity', False, 0),
                 (east, large, 'refused', 'VcpuLimitExceeded', False, 0),
                 (east, large, 'refused', 'SpotMaxPriceTooLow', False, 0),
                 (east, large, 'fallback', 'Blocked', False, 1),
                 (east, large, 'refused', 'Blocked', False, 1),
                 (east, large, 'refused', 'InternalError', False, 2),
                 (east, large, 'launched', '', False, 2),
                 (west, large, 'refused', 'UnauthorizedOperation', False, 3),
                 (east, small, 'refused', '', False, 4),
                 (east, large, 'launched', '', True, 4),
                 (east, large, 'refused', 'Blocked', False, 4),
                 (west, large, 'launched', '', True, 4),
                 (east, small, 'launched', '', True, 4),
                 (east, large, 'launched', '', True, 4),
                 (west, small, 'refused', 'Blocked', False, 4))
        for at, (region, size, result, code, confirmed, expected) in enumerate(cases, 100):
            with self.subTest(at=at, result=result, code=code):
                self.journal.append({'time': at, 'region': region, 'instance_type': size, 'result': result,
                                     'error_code': code, 'reason': 'Private diagnostic', 'launch_confirmed': confirmed})
                self.journal.watch()
                self.assertEqual(len(self.journal.notices), expected)
                alert = active.active().get(70)
                self.assertEqual(len(alert.notice.splitlines()) if alert else 0, expected)
        key = next(iter(self.journal.causes()))
        first, _, _, unknown = self.journal.notices
        self.assertEqual(first.text, "AWS did not start a test run. Cause: Private diagnostic (Blocked). "
                         + f"After the fix, run: ~/.claude/scripts/lib/py -m scripts.aws_target.launch_problems clear {key[:8]}.")
        self.assertIn("Cause: Private diagnostic.", unknown.text)
        self.assertEqual(len({notice.key for notice in self.journal.notices}), 4)
        self.assertEqual(active.active()[70].notice.splitlines()[0],
                         f"Private diagnostic (Blocked) · 4 · 1970-01-01 00:01:54 UTC · Sent to staff:{NOTICE_HOLDER.id} · {key[:8]}")

    def test_both_journals_share_the_refusal_and_fallback_cause(self) -> None:
        for index, code in enumerate(("UnauthorizedOperation", "NewServiceError", "Blocked"), 1):
            with store.locked_append(self.journal.directory / launch_watch.CPU_JOURNAL) as journal:
                store.append_locked(journal, {"time": index, "result": "refused",
                    "reason": f"An error occurred ({code}) when calling the RunInstances operation: denied"})
            self.journal.watch()
            self.assertEqual(len(self.journal.notices), index)
            for offer in ("m7a.4xlarge in us-east-2c", "c7a.8xlarge in us-west-2a"):
                self.journal.append({"time": index, "result": "fallback", "reason": f"{offer}: {code}"})
            self.journal.watch()
            self.assertEqual([cause["count"] for cause in self.journal.causes().values()], [1] * index)
            self.assertEqual(len(self.journal.notices), index)
        timeout = "Command 'ec2 run-instances' timed out after 30.0 seconds"
        self.journal.append({"time": 5, "result": "refused", "error_code": "TimeoutExpired",
                             "reason": f"TimeoutExpired: {timeout}"},
                            {"time": 6, "result": "fallback", "error_code": "Command", "reason": timeout})
        self.journal.watch()
        self.assertEqual(len(self.journal.notices), 4)
        self.assertIn("Cause: Command <word> timed out after 30.0 seconds.", self.journal.notices[-1].text)
        self.assertEqual([cause["count"] for cause in self.journal.causes().values()], [1, 1, 1, 2])

    def test_unknown_refusal_codes_stay_distinct(self) -> None:
        self.journal.append(launch_refusal(100, code="Denied"), launch_refusal(101, code="Rejected"))
        self.journal.watch()
        self.assertEqual([cause["error_code"] for cause in self.journal.causes().values()], ["Denied", "Rejected"])
        self.assertEqual(len(self.journal.notices), 2)

    def test_fallback_without_a_region_or_type(self) -> None:
        for count in (3, 4):
            self.journal.append({"time": count, "result": "fallback", "error_code": "The" if count == 3 else "",
                                 "reason": "The scaler service has no final result"},
                                {"time": count, "result": "fallback", "reason":
                                 f"AWS machine loss on {count} attempts; The Spot interruption retry limit is reached"})
            self.journal.watch()
            self.assertEqual(len(self.journal.notices), 2)
        self.assertEqual([cause["count"] for cause in self.journal.causes().values()], [2, 2])
        self.assertIn("The scaler service has no final result.", self.journal.notices[0].text)
        self.assertIn("AWS machine loss on 3 attempts; The Spot interruption retry limit is reached", self.journal.notices[1].text)

    def test_first_run_saves_the_end_and_skips_existing_rows(self) -> None:
        journal = self.journal.directory / launch_watch.JOURNAL
        (self.journal.directory / launch_watch.PROBLEMS).unlink()
        old = suite_refusal("merge-gate", 100)
        self.journal.append(old)
        with patch("scripts.aws_target.launch_watch.time.time", return_value=105):
            self.journal.watch()
        state = launch_watch.read_state(self.journal.directory)
        self.assertEqual(state["journal"]["offset"], journal.stat().st_size)
        self.assertEqual(state["causes"], {})
        self.assertEqual(self.journal.notices, [])

        new = launch_refusal(110)
        self.journal.append(new)
        self.journal.watch()
        _ = journal.rename(journal.with_suffix(".old"))
        self.journal.append(old, new)
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual((cause["count"], cause["first_at"]), (1, 110))
        self.assertEqual(len(self.journal.notices), 1)

    def test_upgrade_drops_saved_notices_with_an_unchanged_journal(self) -> None:
        self.journal.accept_notices = False
        self.journal.append(suite_refusal("merge-gate", 100))
        self.journal.watch()
        state = launch_watch.read_state(self.journal.directory)
        old_cause, = state["causes"].values()
        old_cause["pending_notice"] = "earlier-cause"
        del state["replay_after"]
        launch_watch.save_state(self.journal.directory, state)
        self.journal.notices.clear()
        self.journal.accept_notices = True

        self.journal.watch()
        self.journal.watch()
        self.assertEqual(self.journal.notices, [])
        saved = launch_watch.read_state(self.journal.directory)
        self.assertEqual(saved["journal"], state["journal"])
        cause, = saved["causes"].values()
        self.assertEqual(cause["count"], 1)
        self.assertNotIn("pending_notice", cause)

        self.journal.append({"time": 110, "result": "fallback", "error_code": "The",
                             "reason": "The result differs from the current attempt"})
        self.journal.watch()
        self.assertEqual(len(self.journal.notices), 1)
        self.assertIn("The result differs from the current attempt",
                      [cause["reason"] for cause in self.journal.causes().values()])

    def test_old_cause_gets_one_notice_only_when_it_recurs(self) -> None:
        self.journal.append(launch_refusal(100), suite_refusal("old", 101))
        self.journal.watch()
        state = launch_watch.read_state(self.journal.directory)
        path = self.journal.directory / launch_watch.OLD_PROBLEMS
        (self.journal.directory / launch_watch.PROBLEMS).unlink()
        key, other = state["causes"]
        cause = state["causes"].pop(key)
        cause["mark"] = {"kind": "bug", "item": "L1"}
        state["causes"]["old"] = cause
        echo: dict[str, object] = {"result": "fallback", "reason": "c7a.4xlarge in us-east-2c: AuthFailure"}
        state["causes"]["echo"] = {**cause, "sample": echo, "result": "fallback", "steps": ["trial"],
                                   "first_at": 90, "last_at": 105, "mark": {"kind": "bug", "item": "L2"}}
        for line in state["causes"].values():
            del line["delivery"]
        _ = path.write_text(json.dumps({**state, "streaks": {"us-east-2/m7a.4xlarge": {"pending_notice": "old"}}}))
        self.journal.notices.clear()
        with patch("scripts.aws_target.launch_watch.time.time", return_value=106):
            self.journal.watch()
        journal = self.journal.directory / launch_watch.JOURNAL
        _ = journal.rename(journal.with_suffix(".old"))
        self.journal.append(launch_refusal(103, code="Denied"))
        self.journal.watch()
        self.assertEqual(self.journal.notices, [])
        self.assertNotIn(70, active.active())
        self.journal.append(launch_refusal(110), launch_refusal(120))
        self.journal.watch()
        notice, = self.journal.notices
        self.assertIn(key[:8], notice.text)
        echo_key = sha256(json.dumps(("", echo["reason"])).encode()).hexdigest()
        self.assertEqual(set(self.journal.causes()), {key, other, echo_key})
        self.assertEqual(self.journal.causes()[echo_key]["count"], 1)
        merged = self.journal.causes()[key]
        self.assertEqual((merged["count"], merged["first_at"], merged["last_at"]), (3, 100, 120))
        self.assertEqual(merged["steps"], [])
        self.assertEqual(merged.get("mark"), {"kind": "bug", "item": "L1"})
        self.assertEqual(len(active.active()[70].notice.splitlines()), 1)
        self.assertNotIn('"streaks"', (self.journal.directory / launch_watch.PROBLEMS).read_text())

    def test_aws_call_groups_request_details_by_operation(self) -> None:
        for index, retries in enumerate(("", " (reached max retries: 2)")):
            header = "aws: [ERROR]: An error occurred (UnauthorizedOperation) when calling the RunInstances operation"
            self.journal.append({
                **launch_refusal(100 + index, code="UnauthorizedOperation"),
                "reason": (f"{header}{retries}: User is not authorized. Request ID: fixture-{index}. "
                           + f"Encoded authorization failure message: fixture-message-{index}"),
            })
            self.journal.watch()
        cause, = self.journal.causes().values()
        notice, = self.journal.notices
        self.assertEqual((cause["reason"], cause["count"]), ("RunInstances", 2))
        self.assertIn("RunInstances (UnauthorizedOperation). After the fix, run:", notice.text)
        self.assertNotIn("fixture-", notice.text)

        self.journal.append({
            **launch_refusal(102, code="UnauthorizedOperation"),
            "reason": "An error occurred (UnauthorizedOperation) when calling the DescribeInstances operation: fixture",
        })
        self.journal.watch()
        self.assertEqual(len(self.journal.causes()), 2)
        self.assertEqual(len(self.journal.notices), 2)

    def test_replay_groups_suite_refusals_and_skips_capacity_and_success(self) -> None:
        sample = suite_refusal("merge-gate", 100)
        self.journal.append(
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
            {"time": 133, "result": "fallback", "reason": "cloud gates are off (check the switch)"},
            {"time": 135, "result": "fallback",
             "reason": "The AWS scaler is cloud gates are off (check the switch and lane in build_targets.conf)"},
            {"time": 134, "result": "fallback", "reason": "AWS machine loss on 3 attempts; daily_limit"},
        )
        self.journal.watch()
        self.assertEqual(self.journal.causes(), {})
        self.assertEqual(self.journal.notices, [])
        self.journal.append(
            sample, suite_refusal("targeted-test", 110, step="test_named"),
        )
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual((cause["count"], cause["first_at"], cause["last_at"]), (2, 100, 110))
        self.assertEqual(cause["sample"], sample)
        self.assertEqual(cause.get("unit"), "aws")
        self.assertEqual(cause["reason"], "<word> is not a valid SuiteMode")
        self.assertEqual(cause["steps"], ["merge_gate", "test_named"])
        self.assertEqual(len(self.journal.notices), 1)

        self.journal.append(suite_refusal("another-suite", 130, step="test_named"))
        self.journal.watch()
        self.journal.watch()
        updated, = self.journal.causes().values()
        self.assertEqual((updated["count"], updated["last_at"]), (3, 130))
        self.assertEqual(len(self.journal.notices), 1)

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
        del cause["delivery"]
        launch_watch.save_state(self.journal.directory, state)

        self.journal.append(suite_refusal("test-named", 110))
        with patch("scripts.aws_target.launch_watch.time.time", return_value=105):
            self.journal.watch()
        path = self.journal.directory / launch_watch.JOURNAL
        _ = path.rename(path.with_suffix(".old"))
        self.journal.append(row, suite_refusal("test-named", 110))
        self.journal.watch()
        updated, = self.journal.causes().values()
        self.assertEqual((updated["count"], updated["last_at"]), (2, 110))
        self.assertEqual(len(self.journal.notices), 2)

    def test_refill_checks_the_last_4096_bytes_at_the_same_offset(self) -> None:
        journal = self.journal.directory / launch_watch.JOURNAL
        first = json.dumps({"time": 90, "result": "launched"}).encode().ljust(1500, b" ") + b"\n"
        prefix = json.dumps({"time": 100, "result": "launched"}).encode().ljust(500, b" ") + b"\n"
        tail = json.dumps({"time": 110, "result": "launched", "evidence": "x" * 3000}).encode() + b"\n"
        saved_bytes = first + prefix + tail
        _ = journal.write_bytes(saved_bytes)
        self.journal.watch()
        self.assertEqual(self.journal.notices, [])
        state = launch_watch.read_state(self.journal.directory)
        self.assertEqual(state["journal"].get("anchor"), sha256(saved_bytes[-4096:]).hexdigest())

        refusal = json.dumps(suite_refusal("merge-gate", 100)).encode().ljust(500, b" ") + b"\n"
        _ = journal.write_bytes(first + refusal + tail)
        self.journal.watch()
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual(cause["count"], 1)
        self.assertEqual(len(self.journal.notices), 1)

    def test_old_code_changes_neither_the_state_nor_the_alert(self) -> None:
        self.journal.append(launch_refusal(100))
        self.journal.watch()
        state, alert = launch_watch.read_state(self.journal.directory), active.active()[70]

        self.watch_with_old_code()
        self.journal.watch()
        self.assertEqual(launch_watch.read_state(self.journal.directory), state)
        self.assertEqual(active.active()[70], alert)
        self.assertEqual(len(self.journal.notices), 1)

    def test_failure_that_old_code_read_first_gets_one_notice(self) -> None:
        self.journal.append(launch_refusal(100))
        self.watch_with_old_code()
        self.journal.watch()
        self.journal.watch()
        cause, = self.journal.causes().values()
        self.assertEqual((cause["count"], cause["last_at"]), (1, 100))
        notice, = self.journal.notices
        self.assertIn("AuthFailure", notice.text)
        self.assertIn("AuthFailure", active.active()[70].notice)

    def test_only_one_of_two_starts_reads_the_old_file(self) -> None:
        self.journal.append(launch_refusal(100))
        self.journal.watch()
        path = self.journal.directory / launch_watch.PROBLEMS
        old = path.rename(path.with_name(launch_watch.OLD_PROBLEMS))
        saved = old.read_bytes()
        save, saves = launch_watch.save_state, list[launch_watch.WatchState]()

        def save_during_second_start(directory: Path, state: launch_watch.WatchState) -> None:
            self.journal.watch()
            self.assertFalse(path.exists())
            saves.append(state)
            save(directory, state)

        with patch("scripts.aws_target.launch_watch.save_state", save_during_second_start):
            self.journal.watch()
            _ = old.write_text("old code changed this file")
            self.journal.watch()
        self.assertEqual(len(saves), 1)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(len(self.journal.notices), 1)

    def test_state_in_an_unknown_form_stays_unchanged(self) -> None:
        self.journal.append(launch_refusal(100))
        self.journal.watch()
        path = self.journal.directory / launch_watch.PROBLEMS
        state = launch_watch.read_state(self.journal.directory)
        key, = state["causes"]
        self.journal.append(launch_refusal(110, code="Denied"))
        forms: tuple[tuple[str, dict[str, object]], ...] = (
            ("new field", {**state, "later": 1}),
            ("new cause field", {**state, "causes": {key: {**state["causes"][key], "later": 1}}}),
            ("new type", {**state, "journal": 1}))
        for name, form in forms:
            with self.subTest(name), redirect_stderr(StringIO()) as errors:
                _ = path.write_text(json.dumps(form))
                saved = path.read_bytes()
                self.journal.watch()
                self.assertIn("AWS launch watch: cannot read the state: ", errors.getvalue())
                self.assertEqual(launch_problems.main(["clear", key]), 1)
                self.assertEqual(path.read_bytes(), saved)
                self.assertEqual(len(self.journal.notices), 1)

    def watch_with_old_code(self) -> None:
        """Save the old file at the journal end without deliveries and end the alert, as an old branch does."""
        state = launch_watch.read_state(self.journal.directory)
        end = (self.journal.directory / launch_watch.JOURNAL).stat().st_size
        causes = {key: {name: value for name, value in cause.items() if name != "delivery"}
                  for key, cause in state["causes"].items()}
        _ = (self.journal.directory / launch_watch.OLD_PROBLEMS).write_text(json.dumps(
            {**state, "journal": {**state["journal"], "offset": end, "size": end}, "causes": causes, "streaks": {}}))
        active.clear(70)

    def test_saved_cause_and_notice_redact_aws_identifiers(self) -> None:
        self.journal.append({**launch_refusal(100),
                             "reason": "Account 123456789012 cannot use ami-0123456789abcdef0",
                             "sample_only": "private detail", "details": [{"account": 987654321098, "image": "ami-12345678"}]})
        self.journal.watch()
        notice, = self.journal.notices
        self.assertIn("Account [redacted] cannot use [redacted] (AuthFailure). After the fix, run:", notice.text)
        saved = (self.journal.directory / launch_watch.PROBLEMS).read_text()
        self.assertIn("Account [redacted] cannot use [redacted]", saved)
        for text in ("123456789012", "ami-0123456789abcdef0", "987654321098", "ami-12345678"):
            self.assertNotIn(text, notice.text)
            self.assertNotIn(text, saved)
        self.assertNotIn("private detail", notice.text)
        cause, = self.journal.causes().values()
        self.assertEqual(cause["sample"]["details"], [{"account": "[redacted]", "image": "[redacted]"}])

    def test_sample_submits_the_watch_without_waiting_for_notices(self) -> None:
        self.journal.append(suite_refusal("merge-gate", 100))
        with patch("scripts.aws_target.launch_watch.subprocess.run") as run:
            launch_watch.start(self.journal.directory)
        run.assert_called_once()
        command = cast(list[str], run.call_args.args[0])
        self.assertEqual(command[:6], ["systemd-run", "--user", "--collect", "--no-block", "--quiet", "--"])
        self.assertEqual(command[-3:], ["-m", "scripts.aws_target.launch_watch", str(self.journal.directory)])
        self.assertNotIn("timeout", run.call_args.kwargs)
        self.assertEqual(self.journal.causes(), {})

    def test_notices_send_in_order_and_leave_state_available(self) -> None:
        self.journal.append(launch_refusal(100, code="Blocked"), launch_refusal(101, region="us-west-2"))

        def send(receiver: str, text: str, key: str) -> bool:
            with exclusive(self.journal.directory / launch_watch.PROBLEMS_LOCK, wait=False) as lock:
                self.assertIs(lock, LockResult.ACQUIRED)
                causes = self.journal.causes()
                pending = [cause for cause in causes.values() if "pending_notice" in cause]
                self.assertEqual(len(pending), 2 - len(self.journal.notices))
            self.journal.watch()
            return self.journal.send(receiver, text, key)

        launch_watch.watch_once(self.journal.directory, send=send)
        first, second = self.journal.notices
        self.assertIn("Blocked", first.text)
        self.assertIn("AuthFailure", second.text)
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
        self.journal.append(launch_refusal(100))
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
        self.journal.append(launch_refusal(100))
        with (patch("scripts.aws_target.launch_watch.send_budget.seconds", return_value=9) as budget,
              patch("scripts.aws_target.launch_watch.session_send_argv", return_value=["send.py"]),
              patch("scripts.aws_target.launch_watch.subprocess.run", side_effect=subprocess.TimeoutExpired("send.py", 9)) as run):
            launch_watch.watch_once(self.journal.directory)
        budget.assert_called_once_with()
        self.assertEqual(cast(object, run.call_args.kwargs["timeout"]), 9)
        cause, = self.journal.causes().values()
        self.assertIn("pending_notice", cause)

    def test_notice_uses_the_duty_in_aws_target_config(self) -> None:
        _ = write_config_fixture(self.journal.config / "aws_target.conf", "notification_recipient=aws-cost-changes\n")
        self.journal.append(launch_refusal(100))
        self.journal.watch()
        notice, = self.journal.notices
        self.assertEqual(notice.receiver, f"staff:{COST_HOLDER.id}")

    def test_missing_duty_sends_the_notice_to_the_console_owner(self) -> None:
        _ = write_config_fixture(self.journal.config / "console.conf", f"owner.default={COST_HOLDER.name}\n")
        self.journal.append(launch_refusal(100))
        with staff.supplied_snapshot(staff.StaffSnapshot((COST_HOLDER,))):
            self.journal.watch()
        notice, = self.journal.notices
        self.assertEqual(notice.receiver, f"staff:{COST_HOLDER.id}")
        self.assertTrue(notice.text.startswith("No staff row holds aws-notices;"))
        self.assertIn("AWS did not start a test run.", notice.text)

    def test_unavailable_route_keeps_the_same_notice_pending(self) -> None:
        settings = self.journal.config / "aws_target.conf"
        _ = write_config_fixture(self.journal.config / "console.conf", "owner.default=absent-owner\n")
        self.journal.append(launch_refusal(100))
        with staff.supplied_snapshot(staff.StaffSnapshot(())), redirect_stderr(StringIO()) as errors:
            self.journal.watch()
        line, = errors.getvalue().splitlines()
        self.assertIn("no unique staff row", line)
        cause, = self.journal.causes().values()
        assert "pending_notice" in cause
        token = cause["pending_notice"]
        self.assertEqual(self.journal.notices, [])

        _ = write_config_fixture(settings, "notification_recipient=invalid-duty\n")
        with redirect_stderr(StringIO()) as errors:
            self.journal.watch()
        line, = errors.getvalue().splitlines()
        self.assertIn("unknown staff duty", line)
        cause, = self.journal.causes().values()
        self.assertEqual(cause.get("pending_notice"), token)
        self.assertEqual(self.journal.notices, [])

        _ = write_config_fixture(settings, "notification_recipient=aws-notices\n")
        self.journal.watch()
        notice, = self.journal.notices
        self.assertEqual(notice.key, token)
        cause, = self.journal.causes().values()
        self.assertNotIn("pending_notice", cause)

    def test_switch_off_defers_a_notice_until_the_next_occurrence(self) -> None:
        self.journal.accept_notices = False
        self.journal.append(suite_refusal("suite", 90))
        self.journal.watch()
        self.journal.notices.clear()
        self.journal.accept_notices = True
        _ = write_config_fixture(self.journal.config / "alerts.conf", "off=70\n")
        self.journal.append(launch_refusal(100))
        self.journal.watch()
        _ = write_config_fixture(self.journal.config / "alerts.conf", "off=none\n")
        self.journal.watch()
        self.assertEqual(self.journal.notices, [])
        self.journal.append(launch_refusal(110))
        self.journal.watch()
        self.assertEqual(len(self.journal.notices), 1)
        self.assertIn("AuthFailure", self.journal.notices[0].text)
        self.journal.append(suite_refusal("suite", 120))
        self.journal.watch()
        self.assertEqual(len(self.journal.notices), 2)
        self.assertEqual([cause["count"] for cause in self.journal.causes().values()], [2, 2])

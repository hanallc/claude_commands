"""Check producer batch recovery with private state."""
from __future__ import annotations

from contextlib import AbstractContextManager, redirect_stderr
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Callable, TextIO, cast, final, override
import unittest
from unittest import mock

from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold
from scripts.production import staff

FIRST_AT = datetime(2026, 11, 30, 7, tzinfo=timezone.utc).timestamp()
STAFF_ID = staff.StaffId("producer-fixed")
BATCH_KEY = review_hold.ProducerBatchKey(str(STAFF_ID))


@dataclass(frozen=True)
class TimerCallback:
    arguments: list[str]
    unit: str
    callback: list[str]


@dataclass(frozen=True)
class FakeProducerTimers:
    root: Path

    def install(self, binaries: Path) -> None:
        script = (
            f"#!{sys.executable}\n"
            + """\
import json, sys
from pathlib import Path

root = Path.home()
args = sys.argv[1:]
command = Path(sys.argv[0]).name
with (root / "producer-timers").open("a") as log:
    log.write(json.dumps([command, *args]) + "\\n")
if command == "systemd-run":
    if (root / "refuse-producer-timer").exists():
        print("Fixture cannot start the timer.", file=sys.stderr)
        sys.exit(1)
    unit = next(arg.split("=", 1)[1] for arg in args if arg.startswith("--unit="))
    (root / (unit + ".timer")).touch()
else:
    timer = root / args[-1]
    if "stop" in args:
        timer.unlink(missing_ok=True)
    elif "is-active" in args:
        print("active" if timer.is_file() else "inactive")
        sys.exit(0 if timer.is_file() else 3)
    elif "show" in args:
        print("active" if timer.is_file() else "inactive")
    else:
        sys.exit(2)
"""
        )
        for name in ("systemd-run", "systemctl"):
            target = binaries / name
            _ = target.write_text(script, encoding="utf-8")
            target.chmod(0o755)

    def callbacks(self) -> list[TimerCallback]:
        log = (self.root / "producer-timers").read_text(encoding="utf-8")
        callbacks: list[TimerCallback] = []
        for line in log.splitlines():
            args = cast(list[str], json.loads(line))
            if args[0] == "systemd-run" and "release-producer-batch" in args:
                unit = next(arg.removeprefix("--unit=") for arg in args if arg.startswith("--unit="))
                callbacks.append(TimerCallback(args, unit, args[args.index("release-producer-batch"):]))
        return callbacks

    def stop(self, callback: TimerCallback) -> None:
        (self.root / f"{callback.unit}.timer").unlink(missing_ok=True)

    def active_callbacks(self) -> list[TimerCallback]:
        return [callback for callback in self.callbacks() if (self.root / f"{callback.unit}.timer").is_file()]


def write_legacy_hold(root: Path, session: str, at: float, *, report_for: str = "") -> tuple[str, str]:
    """Write the two pending sections used by the former review hold."""
    path = root / ".local/state/adhoc_review/.holds" / f"{session}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    label = report_for or session
    first = f"Legacy reserved report for {label}."
    second = f"Legacy waiting report for {label}."
    _ = path.write_text(json.dumps({
        "last_activity": at,
        "reserved": [{"sender": "impl", "sent": at, "text": first, "native_id": "session:impl"}],
        "messages": [{"sender": "test", "sent": at + 1, "text": second, "native_id": "session:test"}],
        "release_pending": True,
    }), encoding="utf-8")
    return first, second


@final
class TimerHost:
    platform = "linux"
    executable = sys.executable

    @property
    def stderr(self) -> TextIO:
        return sys.stderr


def use_local_timer() -> AbstractContextManager[object]:
    """Use the local fake timer on each test machine."""
    return mock.patch.object(review_hold, "sys", TimerHost())


@final
class ProducerBatchTests(unittest.TestCase):
    root: Path = Path()
    clock: float = FIRST_AT

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / "config"
        binaries = self.root / "bin"
        binaries.mkdir()
        FakeProducerTimers(self.root).install(binaries)
        _ = self.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, {
            "HOME": str(self.root), "CONF_DIR": str(config), "USER_ZONE": "UTC",
            "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
        })))
        _ = self.enterContext(use_local_timer())
        _ = self.enterContext(mock.patch.object(review_hold, "time", side_effect=lambda: self.clock))
        _ = write_config_fixture(config / "send.conf", "producer_batch_minutes=1")

    def reserve(self, at: float) -> review_hold.ProducerBatch | review_hold.NoProducerBatch:
        self.clock = at
        with review_hold.pause_lock(STAFF_ID):
            return review_hold.reserve_producer_batch(BATCH_KEY, at)

    def test_early_timer_reschedules_after_a_typed_input_moves_the_time(self) -> None:
        message = review_hold.ReviewMessage("impl", FIRST_AT, "Saved report.")
        _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)
        refusal = self.root / "refuse-producer-timer"
        refusal.touch()
        self.clock = FIRST_AT + 20
        with redirect_stderr(io.StringIO()) as errors:
            review_hold.record_user_prompt(BATCH_KEY, FIRST_AT + 20)
        self.assertIn("producer batch timer:", errors.getvalue())
        refusal.unlink()
        timers = FakeProducerTimers(self.root)
        before = timers.callbacks()
        self.assertIs(self.reserve(FIRST_AT + 60), review_hold.NoProducerBatch.EMPTY)
        callback, = timers.callbacks()[len(before):]
        self.assertEqual(callback.callback, ["release-producer-batch", "producer-fixed", callback.unit])
        self.assertIs(self.reserve(FIRST_AT + 79), review_hold.NoProducerBatch.EMPTY)
        batch = self.reserve(FIRST_AT + 80)
        assert isinstance(batch, review_hold.ProducerBatch)
        self.assertEqual(batch.messages, (message,))

    def test_release_retry_keeps_one_section_and_preserves_sender_details(self) -> None:
        first = review_hold.ReviewMessage("Lee · test", FIRST_AT, "First report.\nMore detail.", "session:lee")
        second = review_hold.ReviewMessage("Pat · build", FIRST_AT + 1, "Second report.", "codex:pat")
        for message in (first, second):
            _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)

        released = FIRST_AT + 60
        batch = self.reserve(released)
        assert isinstance(batch, review_hold.ProducerBatch)
        path = review_hold.held_file(BATCH_KEY)
        path.mkdir(parents=True)
        with self.assertRaises(IsADirectoryError):
            _ = review_hold.file_release(BATCH_KEY, batch, released)
        path.rmdir()

        self.assertEqual(self.reserve(released + 1), batch)
        first_notice = review_hold.file_release(BATCH_KEY, batch, released + 1)
        second_notice = review_hold.file_release(BATCH_KEY, batch, released + 2)
        self.assertEqual(first_notice, second_notice)
        self.assertIn(str(path), first_notice)
        saved = path.read_text(encoding="utf-8")
        self.assertEqual(saved.count("Released at"), 1)
        self.assertEqual(saved.count("First report."), 1)
        self.assertEqual(saved.count("Second report."), 1)
        self.assertIn("1. Lee · test\n   Sent: 07:00 UTC\n   Sender native id: session:lee\n"
                      + "   First report.\n   More detail.", saved)
        self.assertIn("2. Pat · build\n   Sent: 07:00 UTC\n   Sender native id: codex:pat\n   Second report.", saved)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        review_hold.settle_producer_batch(BATCH_KEY, batch, released + 2, review_hold.BatchSettlement.ACCEPTED)
        self.assertIs(self.reserve(released + 3), review_hold.NoProducerBatch.EMPTY)

    def test_typed_input_during_release_moves_only_the_next_batch(self) -> None:
        first = review_hold.ReviewMessage("impl", FIRST_AT, "Report in flight.")
        _ = review_hold.keep_producer_message(BATCH_KEY, first, urgent=False)
        batch = self.reserve(FIRST_AT + 60)
        assert isinstance(batch, review_hold.ProducerBatch)
        second = review_hold.ReviewMessage("test", FIRST_AT + 61, "Report for the next group.")
        _ = review_hold.keep_producer_message(BATCH_KEY, second, urgent=False)
        with mock.patch.object(subprocess, "Popen"):
            review_hold.record_user_prompt(BATCH_KEY, FIRST_AT + 80)
        self.assertEqual(self.reserve(FIRST_AT + 81), batch)
        self.assertEqual(batch.messages, (first,))
        review_hold.settle_producer_batch(BATCH_KEY, batch, FIRST_AT + 81, review_hold.BatchSettlement.ACCEPTED)
        self.assertIs(self.reserve(FIRST_AT + 139), review_hold.NoProducerBatch.EMPTY)
        later = self.reserve(FIRST_AT + 140)
        assert isinstance(later, review_hold.ProducerBatch)
        self.assertEqual(later.messages, (second,))

    def test_showrunner_messages_wait_only_for_typed_input(self) -> None:
        wait = review_hold.BatchWait.WHILE_TYPING
        self.assertIs(review_hold.batch_wait("showrunner"), wait)
        self.assertIs(review_hold.batch_wait("unit"), review_hold.NoBatchWait.DIRECT)
        self.assertFalse(review_hold.typing_recent(BATCH_KEY, FIRST_AT))
        # No message waits and no group is due, so neither input starts a release process.
        review_hold.record_user_prompt(BATCH_KEY, FIRST_AT)
        self.assertTrue(review_hold.typing_recent(BATCH_KEY, FIRST_AT + 59))
        self.assertFalse(review_hold.typing_recent(BATCH_KEY, FIRST_AT + 60))
        message = review_hold.ReviewMessage("impl", FIRST_AT + 30, "Report while nate types.")
        # The kept message does not move the time: the group is due one window after the input.
        self.assertEqual(review_hold.keep_producer_message(BATCH_KEY, message, urgent=False, wait=wait),
                         review_hold.ProducerReleaseTime(FIRST_AT + 60))
        review_hold.record_user_prompt(BATCH_KEY, FIRST_AT + 50)
        self.assertIs(self.reserve(FIRST_AT + 109), review_hold.NoProducerBatch.EMPTY)
        batch = self.reserve(FIRST_AT + 110)
        assert isinstance(batch, review_hold.ProducerBatch)
        self.assertEqual(batch.messages, (message,))

    def test_showrunner_group_with_no_typed_input_is_due_at_once(self) -> None:
        message = review_hold.ReviewMessage("impl", FIRST_AT, "Report with no input on record.")
        self.assertEqual(review_hold.keep_producer_message(BATCH_KEY, message, urgent=False,
                                                           wait=review_hold.BatchWait.WHILE_TYPING),
                         review_hold.ProducerReleaseTime(FIRST_AT))
        batch = self.reserve(FIRST_AT)
        assert isinstance(batch, review_hold.ProducerBatch)
        self.assertEqual(batch.messages, (message,))

    def test_first_staff_read_moves_the_legacy_hold_once(self) -> None:
        session = "current-session"
        reports = write_legacy_hold(self.root, session, FIRST_AT)
        path = self.root / ".local/state/adhoc_review/.holds" / f"{session}.json"
        self.assertFalse(BATCH_KEY.state_path.exists())
        self.assertTrue(review_hold.import_legacy_review(BATCH_KEY, session, release_now=True))
        self.assertFalse(path.exists())
        self.assertTrue(review_hold.import_legacy_review(BATCH_KEY, session, release_now=True))
        batch = self.reserve(FIRST_AT)
        assert isinstance(batch, review_hold.ProducerBatch)
        self.assertEqual(tuple(item.text for item in batch.messages), reports)

    def test_sweep_moves_a_legacy_hold_when_its_member_appears_in_a_later_snapshot(self) -> None:
        first = staff.StaffRow(STAFF_ID, "producer", "Planner", staff.StaffRoot(),
                               current_session=staff.StaffId("current-session"))
        later_id = staff.StaffId("later-fixed")
        later = staff.StaffRow(later_id, "producer", "Director", staff.StaffRoot(),
                               current_session=staff.StaffId("later-current"))
        first_reports = write_legacy_hold(self.root, first.id, FIRST_AT)
        later_reports = write_legacy_hold(self.root, later.id, FIRST_AT)
        holds = self.root / ".local/state/adhoc_review/.holds"
        later_batch_key = review_hold.BatchRecipientKey(later.id)

        _ = review_hold.sweep_legacy_reviews(lambda: staff.StaffSnapshot((first,)))
        self.assertFalse((holds / f"{first.id}.json").exists())
        self.assertTrue((holds / f"{later.id}.json").exists())
        self.assertFalse(later_batch_key.state_path.exists())
        for _ in range(2):
            _ = review_hold.sweep_legacy_reviews(lambda: staff.StaffSnapshot((first, later)))

        self.assertFalse((holds / f"{later.id}.json").exists())
        for key, reports in ((BATCH_KEY, first_reports), (later_batch_key, later_reports)):
            with review_hold.pause_lock(staff.StaffId(key.value)):
                batch = review_hold.reserve_producer_batch(key, FIRST_AT, force=True, schedule=False)
            assert isinstance(batch, review_hold.ReservedMessageBatch)
            self.assertEqual(tuple(item.text for item in batch.messages), reports)

    def test_session_start_requests_release_for_the_current_producer(self) -> None:
        before = staff.StaffRow(STAFF_ID, "producer", "Planner", staff.StaffRoot(),
                                current_session=staff.StaffId("before-clear"))
        after = staff.StaffRow(STAFF_ID, "producer", "Planner", staff.StaffRoot(),
                               current_session=staff.StaffId("after-clear"))
        message = review_hold.ReviewMessage("impl", FIRST_AT, "Report before clear.")
        _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        payload = json.dumps({"session_id": after.current_session, "source": "clear",
                              "hook_event_name": "SessionStart"})
        timers = FakeProducerTimers(self.root)
        for row, offset, stopped, releases in (
            (before, 60, False, False),
            (after, 59, False, False),
            (after, 59, True, False),
            (after, 60, False, True),
        ):
            with (self.subTest(session=row.current_session, offset=offset, stale_timer=stopped),
                  mock.patch("sys.stdin", io.StringIO(payload)),
                  mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,)))):
                launch = mock.Mock()
                process = SimpleNamespace(run=subprocess.run, Popen=launch, DEVNULL=subprocess.DEVNULL,
                                          TimeoutExpired=subprocess.TimeoutExpired)
                self.clock = FIRST_AT + offset
                original, = timers.active_callbacks()
                if stopped:
                    timers.stop(original)
                with mock.patch.object(review_hold, "subprocess", process):
                    main()
                if stopped:
                    replacement, = timers.active_callbacks()
                    self.assertNotEqual(replacement.unit, original.unit)
                if releases:
                    launch.assert_called_once()
                    command = cast(list[str], launch.call_args.args[0])
                    self.assertEqual(command[-2:], ["release-producer-batch", str(STAFF_ID)])
                else:
                    launch.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()

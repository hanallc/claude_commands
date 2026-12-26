"""Check producer batch recovery with private state."""
from __future__ import annotations

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import random
import runpy
import shutil
import stat
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Callable, TextIO, cast, final, override
import unittest
from unittest import mock

from scripts.lib import process_stop
from scripts.lib.atomic_file import prepared_replacement, write_text_atomic
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id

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
    if unit.startswith("director-group-retry-") and any((root / (unit + end)).exists() for end in (".timer", ".running")):
        sys.exit(1)
    (root / (unit + ".timer")).write_text(" ".join(args))
    start = next(index for index, arg in enumerate(args) if not arg.startswith("--"))
    (root / (unit + ".service")).write_text(" ".join(args[start:]))
    if (root / "other-caller-won").exists():
        sys.exit(1)
else:
    timer = root / args[-1]
    if timer.name.startswith("director-group-recovery-") and (root / "unknown-state").exists() and "stop" not in args:
        sys.exit(1)
    if "stop" in args:
        if (root / "stop-failed").exists():
            sys.exit(1)
        timer.unlink(missing_ok=True)
    elif "is-active" in args:
        print("active" if timer.is_file() else "inactive")
        sys.exit(0 if timer.is_file() else 3)
    elif "show" in args:
        if (root / "read-failed").exists():
            sys.exit(1)
        if "*" in timer.name:
            print("\\n\\n".join(f"Id={match.name}\\nActiveState=active" for match in root.glob(timer.name)))
        else:
            print("ActiveState=" + ("active" if timer.exists() else "inactive"))
    else:
        sys.exit(2)
"""
        )
        for name in ("systemd-run", "systemctl"):
            target = binaries / name
            _ = target.write_text(script, encoding="utf-8")
            target.chmod(0o755)

    def callbacks(self, *, include_scan: bool = False) -> list[TimerCallback]:
        log = (self.root / "producer-timers").read_text(encoding="utf-8")
        callbacks: list[TimerCallback] = []
        for line in log.splitlines():
            args = cast(list[str], json.loads(line))
            actions = {"release-producer-batch", "_recover-director-groups"}
            if include_scan:
                actions.update(("_scan-director-groups", "_retry-director-groups"))
            action = next((arg for arg in args if arg in actions), "")
            if args[0] != "systemd-run":
                continue
            if action:
                callback = args[args.index(action):]
            else:
                shell = next((index for index, arg in enumerate(args)
                              if Path(arg).name == "director_group_recovery.sh"), None)
                if shell is None:
                    continue
                argument = args[shell + 1]
                if argument in ("--scan", "--retry"):
                    if not include_scan:
                        continue
                    callback = ["_retry-director-groups" if argument == "--retry" else "_scan-director-groups"]
                else:
                    callback = ["_recover-director-groups", argument]
            unit = next(arg.removeprefix("--unit=") for arg in args if arg.startswith("--unit="))
            callbacks.append(TimerCallback(args, unit, callback))
        return callbacks

    def stop(self, callback: TimerCallback) -> None:
        (self.root / f"{callback.unit}.timer").unlink(missing_ok=True)

    def active_callbacks(self, *, include_scan: bool = False) -> list[TimerCallback]:
        active = {callback.unit: callback for callback in self.callbacks(include_scan=include_scan)
                  if (self.root / f"{callback.unit}.timer").is_file()}
        return list(active.values())


def write_legacy_hold(path: Path, at: float, *, report_for: str = "") -> tuple[str, str]:
    """Write the two pending sections used by the former review hold."""
    path.parent.mkdir(parents=True, exist_ok=True)
    label = report_for or path.stem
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


@contextmanager
def held_release_inbox(root: Path) -> Generator[Path]:
    """Keep requests in a private inbox without starting a worker."""
    with mock.patch.object(review_hold, "message_state_directory", return_value=root / "message"):
        inbox = review_hold.release_inbox()
        with (inbox / "owner").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield inbox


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
            "HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
            "CONF_DIR": str(config), "USER_ZONE": "UTC",
            "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
        })))
        _ = self.enterContext(use_local_timer())
        _ = self.enterContext(mock.patch.object(review_hold, "time", side_effect=lambda: self.clock))
        _ = write_config_fixture(config / "send.conf", "producer_batch_minutes=1")

    def test_standalone_holder_releases_the_group_before_it_changes_state(self) -> None:
        key = review_hold.BatchRecipientKey.director("recipient")
        sender = self.root / "send.py"
        _ = sender.write_text(
            f"import sys\nsys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
            + """\
from pathlib import Path
from scripts.message import review_hold

_, command, session, option, identity = sys.argv
assert command == "release-director-batch" and option == "--under-lock"

def release(conversation):
    key = review_hold.BatchRecipientKey.director(conversation)
    with review_hold.try_director_release_locks(), review_hold.director_release_lock(identity, key, wake_on_unlock=False):
        (Path.home() / "released").write_text(conversation)

review_hold.release_marked_group = release
review_hold.release_under_lock(identity, session, sys.stdin.fileno())
""")
        with (mock.patch.object(review_hold, "__file__", str(sender)),
              mock.patch.object(review_hold, "release_marked_group", None),
              mock.patch.object(review_hold, "_start_release") as wake):
            with review_hold.try_pause_lock(STAFF_ID) as held:
                self.assertTrue(held)
                with (self.assertRaises(review_hold.DirectorReleaseLockBusy),
                      review_hold.try_director_release_locks(),
                      review_hold.director_release_lock(STAFF_ID, key, wake_on_unlock=True)):
                    self.fail("The holder still owns the lock.")
            wake.reset_mock()
            with review_hold.pause_lock(STAFF_ID):
                self.assertEqual((self.root / "released").read_text(), "recipient")
                with review_hold.try_pause_lock(STAFF_ID) as acquired:
                    self.assertFalse(acquired)
            wake.assert_not_called()

    def reserve(self, at: float) -> review_hold.ProducerBatch | review_hold.NoProducerBatch:
        self.clock = at
        with review_hold.pause_lock(STAFF_ID):
            return review_hold.reserve_producer_batch(BATCH_KEY, at)

    def test_producer_notice_uses_the_rounded_promise_after_reservation(self) -> None:
        message = review_hold.ReviewMessage("impl", FIRST_AT + 1, "Saved report.")
        _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)
        _ = self.reserve(FIRST_AT + 61)
        self.assertEqual(review_hold.overdue_messages(BATCH_KEY, FIRST_AT + 179)[1], ())
        self.assertEqual(review_hold.overdue_messages(BATCH_KEY, FIRST_AT + 180)[1], (message,))

    def test_human_prompts_move_the_late_notice_with_the_pending_group(self) -> None:
        message = review_hold.ReviewMessage("impl", FIRST_AT, "Saved report.")
        _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)
        for offset in (40, 80, 120):
            self.clock = FIRST_AT + offset
            review_hold.record_user_prompt(BATCH_KEY, self.clock)
        self.assertEqual(review_hold.overdue_messages(BATCH_KEY, FIRST_AT + 180)[1], ())
        _ = self.reserve(FIRST_AT + 180)
        review_hold.record_user_prompt(BATCH_KEY, FIRST_AT + 200)
        self.assertEqual(review_hold.overdue_messages(BATCH_KEY, FIRST_AT + 239)[1], ())
        self.assertEqual(review_hold.overdue_messages(BATCH_KEY, FIRST_AT + 240)[1], (message,))

    def test_early_timer_reschedules_after_a_typed_input_moves_the_time(self) -> None:
        message = review_hold.ReviewMessage("impl", FIRST_AT, "Saved report.")
        _ = review_hold.keep_producer_message(BATCH_KEY, message, urgent=False)
        refusal = self.root / "refuse-producer-timer"
        refusal.touch()
        self.clock = FIRST_AT + 20
        with redirect_stderr(io.StringIO()) as errors, mock.patch.object(review_hold, "_start_release"):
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

    def director_config(self, limit: int) -> None:
        _ = write_config_fixture(self.root / "config" / "send.conf",
                                 f"producer_batch_minutes=1\nsession_batch_minutes=1\ndirector_batch_bytes={limit}")

    def test_a_director_group_takes_an_exact_fit_and_refuses_one_byte_more(self) -> None:
        key = review_hold.BatchRecipientKey.director("director-session")
        first = review_hold.ReviewMessage("unit · build", FIRST_AT, "First report.", "session:a")
        second = review_hold.ReviewMessage("ünit · résumé 完了", FIRST_AT + 1, "Grüße — 完了", "session:b")
        size = review_hold.director_batch_notice_bytes((first, second))
        self.director_config(size)
        _ = review_hold.keep_producer_message(key, first, urgent=False, wait=review_hold.BatchWait.DIRECTOR)
        self.director_config(size - 1)
        with self.assertRaises(review_hold.DirectorGroupFull):
            _ = review_hold.keep_producer_message(key, second, urgent=False, wait=review_hold.BatchWait.DIRECTOR)
        self.assertFalse(review_hold.director_batch_fits(key, second))
        self.director_config(size)
        self.assertTrue(review_hold.director_batch_fits(key, second))
        _ = review_hold.keep_producer_message(key, second, urgent=False, wait=review_hold.BatchWait.DIRECTOR)
        with review_hold.pause_lock(staff.StaffId(key.value)):
            batch = review_hold.reserve_producer_batch(key, FIRST_AT + 2, force=True)
        assert isinstance(batch, review_hold.ReservedMessageBatch)
        self.assertEqual(batch.messages, (first, second))

    def test_an_old_oversized_reservation_releases_every_entry(self) -> None:
        key = review_hold.BatchRecipientKey.director("director-session")
        messages = tuple(review_hold.ReviewMessage(f"unit {index} · ü", FIRST_AT + index, f"Report {index}.")
                         for index in range(3))
        self.director_config(1048576)
        for message in messages:
            _ = review_hold.keep_producer_message(key, message, urgent=False, wait=review_hold.BatchWait.DIRECTOR)
        with review_hold.pause_lock(staff.StaffId(key.value)):
            batch = review_hold.reserve_producer_batch(key, FIRST_AT + 3, force=True)
        self.director_config(64)
        with review_hold.pause_lock(staff.StaffId(key.value)):
            again = review_hold.reserve_producer_batch(key, FIRST_AT + 4, force=True)
        self.assertEqual(again, batch)
        assert isinstance(again, review_hold.ReservedMessageBatch)
        text = review_hold.director_batch_text(again.messages)
        for message in messages:
            self.assertEqual(text.count(message.sender), 1)
            self.assertEqual(text.count(message.text), 1)

    def test_a_changed_reservation_gets_a_section_of_its_saved_entries_and_keeps_urgent_text(self) -> None:
        first = review_hold.ReviewMessage("Lee · test", FIRST_AT, "First report.", "session:lee")
        second = review_hold.ReviewMessage("Pat · build", FIRST_AT + 1, review_hold.URGENT_PREFIX + "Fix now.", "codex:pat")
        third = review_hold.ReviewMessage("Kim · ops", FIRST_AT + 2, "Third report.", "session:kim")
        before = review_hold.ReservedMessageBatch("a" * 32, (first, second))
        first_notice = review_hold.file_release(BATCH_KEY, before, FIRST_AT + 60)
        self.assertIn("2 held messages", first_notice)
        after = review_hold.ReservedMessageBatch("b" * 32, (first, second, third), urgent_id=second.message_id)
        notice = review_hold.file_release(BATCH_KEY, after, FIRST_AT + 120)
        saved = review_hold.held_file(BATCH_KEY).read_text(encoding="utf-8")
        header = notice.rsplit('under "', 1)[1].removesuffix('".')
        section = saved.partition(header)[2]
        self.assertEqual(section.count("First report."), 1)
        self.assertEqual(section.count("Third report."), 1)
        self.assertNotIn("Fix now.", section)
        self.assertEqual(saved.count("Released at"), 2)
        self.assertIn(review_hold.URGENT_PREFIX + "Fix now.", notice)
        self.assertIn("2 held messages in", notice)
        self.assertEqual(review_hold.file_release(BATCH_KEY, after, FIRST_AT + 180), notice)
        self.assertEqual(review_hold.held_file(BATCH_KEY).read_text(encoding="utf-8"), saved)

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

    def test_session_start_requests_release_for_the_current_producer(self) -> None:
        from scripts.hooks import staff_session_identity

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
        for row, offset, stopped, releases, has_clear_proof in (
            (before, 60, False, False, False),
            (after, 59, False, False, False),
            (after, 59, True, False, False),
            (after, 60, False, True, False),
            (after, 62, False, True, True),
        ):
            with (self.subTest(session=row.current_session, offset=offset, stale_timer=stopped),
                  mock.patch("sys.stdin", io.StringIO(payload)),
                  mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,)))):
                if has_clear_proof:
                    _ = write_legacy_hold(review_hold.LegacyReviewHoldKey(before.current_session).state_path, FIRST_AT)
                handoff = staff_session_identity.ClaudeIdentityHandoff(
                    123, "fixture start", before.current_session, after.current_session)
                launch = mock.Mock()
                process = SimpleNamespace(run=subprocess.run, Popen=launch, DEVNULL=subprocess.DEVNULL,
                                          TimeoutExpired=subprocess.TimeoutExpired)
                self.clock = FIRST_AT + offset
                original, = timers.active_callbacks()
                if stopped:
                    timers.stop(original)
                with (mock.patch.object(review_hold, "subprocess", process),
                      mock.patch.object(staff_session_identity, "prove", return_value=handoff,
                                        side_effect=None if has_clear_proof else staff.StaffRefused("no handoff"))):
                    main()
                if stopped:
                    replacement, = timers.active_callbacks()
                    self.assertNotEqual(replacement.unit, original.unit)
                if releases:
                    launch.assert_called_once()
                    command = cast(list[str], launch.call_args.args[0])
                    expected = ["release-producer-batch", str(STAFF_ID)]
                    if has_clear_proof:
                        expected.extend(("--previous-session", before.current_session))
                    self.assertEqual(command[-len(expected):], expected)
                else:
                    launch.assert_not_called()

    def test_blank_director_batch_keeps_recovery_active(self) -> None:
        path = review_hold.BatchRecipientKey.director("director").state_path
        path.parent.mkdir(parents=True)
        _ = path.write_text(" \n", encoding="utf-8")
        self.assertEqual(review_hold.scan_director_batches().unreadable, (path,))
        self.assertTrue(review_hold.director_batch_needs_retry("director"))

    def scan_timer(self) -> TimerCallback:
        callback, = (timer for timer in FakeProducerTimers(self.root).active_callbacks(include_scan=True)
                     if timer.callback == ["_retry-director-groups"])
        self.assertTrue(callback.unit.startswith("director-group-retry-linux-"), callback.unit)
        return callback

    def test_director_retries_share_one_scan_before_the_first_save(self) -> None:
        self.director_config(4096)
        review_hold.arm_director_group_retry()
        log = self.root / "producer-timers"
        _ = log.rename(self.root / "first-timers")
        review_hold.arm_director_group_retry()
        call, = log.read_text().splitlines()
        self.assertIn("director-group-retry-linux*.timer", call)
        _ = (self.root / "first-timers").replace(log)
        callback = self.scan_timer()
        shell = Path(review_hold.__file__).resolve().parents[1] / "agents/director_group_recovery.sh"
        command = callback.arguments[callback.arguments.index(str(shell)):]
        self.assertEqual(command, [str(shell), "--retry"])
        self.assertIn(f"--property=RuntimeMaxSec={2 * review_hold.batch_retry_seconds()}s", callback.arguments)
        self.assertIn("--on-active=30.000000s", callback.arguments)
        self.assertIn(f"--on-unit-active={review_hold.batch_retry_seconds()}s", callback.arguments)
        self.assertIn(f"--on-unit-inactive={review_hold.batch_retry_seconds()}s", callback.arguments)

    def test_session_start_without_a_group_starts_the_scan_only_for_courier_work(self) -> None:
        self.director_config(4096)
        hook = Path(__file__).resolve().parents[1] / "hooks/session-start-review-hold.py"
        main = cast(Callable[[], None], runpy.run_path(str(hook))["main"])
        for needed in (False, True):
            with (self.subTest(needed=needed), mock.patch.object(staff, "needs_courier_scan", return_value=needed),
                  mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot(())),
                  mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "new", "source": "startup"})))):
                main()
            self.assertEqual((self.root / "producer-timers").exists(), needed)
        _ = self.scan_timer()

    def test_director_retry_starts_before_it_stops_an_old_timer_during_its_scan(self) -> None:
        self.director_config(4096)
        old = self.root / "director-group-retry-linux.timer"
        old.touch()
        old.with_suffix(".running").touch()
        review_hold.arm_director_group_retry()
        _ = self.scan_timer()
        self.assertFalse(old.exists())
        calls = (self.root / "producer-timers").read_text().splitlines()
        started = next(index for index, call in enumerate(calls) if "systemd-run" in call)
        stopped = next(index for index, call in enumerate(calls) if '"stop"' in call)
        self.assertLess(started, stopped)

    def test_director_retry_replaces_another_environment(self) -> None:
        self.director_config(4096)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "other")}):
            review_hold.arm_director_group_retry()
        review_hold.arm_director_group_retry()
        self.assertIn("--setenv=XDG_STATE_HOME=" + os.environ["XDG_STATE_HOME"], self.scan_timer().arguments)

    def test_two_callers_that_stop_each_other_leave_a_timer(self) -> None:
        self.director_config(4096)
        (self.root / "director-group-retry-linux-other.timer").touch()
        stop = review_hold._stop_timer  # pyright: ignore[reportPrivateUsage]

        def both_stop(unit: str, *, known_active: bool = False) -> bool:
            own, = (path for path in self.root.glob("director-group-retry-linux-*.timer") if path.stem != unit)
            self.assertTrue(stop(own.stem, known_active=True))
            return stop(unit, known_active=known_active)

        with mock.patch.object(review_hold, "_stop_timer", side_effect=both_stop):
            review_hold.arm_director_group_retry()
        timer, = self.root.glob("director-group-retry-linux-*.timer")
        self.assertNotIn("other", timer.name)

    def test_mac_retry_accepts_the_timer_of_another_caller(self) -> None:
        self.director_config(4096)
        def same_command(command: list[str]) -> list[str]:
            return command

        with (mock.patch.object(sys, "platform", "darwin"),
              mock.patch.object(review_hold, "_timer_command", side_effect=same_command)):
            (self.root / "other-caller-won").touch()
            review_hold.arm_director_group_retry()
            review_hold.arm_director_group_retry()
        calls = (self.root / "producer-timers").read_text().splitlines()
        self.assertEqual(sum("systemd-run" in call for call in calls), 1)

    def test_director_retry_starts_after_a_failed_read(self) -> None:
        self.director_config(4096)
        (self.root / "read-failed").touch()
        review_hold.arm_director_group_retry()
        _ = self.scan_timer()

    def test_director_retry_stops_the_old_timer_after_a_failed_stop(self) -> None:
        self.director_config(4096)
        old = self.root / "director-group-retry-linux.timer"
        old.touch()
        refusal = self.root / "stop-failed"
        refusal.touch()
        with redirect_stderr(io.StringIO()):
            review_hold.arm_director_group_retry()
        _ = self.scan_timer()
        self.assertTrue(old.exists())
        refusal.unlink()
        review_hold.arm_director_group_retry()
        _ = self.scan_timer()
        self.assertFalse(old.exists())

    def test_direct_release_survives_a_failed_timer_start(self) -> None:
        self.director_config(4096)
        old = self.root / "director-group-retry-linux.timer"
        old.touch()
        (self.root / "refuse-producer-timer").touch()
        with (mock.patch.object(review_hold, "_start_release") as launch,
              self.assertRaisesRegex(OSError, "cannot start")):
            review_hold.start_director_batch_release(staff.StaffId("director"))
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0][-2:], ["_release-director-groups", "director"])
        self.assertTrue(old.exists())

    def test_legacy_retry_stops_only_after_the_scan_accepts_the_handoff(self) -> None:
        from scripts.agents import shutdown

        self.director_config(4096)
        identity = staff.StaffId("director-fixed")
        unit = review_hold.director_retry_unit(identity)
        timer = self.root / f"{unit}.timer"
        service = self.root / f"{unit}.service"
        legacy = "/old/python shutdown.py _recover-director-groups director-fixed"
        arguments: list[str] = [*legacy.split()[2:]]
        _ = service.write_text(legacy)
        timer.touch()
        service.with_suffix(".running").touch()
        key = review_hold.BatchRecipientKey.director("director-session")
        _ = review_hold.keep_producer_message(
            key, review_hold.ReviewMessage("impl", FIRST_AT, "Saved report."), urgent=False,
            wait=review_hold.BatchWait.DIRECTOR, director_owner=identity,
        )
        refusal = self.root / "refuse-producer-timer"
        refusal.touch()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertNotEqual(shutdown.main(arguments), 0)
        self.assertIn(identity, errors.getvalue())
        self.assertTrue(timer.exists())
        self.assertEqual(service.read_text(), legacy)
        self.assertTrue(review_hold.has_producer_batch(key))

        refusal.unlink()
        self.assertEqual(shutdown.main(arguments), 0)
        self.assertFalse(timer.exists())
        callback = self.scan_timer()
        self.assertTrue(callback.arguments[-2].endswith("/director_group_recovery.sh"))
        self.assertIn(f"--on-unit-inactive={review_hold.batch_retry_seconds()}s", callback.arguments)

    def test_old_scan_keeps_its_retry_if_registration_fails(self) -> None:
        from scripts.agents import shutdown

        self.director_config(4096)
        timer = self.root / "director-group-scan-linux.timer"
        interval = review_hold.batch_retry_seconds()
        _ = timer.write_text(f"--on-unit-inactive={interval}s")
        refuse = self.root / "refuse-producer-timer"
        refuse.touch()
        with (mock.patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(())),
              redirect_stderr(io.StringIO()) as errors):
            self.assertNotEqual(shutdown.main(["_scan-director-groups"]), 0)
            self.assertEqual(timer.read_text(), f"--on-unit-inactive={interval}s")
            self.assertIn("director-group-scan-linux", errors.getvalue())
            refuse.unlink()
            self.assertEqual(shutdown.main(["_scan-director-groups"]), 0)
        self.assertFalse(timer.exists())
        callback = self.scan_timer()
        self.assertIn(f"--on-unit-active={interval}s", callback.arguments)
        self.assertIn(f"--on-unit-inactive={interval}s", callback.arguments)

    def test_old_timer_retries_an_unknown_stop_state(self) -> None:
        from scripts.agents import shutdown

        self.director_config(4096)
        identity = staff.StaffId("director-fixed")
        unit = review_hold.director_retry_unit(identity)
        timer = self.root / f"{unit}.timer"
        timer.touch()
        fault = self.root / "unknown-state"
        fault.touch()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertNotEqual(shutdown.main(["_recover-director-groups", identity]), 0)
        self.assertIn(identity, errors.getvalue())
        self.assertTrue(timer.exists())
        fault.unlink()
        self.assertEqual(shutdown.main(["_recover-director-groups", identity]), 0)
        self.assertFalse(timer.exists())
        _ = self.scan_timer()

    def test_busy_director_recovery_migrates_the_legacy_scan_timer(self) -> None:
        from scripts.agents import shutdown

        self.director_config(4096)
        identity = staff.StaffId("director-fixed")
        retry = review_hold.director_retry_unit(identity)
        scan = "director-group-scan-linux"
        for unit, action in ((retry, "_recover-director-groups director-fixed"), (scan, "_scan-director-groups")):
            (self.root / f"{unit}.timer").touch()
            _ = (self.root / f"{unit}.service").write_text(f"/old/python shutdown.py {action}")
        (self.root / f"{retry}.running").touch()

        self.assertEqual(shutdown.main(["_scan-director-groups"]), 0)
        self.assertFalse((self.root / f"{scan}.timer").exists())
        retry_command = (self.root / f"{retry}.service").read_text()
        self.assertTrue(retry_command.startswith("/old/python "))
        self.assertTrue((self.root / f"{retry}.timer").exists())
        shell = Path(review_hold.__file__).resolve().parents[1] / "agents/director_group_recovery.sh"
        self.assertEqual(shutdown.main(["_recover-director-groups", identity]), 0)
        self.assertFalse((self.root / f"{retry}.timer").exists())
        callback = self.scan_timer()
        self.assertEqual((self.root / f"{callback.unit}.service").read_text(), f"{shell} --retry")
        active = (self.root / f"{callback.unit}.timer").read_text().split()
        self.assertIn(f"--on-unit-inactive={review_hold.batch_retry_seconds()}s", active)
        self.assertIn(f"--on-unit-active={review_hold.batch_retry_seconds()}s", active)


class ClearReviewHoldTests(StaffTestCase):
    def test_review_hook_finds_an_old_hold_after_the_pane_hook_publishes(self) -> None:
        from scripts.agents import pane_record
        from scripts.herdr import pane_launch
        from scripts.herdr.test_herdr import ClaudeForegroundSocket
        from scripts.message import sessions

        inbox = self.enterContext(held_release_inbox(self.root))
        row = fixture_member("producer", name="Planner", doc=staff.LiveDoc("natedev", self.root / "plan.md"))
        previous = staff.native_id(fixture_runtime_id("review-hold-before-clear"))
        row = staff.update_current_session(row.current_session, previous)
        before = set(inbox.glob("*.json"))
        self.assertNotEqual(row.id, row.current_session)
        new_session = fixture_runtime_id("review-hold-after-clear")
        hold = review_hold.LegacyReviewHoldKey(row.current_session)
        _ = write_legacy_hold(hold.state_path, FIRST_AT)
        saved = hold.state_path.read_bytes()
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p1"}
        payload = json.dumps({"hook_event_name": "SessionStart", "source": "clear",
                              "session_id": new_session, "cwd": str(self.root)})
        pid = os.getpid()
        started = sessions.process_start(pid)
        assert started is not None
        entry = pane_launch.retained_launch(pane_record.launch("w1:p1", row.current_session, str(self.root),
                                                              environment, ["claude"]), staff.initial_snapshot())
        entry.update(pid=pid, proc_start=started)
        self.write_json(pane_record.record_path("agents"), {"w1:p1": entry})
        hooks = Path(__file__).resolve().parents[1] / "hooks"
        record_pane = cast(Callable[[], None], runpy.run_path(str(hooks / "session-start-pane-record.py"))["main"])
        release_review = cast(Callable[[], None], runpy.run_path(str(hooks / "session-start-review-hold.py"))["main"])
        foreground = ClaudeForegroundSocket("agents", "w1:p1", pid)
        with (mock.patch.dict(os.environ, environment),
              mock.patch.object(os, "getppid", return_value=pid),
              mock.patch.object(staff, "runtime_id", return_value=new_session),
              foreground.installed(self.root / "clear-processes"),
              mock.patch.object(pane_record, "process_arguments", return_value=["claude"])):
            with mock.patch("sys.stdin", io.StringIO(payload)):
                record_pane()
            current = staff.by_id(row.id)
            assert current is not None
            self.assertEqual(current.current_session, new_session)
            request, payload_text = review_hold.release_request([*review_hold.kept_command(row.id), "--unread", previous])
            self.assertEqual(set(inbox.glob("*.json")) - before, {request})
            self.assertEqual(request.read_text(), payload_text)
            with (mock.patch.object(review_hold, "_start_release") as launch,
                  mock.patch("sys.stdin", io.StringIO(payload))):
                release_review()

        launch.assert_called_once()
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[2:], ["release-producer-batch", row.id])
        self.assertEqual(hold.state_path.read_bytes(), saved)


class StateRootTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(self.root / "send.conf")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)})))

    def test_late_release_leaves_the_removed_home_absent(self) -> None:
        from scripts.message import send

        with mock.patch.dict(os.environ):
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                home = Path(directory)
                os.environ.update(HOME=directory, XDG_STATE_HOME=str(home / "state"))
                (review_hold.release_inbox() / "owner").touch()
            with review_hold.without_new_state_roots(), ThreadPoolExecutor(max_workers=1) as worker:
                with self.assertRaises(FileNotFoundError):
                    _ = worker.submit(review_hold.release_inbox).result()
            self.assertFalse(home.exists())
            for command in (["release-worker"], ["deliver-kept", STAFF_ID],
                            ["release-producer-batch", STAFF_ID], ["check-reply-timers"]):
                with self.subTest(command=command), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(send.release_entry(command), 0)
                    self.assertEqual(errors.getvalue(), "")
                    self.assertFalse(home.exists())

    def test_release_finishes_when_the_home_disappears_after_inbox_creation(self) -> None:
        from scripts.message import send

        open_inbox = review_hold.release_inbox
        for command in (["release-worker"], ["release-producer-batch", STAFF_ID]):
            with self.subTest(command=command), tempfile.TemporaryDirectory(dir=self.root) as directory:
                home = Path(directory)
                (home / ".local/state").mkdir(parents=True)
                (home / "state").mkdir()

                def remove_home_after_open() -> Path:
                    inbox = open_inbox()
                    shutil.rmtree(home)
                    return inbox

                with (mock.patch.dict(os.environ, {"HOME": directory, "XDG_STATE_HOME": str(home / "state")}),
                      mock.patch.object(send, "STATE", home / "state/message"),
                      mock.patch.object(review_hold, "release_inbox", remove_home_after_open),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(send.release_entry(command), 0)
                    self.assertNotIn("Traceback", errors.getvalue())
                    self.assertFalse(home.exists())

    def test_late_release_error_leaves_the_removed_home_absent(self) -> None:
        with (mock.patch.dict(os.environ), redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(review_hold, "release_log_directory", review_hold.message_state_directory)):
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                home = Path(directory)
                os.environ.update(HOME=directory, XDG_STATE_HOME=str(home / "state"))
                review_hold.report_release_error(STAFF_ID, "First error")
                log = review_hold.message_state_directory() / "log.jsonl"
                row = cast(review_hold.ReleaseWaitEntry, json.loads(log.read_text()))
                self.assertEqual(row["detail"], "First error")
            with review_hold.without_new_state_roots():
                review_hold.report_release_error(STAFF_ID, "Late error")
            self.assertIn("Late error", errors.getvalue())
            self.assertFalse(home.exists())

    def test_late_mailbox_retry_keeps_the_deadline_without_restoring_the_home(self) -> None:
        from scripts.message import send

        entry = "a" * 32
        identity = staff.StaffId(send.POSTMASTER_CHECK + entry)
        state = self.root / "state/message"
        watch = state / "postmaster/outbox" / (entry + ".watch")
        watch.parent.mkdir(parents=True)
        _ = watch.write_text(json.dumps({"to": STAFF_ID, "text": "Pending report."}))
        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state.parent), "USER_ZONE": "UTC"}),
              mock.patch.object(send, "STATE", state)):
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                home = Path(directory)
                os.environ["HOME"] = directory
                retries: dict[staff.StaffId, float] = {}
                send.release_kept_mailbox(identity, retries, ready=True)
                retry = review_hold.kept_marker(identity).with_suffix(".retry")
                self.assertEqual(float(retry.read_text().split()[0]), retries[identity])
            retries.clear()
            with review_hold.without_new_state_roots():
                send.release_kept_mailbox(identity, retries, ready=True)
            self.assertGreater(retries[identity], watch.stat().st_mtime)
            self.assertFalse(home.exists())

    def test_late_pause_operations_leave_the_removed_home_absent(self) -> None:
        key = review_hold.BatchRecipientKey.director("recipient")
        operations: dict[str, Callable[[], AbstractContextManager[object]]] = {
            "pause_lock": lambda: review_hold.pause_lock(STAFF_ID),
            "try_pause_lock": lambda: review_hold.try_pause_lock(STAFF_ID),
            "mark_kept": lambda: nullcontext(review_hold.mark_kept(STAFF_ID)),
            "mark_native_waiter": lambda: nullcontext(review_hold.mark_native_waiter(STAFF_ID, STAFF_ID)),
            "director_release_lock": lambda: review_hold.director_release_lock(STAFF_ID, key, wake_on_unlock=True),
            "wait_for_release_turn": lambda: nullcontext(review_hold.wait_for_release_turn(BATCH_KEY)),
            "director release turn": lambda: nullcontext(review_hold.wait_for_release_turn(key)),
        }
        for name, operation in operations.items():
            with self.subTest(operation=name), mock.patch.dict(os.environ):
                with tempfile.TemporaryDirectory(dir=self.root) as directory:
                    home = Path(directory)
                    os.environ.update(HOME=directory, XDG_STATE_HOME="")
                    with operation() as result:
                        self.assertIsNot(result, False)
                with review_hold.without_new_state_roots(), self.assertRaises(FileNotFoundError), operation():
                    self.fail("The pause operation accepted a removed home.")
                self.assertFalse(home.exists())

    def test_release_uses_the_absolute_state_folder_when_home_lookup_fails(self) -> None:
        with (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)}),
              mock.patch.object(Path, "home", side_effect=RuntimeError("Fixture home lookup failed")),
              review_hold.without_new_state_roots()):
            _ = (review_hold.release_inbox() / "owner").write_text("worker")
            self.assertEqual((self.root / "message/releases/owner").read_text(), "worker")

    def test_release_can_take_the_first_pause_lock_in_an_existing_home(self) -> None:
        with (tempfile.TemporaryDirectory(dir=self.root) as home,
              mock.patch.dict(os.environ, {"HOME": home, "XDG_STATE_HOME": str(self.root)}),
              review_hold.without_new_state_roots(), review_hold.try_pause_lock(STAFF_ID) as acquired):
            self.assertTrue(acquired)

    def test_pause_and_release_create_their_state_roots_on_first_use(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state")}):
            with review_hold.try_pause_lock(STAFF_ID) as acquired:
                self.assertTrue(acquired)
            (review_hold.release_inbox() / "owner").touch()


class ReleaseScopeTests(unittest.TestCase):
    """A release starts outside the caller's cgroup (rca 261215-1)."""

    @override
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": directory})))

    def test_release_worker_does_not_inherit_the_callers_claude_account(self) -> None:
        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/fixture/claude1"}),
              mock.patch.object(process_stop, "user_scope_available", return_value=False),
              mock.patch.object(subprocess, "Popen") as launch):
            _ = review_hold.start_kept_delivery(STAFF_ID)
            child = cast(dict[str, str], launch.call_args.kwargs.get("env", os.environ))
            self.assertEqual(child, {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"})
            self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], "/fixture/claude1")

    def test_timer_gate_removes_only_the_callers_claude_account(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(review_hold, "release_inbox", return_value=Path(directory))):
            command = [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"]
            expected = {"PATH": os.environ["PATH"], "LC_ALL": "C", "CONF_DIR": directory, "XDG_STATE_HOME": directory}
            baseline = subprocess.run(command, check=True, capture_output=True, text=True, env=expected)
            result = subprocess.run(review_hold.timer_gate(command), check=True, capture_output=True, text=True,
                                    env={**expected, "CLAUDE_CONFIG_DIR": "/fixture/claude1"})
            self.assertEqual(json.loads(result.stdout), json.loads(baseline.stdout))

    def test_a_kept_delivery_starts_in_its_own_user_scope(self) -> None:
        with (mock.patch.object(process_stop, "user_scope_available", return_value=True),
              mock.patch.object(subprocess, "Popen") as launch):
            _ = review_hold.start_kept_delivery(STAFF_ID)
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[2:], ["release-worker", "start", "deliver-kept", STAFF_ID])
        from scripts.message import send
        with (mock.patch.object(process_stop, "user_scope_available", return_value=True),
              mock.patch.object(subprocess, "Popen") as scoped, mock.patch.object(socket, "socketpair") as sockets):
            sendall = mock.Mock()
            parent = mock.MagicMock(recv=mock.Mock(return_value=b"R"), sendall=sendall)
            child = mock.MagicMock(fileno=mock.Mock(return_value=7))
            sockets.return_value = parent, child
            send.hand_over_release_worker(0, *command[4:])
        launch_args = cast(list[str], scoped.call_args.args[0])
        self.assertEqual(scoped.call_args.kwargs["stdout"], 7)
        self.assertEqual(launch_args[:4], ["systemd-run", "--user", "--scope", "--quiet"])
        self.assertEqual(launch_args[-4:], ["release-worker", "confirm", "deliver-kept", STAFF_ID])
        sendall.assert_called_once_with(b"G")

    def test_a_kept_delivery_starts_directly_without_a_user_scope(self) -> None:
        with (mock.patch.object(process_stop, "user_scope_available", return_value=False),
              mock.patch.object(subprocess, "Popen") as launch):
            _ = review_hold.start_kept_delivery(STAFF_ID)
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(command[-2:], ["deliver-kept", STAFF_ID])

    @unittest.skipUnless(process_stop.user_scope_available(), "the user manager cannot start a scope here")
    def test_the_scope_prefix_gives_a_cgroup_apart_from_the_caller(self) -> None:
        program = "print(open('/proc/self/cgroup').read().strip())"
        started = subprocess.run([*process_stop.own_scope_prefix(), sys.executable, "-c", program],
                                 capture_output=True, text=True, check=True, timeout=30)
        own = Path("/proc/self/cgroup").read_text().strip()
        self.assertTrue(started.stdout.strip().endswith(".scope"), started.stdout)
        self.assertNotEqual(started.stdout.strip(), own)


class DirectorBatchNoticeSizeTests(unittest.TestCase):
    def test_the_size_counts_the_delivery_lines_and_multibyte_text(self) -> None:
        message = review_hold.ReviewMessage("ünit · résumé", FIRST_AT, "Grüße — 完了", "native")
        text = review_hold.director_batch_text((message,))
        size = review_hold.director_batch_notice_bytes((message,))

        self.assertGreater(size, len(text.encode("utf-8")) + len(review_hold.DIRECTOR_BATCH_ENVELOPE))
        self.assertGreater(len(text.encode("utf-8")), len(text))


class MessageKeyTests(unittest.TestCase):
    root: Path = Path()
    at: datetime = datetime(2026, 1, 10, tzinfo=timezone.utc)
    checked: Path = Path()
    base: Path = Path()
    changes: Path = Path()
    initial: dict[str, object] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checked = self.root / "keys.pruned"
        self.base = self.root / "keys.json"
        self.changes = self.root / "keys.changes"
        self.limit(512)
        self.initial = {"one": {"last": {"reader": "old"}}, "padding": {"text": "x" * 1024}}
        review_hold.write_message_keys(self.root, self.initial)
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))

    def limit(self, size: int) -> None:
        _ = self.enterContext(mock.patch.object(review_hold, "LARGE_KEY_FILE", size))

    def read(self) -> review_hold.MessageKeyRecords:
        records = review_hold.read_message_keys(self.root, require_readable=True)
        assert isinstance(records, review_hold.MessageKeyRecords)
        return records

    def test_one_change_keeps_the_large_base(self) -> None:
        original = self.base.read_bytes()
        inode = self.base.stat().st_ino
        records = self.read()
        records["one"] = {"last": {"reader": "new"}}
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(self.base.stat().st_ino, inode)
        self.assertEqual(self.base.read_bytes(), original)
        change, = self.changes.read_bytes().splitlines()
        self.assertEqual(json.loads(change), {"one": records["one"]})
        self.assertEqual(self.read()["one"], records["one"])

    def test_reads_share_the_base_until_a_join_replaces_it(self) -> None:
        first = self.read()
        self.assertIs(self.read().text, first.text)
        first["two"] = {"last": {}}
        with mock.patch.object(review_hold, "LARGE_KEY_FILE", 1):
            review_hold.write_message_keys(self.root, first)
        self.assertFalse(self.changes.exists())
        fresh = self.read()
        self.assertIsNot(fresh.text, first.text)
        self.assertEqual(dict(fresh), {**self.initial, "two": {"last": {}}})

    def test_reads_share_the_parsed_changes(self) -> None:
        steps: tuple[tuple[str, bytes, dict[str, object]], ...] = (
            ("first line", b'{"one":{"step":[1]}}\n', {"one": {"step": [1]}}),
            ("added line", b'{"one":{"step":[1]}}\n{"two":{"step":[2]}}\n', {"one": {"step": [1]}, "two": {"step": [2]}}),
            ("incomplete line", b'{"one":{"step":[1]}}\n{"two":{"step":[2]}}\n{"two":{"st',
             {"one": {"step": [1]}, "two": {"step": [2]}}),
            ("replaced line", b'{"one":{"step":[1]}}\n{"two":{"step":[2]}}\n{"two":{"step":[3]}}\n',
             {"one": {"step": [1]}, "two": {"step": [3]}}),
            ("longer new file", b'{"three":{"text":"' + b"y" * 256 + b'"}}\n', {"one": self.initial["one"], "three": {"text": "y" * 256}}),
        )
        earlier: list[tuple[review_hold.MessageKeyRecords, dict[str, object]]] = []
        for name, content, values in steps:
            with self.subTest(name):
                _ = self.changes.write_bytes(content)
                earlier.append((self.read(), values))
                edited = self.read()
                for key in values:
                    cast(dict[str, object], edited[key])["edited"] = True
                self.assertIs(self.read().changes, edited.changes)
                self.assertEqual(dict(self.read()), {**self.initial, **values})
        for records, values in earlier:
            self.assertEqual(dict(records), {**self.initial, **values})

    def test_one_line_for_nested_changes_and_removals(self) -> None:
        records = self.read()
        last = cast(dict[str, dict[str, str]], records["one"])["last"]
        review_hold.write_message_keys(self.root, records)
        self.assertFalse(self.changes.exists())
        last["reader"] = "new"
        records["two"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        lines = self.changes.read_bytes().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {"one": {"last": last}, "two": {"last": {}}})
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(self.changes.read_bytes().splitlines(), lines)
        del records["one"]
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(json.loads(self.changes.read_bytes().splitlines()[-1]), {"one": None})
        records = self.read()
        self.assertNotIn("one", records)
        records["one"] = self.initial["one"]
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(self.read()["one"], self.initial["one"])

    def check_key_replacements(self, *, full_read: bool) -> None:
        middle = 'middle":é\n'
        original: dict[str, object] = {"first": {}, middle: {"text": "x" * 1024}, "end": {}}
        cases: tuple[dict[str, object], ...] = (
            {"first": {"value": 1}}, {middle: {"value": 2}}, {"end": {"value": 3}},
            {"new": {}}, {middle: None}, {"end": None}, {key: None for key in original},
        )
        pending: tuple[dict[str, object], ...] = (
            {}, {middle: {"value": 4}, "only": {}, "left": {}, "right": {}, "extra": {}},
            {middle: {"value": 5}, **{f"waiting-{i}": {} for i in range(8)}},
        )
        for edits in cases:
            for waiting in pending:
                with self.subTest(edits=edits, waiting=len(waiting)):
                    review_hold.write_message_keys(self.root, original)
                    review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
                    expected = cast(dict[str, object], json.loads(self.base.read_bytes()))
                    if waiting:
                        _ = self.changes.write_text(json.dumps(waiting) + "\n")
                        expected.update(waiting)
                    records = self.read()
                    if full_read:
                        self.assertEqual(dict(records), expected)
                    for key, value in edits.items():
                        if value is None:
                            del records[key]
                            del expected[key]
                        else:
                            records[key] = expected[key] = value
                    with mock.patch.object(review_hold, "LARGE_KEY_FILE", 1):
                        review_hold.write_message_keys(self.root, records)
                    data = self.base.read_bytes()
                    self.assertTrue(data.startswith(review_hold.KEY_HEADER))
                    self.assertTrue(data.endswith(review_hold.KEY_FOOTER))
                    self.assertEqual(json.loads(data), expected)
                    self.assertEqual(len(data.splitlines()), len(expected) + 3 if expected else 4)
                    self.assertFalse(self.changes.exists())

    def test_join_preserves_the_latest_records(self) -> None:
        records = self.read()
        del records["one"]
        records["two"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        expected = dict(self.read())
        expected["three"] = {"last": {"reader": "new"}}
        inode = self.base.stat().st_ino
        records["three"] = expected["three"]
        self.limit(self.changes.stat().st_size + 1)
        review_hold.write_message_keys(self.root, records)
        self.assertNotEqual(self.base.stat().st_ino, inode)
        self.assertEqual(json.loads(self.base.read_bytes()), expected)
        self.assertEqual(dict(self.read()), expected)
        self.assertFalse(self.changes.exists())
        self.check_key_replacements(full_read=False)

    def test_reader_retries_when_the_base_changes(self) -> None:
        self.initial["one"] = {"notice_failures": 1}
        review_hold.write_message_keys(self.root, self.initial)
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
        records = self.read()
        records["one"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        original = cast(Callable[..., tuple[dict[str, object], bytes]], getattr(review_hold, "_read_changes"))

        def replace_base(path: Path, *, share: bool = False) -> tuple[dict[str, object], bytes]:
            if path == self.changes and replacement.exists():
                os.replace(replacement, self.base)
            return original(path, share=share)

        replacement = self.root / "replacement"
        _ = replacement.write_bytes(b'{"replacement":{}}')
        with mock.patch.object(review_hold, "_read_changes", replace_base):
            self.assertEqual(review_hold.read_message_keys(self.root, require_readable=True),
                             {"replacement": {}, "one": {"last": {}}})

    def test_reader_takes_the_lock_when_writers_change_every_read(self) -> None:
        original = cast(Callable[..., tuple[dict[str, object], bytes]], getattr(review_hold, "_read_changes"))
        writes: list[int] = []

        def write_before(path: Path, *, share: bool = False) -> tuple[dict[str, object], bytes]:
            with suppress(review_hold.MessageStateBusy), review_hold.lock_message_state(self.root, timeout=0):
                writes.append(len(writes))
                write_text_atomic(self.base, json.dumps({"write": {"count": len(writes)}}))
            return original(path, share=share)

        for require_readable in (True, False):
            with self.subTest(require_readable=require_readable), mock.patch.object(review_hold, "_read_changes", write_before):
                self.assertEqual(review_hold.read_message_keys(self.root, require_readable=require_readable),
                                 {"write": {"count": len(writes)}})
        self.assertEqual(len(writes), 6)

    def test_partial_tail(self) -> None:
        records = self.read()
        records["two"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        with self.changes.open("ab") as stream:
            _ = stream.write(b'{"two":null')
        records = self.read()
        self.assertIn("two", records)
        records["three"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(set(self.read()), {"one", "two", "three", "padding"})

    def test_a_damaged_line_stops_no_read_or_write(self) -> None:
        damaged = b'broken\n["two"]\n\xff\n'
        for snapshot in (False, True):
            with self.subTest(snapshot=snapshot):
                review_hold.write_message_keys(self.root, self.initial)
                review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
                _ = self.changes.write_bytes(b'{"before":{}}\n' + damaged + b'{"after":{}}\n')
                # The caller can hold the lock during the read.
                with review_hold.lock_message_state(self.root):
                    records = self.read()
                    self.assertEqual(set(records), {"one", "padding", "before", "after"})
                    records["new"] = {"last": {}}
                    review_hold.write_message_keys(self.root, dict(records) if snapshot else records)
                self.assertFalse(self.changes.exists())
                self.assertEqual(json.loads(self.base.read_bytes()),
                                 {**self.initial, "before": {}, "after": {}, "new": {"last": {}}})
                self.assertEqual((self.root / review_hold.DAMAGED_KEYS).read_bytes(), damaged)

    def test_a_damaged_line_stays_until_its_copy_is_saved(self) -> None:
        _ = self.changes.write_bytes(b"broken\n")
        records = self.read()
        records["new"] = {"last": {}}
        with (mock.patch.object(review_hold, "write_bytes_atomic", side_effect=OSError("no space")),
              redirect_stderr(io.StringIO()) as errors):
            review_hold.write_message_keys(self.root, records)
        self.assertIn("no space", errors.getvalue())
        self.assertTrue(self.changes.read_bytes().startswith(b"broken\n"))
        fresh = self.read()
        self.assertEqual(fresh["new"], {"last": {}})
        fresh["next"] = {"last": {}}
        review_hold.write_message_keys(self.root, fresh)
        self.assertFalse(self.changes.exists())
        self.assertEqual((self.root / review_hold.DAMAGED_KEYS).read_bytes(), b"broken\n")

    def test_reader_retries_an_incomplete_line_that_a_writer_replaces(self) -> None:
        original = cast(Callable[..., tuple[dict[str, object], bytes]], getattr(review_hold, "_read_changes"))
        reads: list[int] = []

        def replace_line(path: Path, *, share: bool = False) -> tuple[dict[str, object], bytes]:
            result = original(path, share=share)
            reads.append(len(reads))
            _ = self.changes.write_bytes(b'{"two":{}}\n')
            return result

        _ = self.changes.write_bytes(b'{"par{"two":{}}\n')
        with mock.patch.object(review_hold, "_read_changes", replace_line):
            self.assertIn("two", self.read())
        self.assertEqual(len(reads), 2)

    def test_a_missing_base_keeps_the_saved_change(self) -> None:
        records = self.read()
        records["two"] = {"last": {}}
        self.base.unlink()
        with redirect_stderr(io.StringIO()) as errors:
            review_hold.write_message_keys(self.root, records)
        self.assertIn("could not join", errors.getvalue())
        fresh = cast(dict[str, object], review_hold.read_message_keys(self.root, require_readable=True))
        self.assertEqual(fresh, {"two": {"last": {}}})
        review_hold.write_message_keys(self.root, fresh)
        self.assertFalse(self.changes.exists())
        self.assertEqual(json.loads(self.base.read_bytes()), fresh)

    def test_the_last_read_of_another_folder_takes_the_state_lock(self) -> None:
        folder = self.root / "notice-recovery"
        folder.mkdir()
        locked: list[Path] = []
        original = review_hold.lock_message_state

        @contextmanager
        def record(directory: Path, *, timeout: float | None = None) -> Generator[None]:
            locked.append(directory)
            with original(directory, timeout=timeout):
                yield

        def change_base(_path: Path, *, share: bool = False) -> tuple[dict[str, object], bytes]:
            self.assertFalse(share)
            if not locked:
                write_text_atomic(folder / "keys.json", "{}")
            return {}, b""

        with (mock.patch.object(review_hold, "lock_message_state", record),
              mock.patch.object(review_hold, "_read_changes", change_base)):
            self.assertEqual(review_hold.read_message_keys(folder, require_readable=True, state=self.root), {})
        self.assertEqual(locked, [self.root])

    def test_append_reports_a_sync_failure(self) -> None:
        records = self.read()
        records["two"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        records["three"] = {"last": {}}
        with mock.patch.object(os, "fsync", side_effect=OSError("sync failed")), self.assertRaisesRegex(OSError, "sync failed"):
            review_hold.write_message_keys(self.root, records)

    def test_old_writer_cannot_restore_a_cleared_acceptance(self) -> None:
        original: dict[str, object] = {**self.initial, "one": {"last": {}, "once_accepted": True}}
        review_hold.write_message_keys(self.root, original)
        review_hold.prepare_message_keys(self.root, self.at)
        records = self.read()
        del cast(dict[str, object], records["one"])["once_accepted"]
        review_hold.write_message_keys(self.root, records)
        original = dict(self.read())
        self.assertEqual(original["one"], {"last": {}})
        replacement = self.root / "old-writer"
        _ = replacement.write_text(json.dumps({**original, "other": {"last": {}}}))
        os.replace(replacement, self.base)
        review_hold.prepare_message_keys(self.root, self.at)
        fresh = self.read()
        self.assertEqual(fresh["one"], {"last": {}})
        self.assertEqual(fresh["other"], {"last": {}})

    def test_interrupted_join_replays_the_last_edit(self) -> None:
        records = self.read()
        records["one"] = {"last": {"reader": "first"}}
        review_hold.write_message_keys(self.root, records)
        _ = dict(records)
        records["one"] = {"last": {"reader": "second"}}
        self.limit(self.changes.stat().st_size + 1)
        with (mock.patch.object(Path, "unlink", side_effect=OSError("stop")),
              redirect_stderr(io.StringIO()) as errors):
            review_hold.write_message_keys(self.root, records)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("stop", errors.getvalue())
        joined = cast(dict[str, object], json.loads(self.base.read_bytes()))
        self.assertEqual(joined["one"], records["one"])
        self.assertTrue(self.changes.exists())
        fresh = self.read()
        self.assertEqual(fresh["one"], records["one"])
        fresh["next"] = {"last": {}}
        review_hold.write_message_keys(self.root, fresh)
        self.assertEqual(dict(self.read()), {**self.initial, "one": records["one"], "next": {"last": {}}})

    def test_small_base_includes_changes_before_removal(self) -> None:
        records = self.read()
        records["two"] = {"last": {}}
        del records["one"]
        review_hold.write_message_keys(self.root, records)
        _ = self.base.write_text('{"one":{},"small":{}}')
        fresh = cast(dict[str, object], review_hold.read_message_keys(self.root, require_readable=True))
        self.assertEqual(fresh, {"two": {"last": {}}, "small": {}})
        del fresh["two"]
        fresh["one"] = {"last": {}}
        review_hold.write_message_keys(self.root, fresh)
        self.assertFalse(self.changes.exists())
        self.assertEqual(json.loads(self.base.read_bytes()), fresh)

    def test_full_write_copies_untouched_lines(self) -> None:
        self.initial["one"] = {"last": {"reader": "old"}}
        review_hold.write_message_keys(self.root, self.initial)
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
        records = self.read()
        del records["one"]
        records["two"] = {"last": {}}
        self.limit(1)
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(dict(self.read()), {"two": {"last": {}}, "padding": self.initial["padding"]})
        del records["padding"]
        review_hold.write_message_keys(self.root, records)
        self.assertEqual(review_hold.read_message_keys(self.root, require_readable=True), {"two": {"last": {}}})
        self.check_key_replacements(full_read=True)

    def test_full_write_keeps_existing_changes(self) -> None:
        records = self.read()
        records["new"] = {"last": {}}
        review_hold.write_message_keys(self.root, records)
        self.assertTrue(self.changes.exists())
        self.limit(1)
        with redirect_stderr(io.StringIO()) as errors:
            fresh = self.read()
            self.assertEqual(fresh["new"], records["new"])
            fresh["second"] = {"last": {}}
            review_hold.write_message_keys(self.root, fresh)
        self.assertEqual(errors.getvalue(), "")
        self.assertFalse(self.changes.exists())
        self.assertEqual(json.loads(self.base.read_bytes()), fresh)

    def test_only_old_finished_events_expire(self) -> None:
        now = self.at
        old = (now - timedelta(days=8)).isoformat()
        recent = (now - timedelta(days=6)).isoformat()
        finished = {"last": {"reader": old}}
        rows: dict[str, object] = {
            "worker-completion:done": finished,
            "producer-batch:done": {**finished, "once_accepted": True},
            "detached-run:done": {**finished, "once_confirmed": True},
            "worker-completion:finished": {**finished, "pending": {}},
            "producer-batch:finished": {**finished, "once_accepted": True, "pending": {}},
            "detached-run:finished": {**finished, "once_confirmed": True, "pending": {}},
            "worker-completion:waiting": {**finished, "pending": {"reader": old}},
            "producer-batch:resolved": {**finished, "once_accepted": True, "pending": {
                "reader": {"started": old, "postmaster": {"stage": "resolved", "outcome": "delivered",
                                                          "entry_id": "sent", "owner_pid": 42, "owner_start": old}},
            }},
            "other:done": finished,
            "switched-input:done": {"last": {"staff": old}},
            "switched-input:new": {"last": {"staff": recent}},
            "worker-completion:empty": {"last": {}},
            "worker-completion:missing": {"once_accepted": True},
            "worker-completion:new": {"last": {"first": old, "second": recent}},
            "worker-completion:broken": {"last": {"first": old, "second": "invalid"}},
            "worker-completion:local": {"last": {"reader": "2020-01-01T00:00:00"}},
            "worker-completion:number": {"last": {"reader": 42}},
            "worker-completion:invalid": "bad record",
            "worker-completion:flag": {**finished, "once_accepted": "unknown"},
        }
        for field in ("pending", "handoffs", "pause_acceptance", "paused_batches", "paused_receipts",
                      "kept_receipts", "unknown"):
            rows["producer-batch:" + field] = {**finished, "once_accepted": True, field: []}
        review_hold.write_message_keys(self.root, rows)
        review_hold.prepare_message_keys(self.root, self.at)
        saved = self.read()
        for key, value in rows.items():
            with self.subTest(key=key):
                if key in ("worker-completion:done", "producer-batch:done", "detached-run:done", "switched-input:done",
                           "worker-completion:finished", "producer-batch:finished", "detached-run:finished"):
                    self.assertNotIn(key, saved)
                else:
                    self.assertEqual(saved[key], value)

    def test_prune_preserves_a_concurrent_write(self) -> None:
        key = "worker-completion:late"
        records = {**self.initial, key: {"last": {"reader": "2000-01-01T00:00:00+00:00"}}}
        review_hold.write_message_keys(self.root, records)
        replacement: dict[str, object] = {**records, key: {"last": {}, "once_accepted": True}}

        @contextmanager
        def race(path: Path, text: bytes, *, mode: int) -> Generator[Path]:
            with prepared_replacement(path, text, mode=mode) as staging:
                review_hold.write_message_keys(self.root, replacement)
                yield staging

        with review_hold.lock_message_state(self.root):
            review_hold.prepare_message_keys(self.root, self.at)
        self.assertEqual(json.loads(self.base.read_bytes()), records)
        self.assertEqual(self.checked.stat().st_mtime, (self.at - timedelta(days=1)).timestamp())
        with mock.patch.object(review_hold, "prepared_replacement", race):
            review_hold.prepare_message_keys(self.root, self.at)
        self.assertEqual(json.loads(self.base.read_bytes()), replacement)
        self.assertEqual(self.checked.stat().st_mtime, (self.at - timedelta(days=1)).timestamp())

    def test_prune_keeps_an_append_that_runs_during_the_check(self) -> None:
        key = "worker-completion:late"
        expired = {"last": {"reader": "2000-01-01T00:00:00+00:00"}}
        latest = {"last": {"reader": self.at.isoformat()}}
        edits: dict[str, object] = {"new": {"last": {}}, key: latest}
        for name, value in edits.items():
            with self.subTest(name=name):
                review_hold.write_message_keys(self.root, {**self.initial, key: expired})
                review_hold.prepare_message_keys(self.root, self.at - timedelta(days=9500))
                original = self.base.read_bytes()

                @contextmanager
                def append(path: Path, text: bytes, *, mode: int) -> Generator[Path]:
                    with prepared_replacement(path, text, mode=mode) as staging:
                        records = self.read()
                        records[name] = value
                        with review_hold.lock_message_state(self.root):
                            review_hold.write_message_keys(self.root, records)
                        self.assertEqual(self.base.read_bytes(), original)
                        yield staging

                with mock.patch.object(review_hold, "prepared_replacement", append):
                    review_hold.prepare_message_keys(self.root, self.at)
                self.assertEqual(json.loads(self.base.read_bytes()), self.initial)
                self.assertEqual(json.loads(self.changes.read_bytes()), {name: value})
                self.assertEqual(dict(self.read()), {**self.initial, name: value})

    def test_daily_prune_skips_the_full_decode(self) -> None:
        key = "detached-run:old"
        records = self.read()
        records[key] = {"last": {"reader": "2000-01-01T00:00:00+00:00"}}
        review_hold.write_message_keys(self.root, dict(records))
        review_hold.prepare_message_keys(self.root, self.at)
        fresh = self.read()
        self.assertNotIn(key, fresh)
        fresh["another"] = {"last": {"reader": "x" * 5000}}
        review_hold.write_message_keys(self.root, fresh)
        with mock.patch.object(json, "loads", side_effect=AssertionError("second decode")):
            review_hold.prepare_message_keys(self.root, self.at)
        self.assertEqual(dict(self.read()), dict(fresh))

        boundary = {"last": {"reader": (self.at - timedelta(days=7)).isoformat()}}
        for layout in ("small", "large", "damaged"):
            with self.subTest(layout=layout):
                if layout == "small":
                    review_hold.write_message_keys(self.root, {key: boundary})
                else:
                    review_hold.write_message_keys(self.root, {**self.initial, key: boundary})
                    review_hold.prepare_message_keys(self.root, self.at)
                    if layout == "damaged":
                        _ = self.base.write_bytes(self.base.read_bytes().replace(b'"one":', b'"one":!'))
                saved = self.base.read_bytes()
                inode = self.base.stat().st_ino
                future = (self.at + timedelta(days=2)).timestamp()
                os.utime(self.checked, (future, future))
                review_hold.prepare_message_keys(self.root, self.at)
                self.assertEqual(self.checked.stat().st_mtime, self.at.timestamp())
                self.assertEqual(self.base.stat().st_ino, inode)
                self.assertEqual(self.base.read_bytes(), saved)
                with mock.patch.object(json, "loads", side_effect=AssertionError("second decode")):
                    review_hold.prepare_message_keys(self.root, self.at + timedelta(hours=23))
                review_hold.prepare_message_keys(self.root, self.at + timedelta(days=1))
                if layout == "damaged":
                    self.assertEqual(self.base.read_bytes(), saved)
                    with self.assertRaises(ValueError):
                        _ = cast(object, json.loads(self.base.read_bytes()))
                else:
                    self.assertNotIn(key, cast(dict[str, object], json.loads(self.base.read_bytes())))

    def test_prune_keeps_a_newer_change(self) -> None:
        key = "worker-completion:retry"
        expired = {"last": {"reader": "2000-01-01T00:00:00+00:00"}}
        base = self.read()
        base[key] = expired
        review_hold.write_message_keys(self.root, dict(base))
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
        records = self.read()
        latest = {"last": {"reader": self.at.isoformat()}}
        records[key] = latest
        review_hold.write_message_keys(self.root, records)
        changes = self.changes.read_bytes()
        review_hold.prepare_message_keys(self.root, self.at)
        self.assertNotIn(key, cast(dict[str, object], json.loads(self.base.read_bytes())))
        self.assertEqual(self.changes.read_bytes(), changes)
        self.assertEqual(self.read()[key], latest)

    def test_saved_append_survives_a_failed_join(self) -> None:
        self.limit(1)
        records = self.read()
        records["two"] = {"once_confirmed": True}
        self.changes.touch()
        with (mock.patch.object(review_hold, "write_bytes_atomic", side_effect=OSError("no space")),
              redirect_stderr(io.StringIO()) as errors):
            review_hold.write_message_keys(self.root, records)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("no space", errors.getvalue())
        self.assertTrue(self.changes.exists())
        fresh = self.read()
        self.assertEqual(fresh["two"], records["two"])
        fresh["three"] = {"last": {}}
        review_hold.write_message_keys(self.root, fresh)
        self.assertFalse(self.changes.exists())
        self.assertEqual(json.loads(self.base.read_bytes()), dict(fresh))

    def test_marked_base_keeps_the_append_after_a_full_or_partial_read(self) -> None:
        for mark in ({"last": {"reader": "old"}}, {"once_accepted": True}, {"once_confirmed": True}):
            for full_read in (False, True):
                with self.subTest(mark=mark, full_read=full_read):
                    original = {**self.initial, "one": mark}
                    review_hold.write_message_keys(self.root, original)
                    review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
                    base = self.base.read_bytes()
                    records = self.read()
                    if full_read:
                        self.assertEqual(dict(records), original)
                    del records["one"]
                    review_hold.write_message_keys(self.root, records)
                    self.assertEqual(self.base.read_bytes(), base)
                    self.assertEqual(json.loads(self.changes.read_bytes()), {"one": None})
                    self.assertNotIn("one", self.read())

    def test_a_join_keeps_a_change_that_an_inner_write_joined(self) -> None:
        for snapshot in (False, True):
            with self.subTest(snapshot=snapshot):
                review_hold.write_message_keys(self.root, self.initial)
                review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
                outer = self.read()
                outer["outer"] = {"last": {}}
                with mock.patch.object(review_hold, "LARGE_KEY_FILE", 1):
                    inner = self.read()
                    inner["inner"] = {"last": {}}
                    review_hold.write_message_keys(self.root, dict(inner) if snapshot else inner)
                    review_hold.write_message_keys(self.root, outer)
                self.assertFalse(self.changes.exists())
                self.assertEqual(json.loads(self.base.read_bytes()), {**self.initial, "inner": {"last": {}}, "outer": {"last": {}}})

    def test_each_event_kind_expires_from_lines_on_two_days(self) -> None:
        old = {"last": {"reader": (self.at - timedelta(days=8)).isoformat()}}
        later = {"last": {"reader": (self.at - timedelta(days=6, hours=12)).isoformat()}}
        names = (*(prefix + "event" for prefix in review_hold.EVENT_PREFIXES), "producer-batch:event:undeliverable:staff:reader")
        first: dict[str, object] = {name: old for name in names}
        second: dict[str, object] = {name + "-later": later for name in names}
        review_hold.write_message_keys(self.root, {**self.initial, **first, **second})
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=2))
        self.assertTrue(self.base.read_bytes().startswith(review_hold.KEY_HEADER))
        review_hold.prepare_message_keys(self.root, self.at)
        self.assertEqual(dict(self.read()), {**self.initial, **second})
        review_hold.prepare_message_keys(self.root, self.at + timedelta(days=1))
        self.assertEqual(dict(self.read()), self.initial)

    def test_two_processes_keep_both_keys(self) -> None:
        self.check_two_processes(limit=1024 * 1024, writes=1)
        self.assertEqual(len(self.changes.read_bytes().splitlines()), 2)

    def test_two_processes_keep_every_key_at_the_join_limit(self) -> None:
        self.check_two_processes(limit=256, writes=20)
        self.assertLess(self.changes.stat().st_size if self.changes.exists() else 0, 256)

    def check_two_processes(self, *, limit: int, writes: int) -> None:
        self.initial["padding"] = {"text": "x" * (1024 * 1024)}
        review_hold.write_message_keys(self.root, self.initial)
        review_hold.prepare_message_keys(self.root, self.at - timedelta(days=1))
        program = """
from pathlib import Path
import sys
from scripts.message import review_hold

root = Path(sys.argv[1])
review_hold.LARGE_KEY_FILE = int(sys.argv[3])
print("ready", flush=True)
for number in range(int(sys.argv[4])):
    with review_hold.lock_message_state(root):
        records = review_hold.read_message_keys(root, require_readable=True)
        records[f"{sys.argv[2]}-{number}"] = {"last": {}}
        review_hold.write_message_keys(root, records)
"""
        with review_hold.lock_message_state(self.root):
            children: list[subprocess.Popen[str]] = [
                self.enterContext(subprocess.Popen(
                    [sys.executable, "-c", program, str(self.root), key, str(limit), str(writes)], stdout=subprocess.PIPE, text=True,
                    cwd=Path(__file__).resolve().parents[2],
                ))
                for key in ("left", "right")
            ]
            for child in children:
                assert child.stdout is not None
                self.assertEqual(cast(str, child.stdout.readline()).strip(), "ready")
        for child in children:
            self.assertEqual(child.wait(), 0)
        added: dict[str, object] = {f"{key}-{number}": {"last": {}} for key in ("left", "right") for number in range(writes)}
        self.assertEqual(dict(self.read()), {**self.initial, **added})

    def test_random_changes_match_a_dictionary(self) -> None:
        rng = random.Random(3153)
        expected = self.initial.copy()
        names = ("one", "two", "three", "é\n", 'colon":')
        for step in range(30):
            records = self.read()
            for _change in range(3):
                name = rng.choice(names)
                if rng.randrange(3):
                    records[name] = expected[name] = {"last": {"reader": str(step)}}
                else:
                    _ = expected.pop(name, None)
                    _ = records.pop(name, None)
            review_hold.write_message_keys(self.root, records)
            fresh = self.read()
            self.assertEqual(len(fresh), len(expected))
            self.assertEqual(set(fresh), set(expected))
            for name in names:
                self.assertEqual(name in fresh, name in expected)
            self.assertEqual(dict(fresh), expected)


if __name__ == "__main__":
    _ = unittest.main()

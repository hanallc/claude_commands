"""Keep new wait limits in waits.conf (List 277)."""
from pathlib import Path
import re
import unittest

from scripts.lib import conf

ROOT = Path(__file__).resolve().parents[2]
OLD_TIMES = Path(__file__).with_name("old_time_keys.txt")
WAIT_WORDS = frozenset(("deadline", "grace", "timeout", "wait"))
TIME_UNITS = frozenset(("hours", "milliseconds", "minutes", "ms", "s", "seconds", "secs"))
# A time with one of these words is an interval, an age, a processor time, a clock difference or a display time.
OTHER_TIMES = frozenset((
    "age", "alert", "cache", "cpu", "delay", "excluded", "expire", "fade", "frame", "gap", "hold", "idle", "interval",
    "keep", "lease", "life", "lifetime", "lookback", "old", "pause", "poll", "recent", "refresh", "renew", "repeat",
    "resend", "retention", "retry", "sample", "skew", "stale", "unused", "window"))


def can_be_a_wait(key: str) -> bool:
    """Say if a setting can be a wait limit. Only its name decides."""
    words = set(re.split(r"[._]", key))
    if words & {"age", "interval", "pattern", "poll", "usd"}:
        return False
    if words & WAIT_WORDS:
        return True
    return bool(words & TIME_UNITS) and ("limit" in words or not words & OTHER_TIMES)


def times_outside_the_waits_file() -> set[str]:
    """Name each setting that can be a wait limit as "<file> <key>"."""
    return {
        f"{path.name} {key}"
        for path in (ROOT / "config").glob("*.conf") if path.name != "waits.conf"
        for key in conf.named_settings(path.read_text()) if can_be_a_wait(key)
    }


class NewWaitTests(unittest.TestCase):
    def test_a_time_with_no_other_meaning_can_be_a_wait(self) -> None:
        waits = ("git_timeout_seconds", "lock.wait_seconds", "kill_grace", "check_time_limit_seconds",
                 "peer.connect_seconds", "fetch_seconds.mac", "time_limit_hours")
        others = ("keep_days", "courier.temporary.expire_minutes", "courier.clock.skew_seconds",
                  "courier.wake.cpu_seconds", "status.age_limit_seconds", "gate_wait_usd_per_minute", "wait_poll_seconds",
                  "waiter.memory_limit_kb", "marks.waiting_on_question.icon")
        self.assertEqual([key for key in (*waits, *others) if can_be_a_wait(key)], list(waits))

    def test_no_config_file_gets_a_new_wait(self) -> None:
        old = OLD_TIMES.read_text().splitlines()
        self.assertEqual(old, sorted(set(old)), f"Sort {OLD_TIMES.name} and keep one line for each key.")
        found = times_outside_the_waits_file()
        self.assertEqual(sorted(found - set(old)), [], f"""
For a wait limit, use a kind or a size of config/waits.conf (scripts/lib/waits.py).
A new wait value needs the yes of nate (List 277).
For an interval, an age or a display time, put a word of OTHER_TIMES in the name.
Add no line to {OLD_TIMES.name}.""")
        self.assertEqual(sorted(set(old) - found), [], f"Remove these lines from {OLD_TIMES.name}.")

"""Check the hourly forecast log and its event history."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.accounts import accounts, forecast_log, moves
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import agent_accounts, run_out, usage_store

NOW = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
RESET = NOW + timedelta(days=2)
LOGIN = "fixture@example.invalid"


def _row(label: str, left: float | None, *, read_at: datetime = NOW, reset: datetime = RESET,
         roles: tuple[str, ...] = ()) -> accounts.StatusRow:
    missing = accounts.StatusUnavailable()
    return accounts.StatusRow(label, "codex" if label.startswith("codex") else "claude", f"~/.{label}",
                              LOGIN, roles, missing if left is None else left, reset, missing, "no", False,
                              read_at, agent_accounts.UsageReadOutcome.OK, read_at, selected_roles=roles)


class ForecastLogTests(unittest.TestCase):
    history: Path = Path()

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HOME": str(home)})))
        config = self.enterContext(scratch_accounts_config())
        _ = write_config_fixture(config / "accounts.conf", "rate.lookback_minutes=60\nrate.last_rise_reach_minutes=180\n")
        self.history = home / "readings.jsonl"
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.history))

    def sample(self, at: datetime, *rows: accounts.StatusRow) -> None:
        forecast_log.sample(accounts.StatusReading(rows, (), (), timezone.utc, at))

    def save_weekly(self, *rows: accounts.StatusRow) -> None:
        usage = usage_store.load()
        for row in rows:
            if isinstance(row.weekly_left_percent, (int, float)) and isinstance(row.read_at, datetime):
                key = usage_store.key(row.tool.title(), row.login)
                usage.setdefault(key, {})["weekly"] = {
                    "left": row.weekly_left_percent, "at": row.read_at.isoformat(),
                    "resets": row.resets_at.isoformat() if isinstance(row.resets_at, datetime) else "",
                }
        path = usage_store.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(usage), encoding="utf-8")

    def observe(self, at: datetime, *rows: accounts.StatusRow) -> None:
        self.save_weekly(*rows)
        self.sample(at, *rows)

    def append_role(self, at: datetime, source: str, target: str, role: str = "units") -> None:
        path = accounts.roles_history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as journal:
            _ = journal.write(json.dumps({"group": role, "at": at.isoformat(), "label": target,
                                         "source_account": source}) + "\n")

    def lines(self, kind: str) -> list[dict[str, object]]:
        documents = [cast(dict[str, object], json.loads(line))
                     for line in forecast_log.log_path().read_text(encoding="utf-8").splitlines()]
        return [line for line in documents if line["kind"] == kind]

    def test_each_account_gets_one_forecast_per_utc_hour_from_saved_usage(self) -> None:
        usage = [{"account": "claude1", "at": (NOW - timedelta(minutes=10 * step)).isoformat(), "remaining": 40 + step}
                 for step in range(7, -1, -1)]
        _ = self.history.write_text("".join(json.dumps(line) + "\n" for line in usage), encoding="utf-8")
        offset = timezone(timedelta(hours=5, minutes=30))
        with (patch.object(moves, "read_move_progress", wraps=moves.read_move_progress) as read_moves,
              patch.object(run_out, "read_account_history", wraps=run_out.read_account_history) as read_usage):
            for minutes in (0, 29, 30, 45):
                at = (NOW + timedelta(minutes=minutes)).astimezone(offset)
                self.observe(at, _row("claude1", 40, read_at=NOW.astimezone(offset), reset=RESET.astimezone(offset)),
                             _row("codex1", None))
        self.assertEqual(read_usage.call_count, 4)
        self.assertEqual(read_moves.call_count, 2)
        read_moves.assert_called_with(recover=False)
        first, unknown, later, later_unknown = self.lines("forecast")
        self.assertEqual(first, {"kind": "forecast", "account": "claude1", "left": 40.0, "at": NOW.isoformat(),
            "read_at": NOW.isoformat(), "resets_at": RESET.isoformat(), "used_per_hour": 6.0,
            "empty_at": (NOW + timedelta(hours=6, minutes=40)).isoformat()})
        self.assertEqual((unknown["account"], unknown["left"], unknown["empty_at"]), ("codex1", None, None))
        self.assertEqual((later["at"], later_unknown["at"]), ((NOW + timedelta(minutes=30)).isoformat(),) * 2)
        state, = self.lines("state")
        self.assertEqual(set(state), {"kind", "at", "accounts", "role_entries"})
        path = forecast_log.log_path()
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertNotIn(LOGIN, path.read_text(encoding="utf-8"))

    def test_empty_and_refill_use_the_observation_time_once(self) -> None:
        self.observe(NOW, _row("claude1", 4))
        empty = NOW + timedelta(minutes=2)
        self.observe(empty + timedelta(seconds=20), _row("claude1", 0, read_at=empty))
        self.sample(empty + timedelta(minutes=1), _row("claude1", None))
        self.sample(empty + timedelta(minutes=2), _row("claude1", 0, read_at=empty))
        refill = empty + timedelta(minutes=3)
        self.observe(refill, _row("claude1", 2, read_at=refill))
        self.observe(refill + timedelta(minutes=1), _row("claude1", 2.5, read_at=refill + timedelta(minutes=1)))
        self.assertEqual(self.lines("empty"), [{"kind": "empty", "at": empty.isoformat(), "account": "claude1"}])
        self.assertEqual(self.lines("reset"), [{"kind": "reset", "at": refill.isoformat(), "account": "claude1"}])

    def test_reset_uses_the_prior_boundary_even_when_both_reads_show_empty(self) -> None:
        self.observe(NOW, _row("codex1", 0))
        after = RESET + timedelta(minutes=3)
        self.observe(after, _row("codex1", 0, reset=RESET + timedelta(days=7), read_at=after))
        self.assertEqual([line["at"] for line in self.lines("empty")], [NOW.isoformat(), after.isoformat()])
        self.assertEqual(self.lines("reset"), [{"kind": "reset", "at": RESET.isoformat(), "account": "codex1"}])

    def test_role_moves_in_both_directions_keep_their_journal_times(self) -> None:
        self.sample(NOW, _row("claude1", 40, roles=("units",)), _row("claude2", None))
        first = NOW + timedelta(minutes=1)
        second = first + timedelta(minutes=1)
        self.append_role(first, "claude1", "claude2")
        self.append_role(second, "", "claude1")
        at = second + timedelta(minutes=2)
        for delay in (0, 1):
            self.sample(at + timedelta(minutes=delay), _row("claude1", 40, roles=("units",)), _row("claude2", None))
        self.assertEqual(self.lines("roles"), [
            {"kind": "roles", "at": first.isoformat(), "account": "claude1", "roles": []},
            {"kind": "roles", "at": first.isoformat(), "account": "claude2", "roles": ["units"]},
            {"kind": "roles", "at": second.isoformat(), "account": "claude2", "roles": []},
            {"kind": "roles", "at": second.isoformat(), "account": "claude1", "roles": ["units"]},
        ])

    def test_a_late_journal_entry_keeps_its_original_move_time(self) -> None:
        moved = NOW + timedelta(minutes=1)
        self.sample(NOW, _row("codex1", None, roles=("workers",)))
        self.sample(NOW + timedelta(hours=1), _row("codex2", None, roles=("workers",)))
        self.append_role(moved, "codex1", "codex2", "workers")
        self.sample(NOW + timedelta(hours=2), _row("codex2", None, roles=("workers",)))
        self.assertEqual([(line["account"], line["at"]) for line in self.lines("roles")],
                         [("codex1", moved.isoformat()), ("codex2", moved.isoformat())])

    def test_saved_empty_reading_before_a_refill_survives_a_missed_pass(self) -> None:
        self.observe(NOW, _row("claude1", 4, reset=NOW + timedelta(minutes=3)))
        empty = NOW + timedelta(minutes=2)
        reset = empty + timedelta(minutes=1)
        refill = reset + timedelta(minutes=1)
        reads = [{"account": "claude1", "at": at.isoformat(), "remaining": left}
                 for at, left in ((refill, 100), (empty, 0))]
        _ = self.history.write_text("".join(json.dumps(line) + "\n" for line in reads), encoding="utf-8")
        latest = _row("claude1", 100, read_at=refill + timedelta(seconds=2), reset=RESET)
        self.observe(refill + timedelta(minutes=1), latest)
        self.sample(refill + timedelta(minutes=2), latest)
        self.assertEqual([line["at"] for line in self.lines("empty")], [empty.isoformat()])
        self.assertEqual([line["at"] for line in self.lines("reset")], [reset.isoformat()])

    def test_weekly_events_use_the_weekly_window_time(self) -> None:
        weekly_at = NOW + timedelta(seconds=10, microseconds=123456)
        stored = _row("codex1", 0, read_at=weekly_at)
        self.save_weekly(stored)
        recent = {"account": "codex1", "at": weekly_at.replace(microsecond=0).isoformat(), "remaining": 0}
        _ = self.history.write_text(json.dumps(recent) + "\n", encoding="utf-8")
        self.sample(NOW + timedelta(minutes=1), replace(stored, read_at=NOW - timedelta(hours=1)))
        self.assertEqual([line["at"] for line in self.lines("empty")], [weekly_at.isoformat()])
        self.assertEqual([line["read_at"] for line in self.lines("forecast")], [weekly_at.isoformat()])

    def test_trim_keeps_the_boundary_and_removes_older_lines_without_a_forecast(self) -> None:
        boundary = NOW - timedelta(days=35)
        old = boundary - timedelta(hours=1)
        self.observe(old, _row("claude1", 0, read_at=old))
        self.observe(boundary, _row("claude1", 12, read_at=boundary))
        self.sample(NOW)
        self.assertEqual([line["at"] for line in self.lines("forecast")], [boundary.isoformat()])
        self.assertEqual(self.lines("empty"), [])
        self.assertEqual([line["at"] for line in self.lines("reset")], [boundary.isoformat()])

    def test_concurrent_samples_publish_one_forecast_and_one_event(self) -> None:
        self.save_weekly(_row("claude1", 0))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(self.sample, NOW, _row("claude1", 0)) for _ in range(2)]
            for result in results:
                result.result()
        self.assertEqual(len(self.lines("forecast")), 1)
        self.assertEqual(len(self.lines("empty")), 1)

"""Check the hourly forecast log and its event history."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import Mock, patch

from scripts.accounts import accounts, forecast_log, moves
from scripts.accounts.home_test_support import scratch_accounts_config
from scripts.lib import build_folder_lock
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import agent_accounts, run_out, usage_store

NOW = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)
RESET = NOW + timedelta(days=2)
LOGIN = "fixture@example.invalid"


def _row(label: str, left: float | None, *, read_at: datetime = NOW, reset: datetime = RESET,
         roles: tuple[str, ...] = (), inherited: tuple[accounts.ClaudeGroup, ...] = ()) -> accounts.StatusRow:
    missing = accounts.StatusUnavailable()
    return accounts.StatusRow(label, "codex" if label.startswith("codex") else "claude", f"~/.{label}",
                              LOGIN, roles, missing if left is None else left, reset, missing, "no", False,
                              read_at, agent_accounts.UsageReadOutcome.OK, read_at, selected_roles=roles,
                              inherited_roles=inherited, weekly_observation=accounts.WeeklyObservation(
                                  run_out.Reading(read_at, 100 - left), reset) if left is not None else None)


class ForecastLogTests(unittest.TestCase):
    history: Path = Path()
    config: Path = Path()

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HOME": str(home)})))
        self.config = self.enterContext(scratch_accounts_config()) / "accounts.conf"
        _ = write_config_fixture(self.config, "rate.lookback_minutes=60\nrate.last_rise_reach_minutes=180\n")
        self.history = home / "readings.jsonl"
        _ = self.enterContext(patch.object(run_out, "READINGS_LOG", self.history))

    def sample(self, at: datetime, *rows: accounts.StatusRow, assignments: dict[str, str] | None = None) -> None:
        if assignments is None:
            assignments = {role: row.label for row in rows for role in row.selected_roles if role not in row.inherited_roles}
        forecast_log.sample(accounts.StatusReading(rows, (), (), timezone.utc, at, explicit_role_assignments=assignments))

    def append_role(self, at: datetime, source: str, target: str, role: str = "units", *, move_id: str = "",
                    cause: str = "", why: str = "") -> None:
        path = accounts.roles_history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as journal:
            _ = journal.write(json.dumps({"group": role, "at": at.isoformat(), "label": target,
                                         "source_account": source, "move_id": move_id,
                                         "cause": cause, "why": why}) + "\n")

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
              patch.object(run_out, "read_account_history", wraps=run_out.read_account_history) as read_usage,
              patch.object(accounts, "read_role_selections", wraps=accounts.read_role_selections) as read_roles):
            for minutes in (0, 29, 30, 45):
                at = (NOW + timedelta(minutes=minutes)).astimezone(offset)
                self.sample(at, _row("claude1", 40, read_at=NOW.astimezone(offset), reset=RESET.astimezone(offset)),
                            _row("codex1", None))
        self.assertEqual(read_usage.call_count, 2)
        self.assertEqual(read_roles.call_count, 3)
        self.assertEqual(read_moves.call_count, 2)
        read_moves.assert_called_with(recover=False)
        first, unknown, later, later_unknown = self.lines("forecast")
        self.assertEqual(first, {"kind": "forecast", "account": "claude1", "left": 40.0, "at": NOW.isoformat(),
            "read_at": NOW.isoformat(), "resets_at": RESET.isoformat(), "used_per_hour": 6.0,
            "empty_at": (NOW + timedelta(hours=6, minutes=40)).isoformat()})
        self.assertEqual((unknown["account"], unknown["left"], unknown["empty_at"]), ("codex1", None, None))
        self.assertEqual((later["at"], later_unknown["at"]), ((NOW + timedelta(minutes=30)).isoformat(),) * 2)
        state = cast(dict[str, object], self.lines("state")[-1]["accounts"])
        self.assertEqual(state["claude1"], {"hour": "2026-11-23T00:00:00+00:00",
                         "weekly": {"at": NOW.isoformat(), "left": 40.0, "reset": RESET.isoformat()}})
        path = forecast_log.log_path()
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertNotIn(LOGIN, path.read_text(encoding="utf-8"))

    def test_empty_and_refill_use_the_observation_time_once(self) -> None:
        self.sample(NOW, _row("claude1", 4))
        empty = NOW + timedelta(minutes=2)
        self.sample(empty + timedelta(seconds=20), _row("claude1", 0, read_at=empty))
        self.sample(empty + timedelta(minutes=1), _row("claude1", None))
        self.sample(empty + timedelta(minutes=2), _row("claude1", 0, read_at=empty))
        refill = empty + timedelta(minutes=3)
        later_reset = RESET + timedelta(microseconds=250000)
        self.sample(refill, _row("claude1", 2, read_at=refill, reset=later_reset))
        self.sample(refill + timedelta(minutes=1), _row("claude1", 2.5, read_at=refill + timedelta(minutes=1),
                                                       reset=later_reset))
        self.assertEqual(self.lines("empty"), [{"kind": "empty", "at": empty.isoformat(), "account": "claude1"}])
        self.assertEqual(self.lines("reset"), [{"kind": "reset", "at": refill.isoformat(), "account": "claude1"}])

    def test_fractional_reset_changes_before_the_boundary_add_no_event(self) -> None:
        self.sample(NOW, _row("claude1", 4), _row("codex1", 0))
        for seconds in (1, 2):
            at = NOW + timedelta(seconds=seconds)
            reset = RESET + timedelta(microseconds=seconds * 250000)
            self.sample(at, _row("claude1", 4, read_at=at, reset=reset),
                        _row("codex1", 0, read_at=at, reset=reset))
        self.assertEqual(self.lines("reset"), [])
        self.assertEqual(self.lines("empty"), [{"kind": "empty", "at": NOW.isoformat(), "account": "codex1"}])

    def test_reset_uses_the_prior_boundary_even_when_both_reads_show_empty(self) -> None:
        self.sample(NOW, _row("codex1", 0))
        after = RESET + timedelta(minutes=3)
        self.sample(after, _row("codex1", 0, reset=RESET + timedelta(days=7), read_at=after))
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

    def test_showrunners_move_also_moves_inherited_producers(self) -> None:
        roles = ("showrunners", "producers")
        self.sample(NOW, _row("claude1", None, roles=roles, inherited=("producers",)))
        moved = NOW + timedelta(minutes=1)
        self.append_role(moved, "claude1", "claude2", "showrunners")
        self.sample(moved, _row("claude2", None, roles=roles, inherited=("producers",)))
        self.assertEqual(self.lines("roles"), [
            {"kind": "roles", "at": moved.isoformat(), "account": "claude1", "roles": []},
            {"kind": "roles", "at": moved.isoformat(), "account": "claude2", "roles": ["producers", "showrunners"]},
        ])

    def test_showrunners_move_keeps_the_explicit_producers_account_when_unavailable(self) -> None:
        self.sample(NOW, _row("claude1", None, roles=("showrunners",)),
                    assignments={"showrunners": "claude1", "producers": "claude3"})
        moved = NOW + timedelta(minutes=1)
        self.append_role(moved, "claude1", "claude2", "showrunners")
        self.sample(moved, _row("claude2", None, roles=("showrunners",)),
                    assignments={"showrunners": "claude2", "producers": "claude3"})
        self.assertEqual(self.lines("roles"), [
            {"kind": "roles", "at": moved.isoformat(), "account": "claude1", "roles": []},
            {"kind": "roles", "at": moved.isoformat(), "account": "claude2", "roles": ["showrunners"]},
        ])

    def test_role_replay_uses_the_source_from_the_move_reason(self) -> None:
        self.append_role(NOW, "", "claude2", cause="refusal", why="claude1 refused: weekly quota")
        self.sample(NOW, _row("claude2", None, roles=("units",)))
        self.assertEqual([(line["account"], line["roles"]) for line in self.lines("roles")],
                         [("claude1", []), ("claude2", ["units"])])

    def test_stopped_move_records_the_move_and_confirmed_restoration_once(self) -> None:
        original = _row("claude1", None, roles=("units",))
        target = _row("claude2", None, roles=("units",))
        self.sample(NOW, original)
        moved = NOW + timedelta(minutes=1)
        requested = moved + timedelta(minutes=1)
        restored = requested + timedelta(seconds=5)
        self.append_role(moved, "claude1", "claude2", move_id="move")
        self.sample(moved, target)
        restore = moves.PendingGroupRestore("move", moves.PreviousExplicitSelection("claude1", "claude1"), "prior")
        moves.request_group_stop("units", set(), {"move"}, restore=restore, now=requested)
        accounts._mark_stopped_group_history("units", {"move"})  # pyright: ignore[reportPrivateUsage]
        self.sample(requested, original)
        self.assertEqual([line["at"] for line in self.lines("roles")], [moved.isoformat()] * 2)
        with patch.object(moves, "datetime", Mock(wraps=datetime, now=Mock(return_value=restored))):
            moves.finish_group_restore("units", "prior", "claude1")
        self.sample(restored, original)
        self.sample(restored + timedelta(minutes=1), original)
        self.assertEqual([(line["account"], line["roles"], line["at"]) for line in self.lines("roles")], [
            ("claude1", [], moved.isoformat()), ("claude2", ["units"], moved.isoformat()),
            ("claude2", [], restored.isoformat()), ("claude1", ["units"], restored.isoformat()),
        ])

    def test_reads_older_than_the_last_sample_do_not_change_events(self) -> None:
        self.sample(NOW, _row("codex1", 4))
        empty = NOW + timedelta(minutes=2)
        refill = NOW + timedelta(minutes=3)
        latest = _row("codex1", 100, read_at=refill)
        self.sample(refill, latest)
        self.sample(refill + timedelta(minutes=1), _row("codex1", 0, read_at=empty))
        self.sample(refill + timedelta(minutes=2), latest)
        self.assertEqual(self.lines("empty"), [])
        self.assertEqual([line["at"] for line in self.lines("reset")], [refill.isoformat()])
        state = cast(dict[str, object], self.lines("state")[-1]["accounts"])
        self.assertEqual(state["codex1"], {"hour": "2026-11-22T23:00:00+00:00",
                         "weekly": {"at": refill.isoformat(), "left": 100.0, "reset": RESET.isoformat()}})

    def test_weekly_events_use_the_weekly_window_time(self) -> None:
        weekly_at = NOW + timedelta(seconds=10, microseconds=123456)
        stored = _row("codex1", 0, read_at=weekly_at)
        recent = {"account": "codex1", "at": weekly_at.replace(microsecond=0).isoformat(), "remaining": 0}
        _ = self.history.write_text(json.dumps(recent) + "\n", encoding="utf-8")
        self.sample(NOW + timedelta(minutes=1), replace(stored, read_at=NOW - timedelta(hours=1)))
        self.assertEqual([line["at"] for line in self.lines("empty")], [weekly_at.isoformat()])
        self.assertEqual([line["read_at"] for line in self.lines("forecast")], [(NOW - timedelta(hours=1)).isoformat()])

    def test_forecast_uses_the_accounts_page_reading_time(self) -> None:
        weekly_at = NOW - timedelta(minutes=1)
        five_hour_at = NOW - timedelta(minutes=20)
        usage = usage_store.StoredUsage(weekly={"left": 40, "at": weekly_at.isoformat(), "resets": RESET.isoformat()},
            five_hour={"left": 90, "at": five_hour_at.isoformat(), "resets": ""})
        status = accounts.CodexStatus("~/.codex1", Path.home() / ".codex1", True, True, "codex1", LOGIN, "", (), ())
        row = accounts._status_row(status, usage, NOW, ())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(row.read_at, five_hour_at)
        older = [{"account": "codex1", "at": (weekly_at - timedelta(minutes=10 * step)).isoformat(),
                  "remaining": 40 + step} for step in range(6, 0, -1)]
        _ = self.history.write_text("".join(json.dumps(line) + "\n" for line in older), encoding="utf-8")
        with patch.object(usage_store, "load", side_effect=AssertionError("The status already has the reading.")):
            self.sample(NOW, row)
        forecast, = self.lines("forecast")
        self.assertEqual(forecast["read_at"], five_hour_at.isoformat())
        self.assertEqual(forecast["left"], 40)
        self.assertIsNone(forecast["used_per_hour"])
        self.assertIsNone(forecast["empty_at"])

    def test_trim_keeps_the_boundary_and_removes_older_lines_without_a_forecast(self) -> None:
        _ = write_config_fixture(self.config, "forecast_log.retention_days=2\n")
        boundary = NOW - timedelta(days=2)
        old = boundary - timedelta(hours=1)
        self.sample(old, _row("claude1", 0, read_at=old))
        self.sample(boundary, _row("claude1", 12, read_at=boundary))
        self.sample(NOW)
        self.assertEqual([line["at"] for line in self.lines("forecast")], [boundary.isoformat()])
        self.assertEqual(self.lines("empty"), [])
        self.assertEqual([line["at"] for line in self.lines("reset")], [boundary.isoformat()])

    def test_a_torn_append_keeps_the_last_complete_state(self) -> None:
        self.sample(NOW, _row("claude1", 4))
        empty = NOW + timedelta(minutes=2)
        path = forecast_log.log_path()
        with path.open("a", encoding="utf-8") as output:
            _ = output.write(json.dumps({"kind": "empty", "at": empty.isoformat(), "account": "claude1"}) + "\n")
            _ = output.write('{"kind":"state",')
        self.sample(empty, _row("claude1", 0, read_at=empty))
        self.assertEqual(self.lines("empty"), [{"kind": "empty", "at": empty.isoformat(), "account": "claude1"}])
        self.assertEqual(self.lines("state")[-1]["at"], empty.isoformat())

    def test_a_bad_json_line_after_the_last_state_allows_the_next_sample(self) -> None:
        self.sample(NOW, _row("claude1", 4))
        with forecast_log.log_path().open("ab") as output:
            _ = output.write(b'{"kind":"state",\n')
        at = NOW + timedelta(minutes=2)
        self.sample(at, _row("claude1", 0, read_at=at))
        self.assertEqual([line["at"] for line in self.lines("forecast")], [NOW.isoformat()])
        self.assertEqual([line["at"] for line in self.lines("empty")], [at.isoformat()])

    def test_daily_trim_skips_a_bad_json_line_between_saved_rows(self) -> None:
        self.sample(NOW, _row("claude1", 0))
        path = forecast_log.log_path()
        first, remaining = path.read_bytes().split(b"\n", 1)
        _ = path.write_bytes(first + b'\n{"kind":\n' + remaining)
        self.sample(NOW + timedelta(days=1))
        self.assertEqual([line["at"] for line in self.lines("forecast")], [NOW.isoformat()])
        self.assertEqual([line["at"] for line in self.lines("empty")], [NOW.isoformat()])

    def test_recovery_without_a_valid_state_keeps_complete_rows_within_retention(self) -> None:
        _ = write_config_fixture(self.config, "forecast_log.retention_days=2\n")
        self.sample(NOW, _row("claude1", 0))
        path = forecast_log.log_path()
        forecast, empty, state = path.read_bytes().splitlines(keepends=True)
        damaged = cast(dict[str, object], json.loads(state))
        damaged["accounts"] = {"claude1": {"hour": NOW.isoformat()}}
        old = json.dumps({"kind": "reset", "at": (NOW - timedelta(days=3)).isoformat(), "account": "claude1"})
        for invalid_state in (b"", (json.dumps(damaged) + "\n").encode()):
            with self.subTest(invalid_state=bool(invalid_state)):
                _ = path.write_bytes(old.encode() + b"\n" + forecast + invalid_state + empty + b'{"kind":"state",')
                self.sample(NOW + timedelta(minutes=1), _row("codex1", 40))
                self.sample(NOW + timedelta(minutes=2), _row("codex1", 40))
                self.assertTrue(path.read_bytes().startswith(forecast + empty))
                self.assertEqual([line["account"] for line in self.lines("forecast")], ["claude1", "codex1"])
                self.assertEqual(len(self.lines("state")), 1)
                self.assertEqual(self.lines("reset"), [])

    def test_directory_lock_uses_the_configured_time_limit(self) -> None:
        _ = write_config_fixture(self.config.with_name("waits.conf"), "lock.seconds=3\n")
        self.sample(NOW, _row("claude1", 40))
        path = forecast_log.log_path()
        before = path.read_bytes()
        at = NOW + timedelta(hours=1)
        flock = fcntl.flock

        def check_nonblocking(descriptor: int, operation: int) -> None:
            self.assertEqual(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
            flock(descriptor, operation)

        sleep = Mock()
        clock = Mock(monotonic=Mock(side_effect=[0, 2.96875, 3]), sleep=sleep)
        holder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (patch.object(fcntl, "flock", new=check_nonblocking), patch.object(build_folder_lock, "time", clock),
                  self.assertRaises(TimeoutError) as timeout):
                self.sample(at, _row("claude1", 0, read_at=at))
        finally:
            os.close(holder)
        self.assertEqual(str(timeout.exception), "Waited 3 seconds for the forecast log directory lock (waits.conf lock.seconds).")
        sleep.assert_called_once_with(0.03125)
        self.assertEqual(path.read_bytes(), before)
        self.sample(at, _row("claude1", 0, read_at=at))
        self.assertEqual([line["at"] for line in self.lines("empty")], [at.isoformat()])

    def test_concurrent_samples_publish_one_forecast_and_one_event(self) -> None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(self.sample, NOW, _row("claude1", 0)) for _ in range(2)]
            for result in results:
                result.result()
        self.assertEqual(len(self.lines("forecast")), 1)
        self.assertEqual(len(self.lines("empty")), 1)
